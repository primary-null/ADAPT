"""Read and verify an Android key attestation certificate chain, with the standard library only.

Only verification is done here, never signing, so nothing secret is handled. Supported: ECDSA on
P-256 and P-384 and RSA with SHA-2, which is what Android's secure hardware uses.

Format and rules: https://developer.android.com/privacy-and-security/security-key-attestation
Extension schema: https://source.android.com/docs/security/features/keystore/attestation
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import NamedTuple

MAX_CERTIFICATE = 16 * 1024
MAX_CHAIN = 10
ATTESTATION_OID = bytes.fromhex("2b06010401d679020111")  # 1.3.6.1.4.1.11129.2.1.17
# SHA-256 of the public keys in https://android.googleapis.com/attestation/root, read on 2026-12-27.
GOOGLE_ROOTS = frozenset({
    "3ee44512a1af2beb39c889490c60ea3f82e43f5d5a5532f5ab9419f676cd07ec",
    "feb2ea7551ee316ed4bb443c8293b884dbfdea40b603ee3e4f4a897e4580fbae",
    "448683040b314116a2de8d318812da1d14ee2102a661859d8a8750ab1e4234c1",
})
_EC_KEY, _RSA_KEY = bytes.fromhex("2a8648ce3d0201"), bytes.fromhex("2a864886f70d010101")
_SIGNATURES = {
    bytes.fromhex("2a8648ce3d040302"): ("ec", "sha256"), bytes.fromhex("2a8648ce3d040303"): ("ec", "sha384"),
    bytes.fromhex("2a8648ce3d040304"): ("ec", "sha512"),
    bytes.fromhex("2a864886f70d01010b"): ("rsa", "sha256"), bytes.fromhex("2a864886f70d01010c"): ("rsa", "sha384"),
    bytes.fromhex("2a864886f70d01010d"): ("rsa", "sha512"),
}
# DigestInfo prefixes of PKCS #1 v1.5 (RFC 8017, section 9.2).
_DIGEST_INFO = {"sha256": "3031300d060960864801650304020105000420", "sha384": "3041300d060960864801650304020205000430",
                "sha512": "3051300d060960864801650304020305000440"}


class CertificateError(ValueError):
    """The bytes are not a certificate or extension this module understands."""

    failure_id = "device.attest_unavailable"


class Curve(NamedTuple):
    p: int
    a: int
    b: int
    n: int
    g: tuple[int, int]


_P256 = Curve(
    0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff,
    0xffffffff00000001000000000000000000000000fffffffffffffffffffffffc,
    0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b,
    0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551,
    (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
     0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5))
_P384 = Curve(
    0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffffffff0000000000000000ffffffff,
    0xfffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffeffffffff0000000000000000fffffffc,
    0xb3312fa7e23ee7e4988e056be3f82d19181d9c6efe8141120314088f5013875ac656398d8a2ed19d2a85c8edd3ec2aef,
    0xffffffffffffffffffffffffffffffffffffffffffffffffc7634d81f4372ddf581a0db248b0a77aecec196accc52973,
    (0xaa87ca22be8b05378eb1c71ef320ad746e1d3b628ba79b9859f741e082542a385502f25dbf55296c3a545e3872760ab7,
     0x3617de4a96262c6f5d9e98bf9292dc29f8f41dbd289a147ce9da3113b5f0b8c00a60b1ce1d7e819d7a431d7c90ea0e5f))
_CURVES = {bytes.fromhex("2a8648ce3d030107"): _P256, bytes.fromhex("2b81040022"): _P384}


class Item(NamedTuple):
    kind: int  # class and constructed bits of the first byte
    tag: int
    value: bytes
    raw: bytes


def read_items(data: bytes) -> list[Item]:
    """The DER items directly inside `data`."""
    items, at = [], 0
    try:
        while at < len(data):
            start, first = at, data[at]
            at, tag = at + 1, first & 31
            if tag == 31:
                tag = 0
                while True:
                    byte, at = data[at], at + 1
                    tag = tag << 7 | byte & 127
                    if byte < 128:
                        break
                    if tag > 1 << 24:
                        raise CertificateError("bad tag")
            length, at = data[at], at + 1
            if length == 128 or length > 132:
                raise CertificateError("bad length")
            if length > 128:
                size = length & 127
                length, at = int.from_bytes(data[at:at + size], "big"), at + size
            if at + length > len(data):
                raise CertificateError("cut off")
            items.append(Item(first & 0xe0, tag, data[at:at + length], data[start:at + length]))
            at += length
    except IndexError as exc:
        raise CertificateError("cut off") from exc
    return items


def _inside(item: Item) -> list[Item]:
    if not item.kind & 0x20:
        raise CertificateError("not a structure")
    return read_items(item.value)


@dataclass(frozen=True)
class Certificate:
    signed: bytes
    signature_kind: tuple[str, str]
    signature: bytes
    serial: int
    issuer: bytes
    subject: bytes
    key: bytes  # SubjectPublicKeyInfo, with its header
    attestation: bytes | None

    @property
    def key_sha256(self) -> str:
        return hashlib.sha256(self.key).hexdigest()


def parse_certificate(data: bytes) -> Certificate:
    try:
        if len(data) > MAX_CERTIFICATE:
            raise CertificateError("too large")
        outer, = read_items(data)
        body, algorithm, signature = _inside(outer)
        fields = _inside(body)
        if fields[0].kind == 0xa0:
            fields = fields[1:]
        serial, inner_algorithm, issuer, _validity, subject, key = fields[:6]
        if inner_algorithm.raw != algorithm.raw:
            raise CertificateError("two signature algorithms")
        attestation = None
        for block in fields[6:]:
            if (block.kind, block.tag) != (0xa0, 3):
                continue
            for extension in _inside(_inside(block)[0]):
                parts = _inside(extension)
                if parts[0].value == ATTESTATION_OID:
                    if attestation is not None:
                        raise CertificateError("two attestations")
                    attestation = parts[-1].value
        return Certificate(body.raw, _SIGNATURES[_inside(algorithm)[0].value], _bits(signature), int.from_bytes(serial.value, "big"),
                           issuer.raw, subject.raw, key.raw, attestation)
    except (ValueError, IndexError, KeyError) as exc:
        raise CertificateError("not a supported certificate") from exc


def _bits(item: Item) -> bytes:
    if item.tag != 3 or not item.value or item.value[0]:
        raise CertificateError("not a bit string")
    return item.value[1:]


def _add(curve: Curve, one: tuple[int, int] | None, two: tuple[int, int] | None) -> tuple[int, int] | None:
    if one is None or two is None:
        return one or two
    if one[0] == two[0]:
        if (one[1] + two[1]) % curve.p == 0:
            return None
        slope = (3 * one[0] * one[0] + curve.a) * pow(2 * one[1], -1, curve.p)
    else:
        slope = (two[1] - one[1]) * pow(two[0] - one[0], -1, curve.p)
    x = (slope * slope - one[0] - two[0]) % curve.p
    return x, (slope * (one[0] - x) - one[1]) % curve.p


def _times(curve: Curve, factor: int, point: tuple[int, int]) -> tuple[int, int] | None:
    total, step = None, point
    while factor:
        if factor & 1:
            total = _add(curve, total, step)
        doubled = _add(curve, step, step)
        if doubled is None:
            break
        step, factor = doubled, factor >> 1
    return total


def _ec_valid(curve: Curve, point: bytes, signature: bytes, digest: bytes) -> bool:
    size = (curve.p.bit_length() + 7) // 8
    if len(point) != 2 * size + 1 or point[0] != 4:
        return False
    x, y = int.from_bytes(point[1:size + 1], "big"), int.from_bytes(point[size + 1:], "big")
    if x >= curve.p or y >= curve.p or (y * y - x * x * x - curve.a * x - curve.b) % curve.p:
        return False
    pair, = read_items(signature)
    r, s = (int.from_bytes(item.value, "big") for item in _inside(pair))
    if not (0 < r < curve.n and 0 < s < curve.n):
        return False
    number = int.from_bytes(digest, "big") >> max(0, 8 * len(digest) - curve.n.bit_length())
    inverse = pow(s, -1, curve.n)
    found = _add(curve, _times(curve, number * inverse % curve.n, curve.g), _times(curve, r * inverse % curve.n, (x, y)))
    return found is not None and found[0] % curve.n == r


def _rsa_valid(key: bytes, signature: bytes, digest: bytes, name: str) -> bool:
    pair, = read_items(key)
    modulus, exponent = (int.from_bytes(item.value, "big") for item in _inside(pair))
    size = (modulus.bit_length() + 7) // 8
    if not 256 <= size <= 1024 or len(signature) != size or not 3 <= exponent < 1 << 32:
        return False
    tail = bytes.fromhex(_DIGEST_INFO[name]) + digest
    expected = b"\x00\x01" + b"\xff" * (size - len(tail) - 3) + b"\x00" + tail
    return pow(int.from_bytes(signature, "big"), exponent, modulus).to_bytes(size, "big") == expected


def signed_by(certificate: Certificate, parent: Certificate) -> bool:
    """Whether the parent's key made this certificate's signature, and the names fit."""
    kind, name = certificate.signature_kind
    digest = hashlib.new(name, certificate.signed).digest()
    try:
        outer, = read_items(parent.key)
        algorithm, bits = _inside(outer)
        parts = _inside(algorithm)
        if certificate.issuer != parent.subject:
            return False
        if kind == "ec" and parts[0].value == _EC_KEY:
            return _ec_valid(_CURVES[parts[1].value], _bits(bits), certificate.signature, digest)
        return kind == "rsa" and parts[0].value == _RSA_KEY and _rsa_valid(_bits(bits), certificate.signature, digest, name)
    except (ValueError, IndexError, KeyError):
        return False


@dataclass(frozen=True)
class Attestation:
    """What the secure hardware signed. None: it did not say."""

    challenge: bytes
    level: str  # software, tee, strongbox
    locked: bool | None
    boot_state: str | None  # verified, self_signed, unverified, failed
    os_version: int | None
    os_patch: int | None
    vendor_patch: int | None
    boot_patch: int | None


_LEVELS = {0: "software", 1: "tee", 2: "strongbox"}
_STATES = {0: "verified", 1: "self_signed", 2: "unverified", 3: "failed"}


def parse_attestation(data: bytes) -> Attestation:
    """The parts of KeyDescription that ADAPT needs, from the hardware-enforced list only."""
    try:
        outer, = read_items(data)
        fields = _inside(outer)
        locked = state = None
        numbers: dict[int, int] = {}
        for item in _inside(fields[7]):
            if item.tag == 704:
                root = _inside(_inside(item)[0])
                locked, state = root[1].value != b"\x00", _STATES.get(int.from_bytes(root[2].value, "big"))
            elif item.tag in {705, 706, 718, 719}:
                numbers[item.tag] = int.from_bytes(_inside(item)[0].value, "big")
        return Attestation(fields[4].value, _LEVELS[int.from_bytes(fields[1].value, "big")], locked, state,
                           numbers.get(705), numbers.get(706), numbers.get(718), numbers.get(719))
    except (ValueError, IndexError, KeyError) as exc:
        raise CertificateError("not a supported attestation") from exc
