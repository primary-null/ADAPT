"""`adapt detect attest`: certificate chains made here, never a real phone's."""

import base64
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import cert_chain, hardware_lock, helper_jar, safety
from adapt_adb.cli import app

x509 = pytest.importorskip("cryptography.x509")
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa

CHALLENGE = bytes(range(32))
OID = x509.ObjectIdentifier("1.3.6.1.4.1.11129.2.1.17")


def der(tag, *parts):
    body = b"".join(parts)
    size = bytes([len(body)]) if len(body) < 128 else bytes([0x82]) + len(body).to_bytes(2, "big")
    return (tag if isinstance(tag, bytes) else bytes([tag])) + size + body


def number(value, tag=2):
    return der(tag, value.to_bytes(max(1, (value.bit_length() + 8) // 8), "big"))


def tagged(tag, *parts):
    return der(bytes([0xbf, 0x80 | tag >> 7, tag & 127]), *parts)


def description(*, locked=True, state=0, level=1, challenge=CHALLENGE):
    root = der(0x30, der(4, bytes(32)), der(1, b"\xff" if locked else b"\x00"), number(state, 10), der(4, bytes(32)))
    enforced = der(0x30, tagged(704, root), tagged(706, number(202612)), tagged(719, number(20261205)))
    return der(0x30, number(300), number(level, 10), number(300), number(level, 10), der(4, challenge), der(4), der(0x30), enforced)


def certificate(subject, issuer, key, issuer_key, extension=None, digest=None):
    from datetime import UTC, datetime
    name = lambda text: x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, text)])
    builder = (x509.CertificateBuilder().subject_name(name(subject)).issuer_name(name(issuer)).public_key(key.public_key())
               .serial_number(0xabc if extension else 0x123).not_valid_before(datetime(2020, 1, 1, tzinfo=UTC))
               .not_valid_after(datetime(2040, 1, 1, tzinfo=UTC)))
    if extension:
        builder = builder.add_extension(x509.UnrecognizedExtension(OID, extension), critical=False)
    from cryptography.hazmat.primitives.serialization import Encoding
    return builder.sign(issuer_key, digest or hashes.SHA256()).public_bytes(Encoding.DER)


@pytest.fixture(scope="module")
def keys():
    return {"root": rsa.generate_private_key(65537, 2048), "middle": ec.generate_private_key(ec.SECP384R1()),
            "leaf": ec.generate_private_key(ec.SECP256R1()), "other": ec.generate_private_key(ec.SECP384R1())}


@pytest.fixture
def build(keys, monkeypatch):
    root = certificate("root", "root", keys["root"], keys["root"])
    monkeypatch.setattr(cert_chain, "GOOGLE_ROOTS", frozenset({cert_chain.parse_certificate(root).key_sha256}))

    def make(signer="middle", **claims):
        return [certificate("leaf", "middle", keys["leaf"], keys[signer], description(**claims), hashes.SHA384()),
                certificate("middle", "root", keys["middle"], keys["root"]), root]
    return make


@pytest.mark.parametrize(("claims", "status"), [
    ({}, "locked"), ({"state": 1}, "locked_own_key"), ({"locked": False, "state": 2}, "unlocked"),
    ({"state": 3}, "boot_failed"), ({"state": 2}, "unknown"), ({"level": 0}, "software_only"),
    ({"challenge": bytes(32)}, "not_genuine"), ({"signer": "other"}, "not_genuine"),
])
def test_only_a_genuine_answer_counts(build, claims, status):
    assert hardware_lock.judge(build(**claims), CHALLENGE)["status"] == status


def test_a_changed_byte_a_missing_link_and_an_unknown_root_are_noticed(build, monkeypatch):
    chain = build()
    leaf = bytearray(chain[0])
    leaf[leaf.index(b"\x01\x01\xff") + 2] = 1  # still "true", but no longer what was signed
    assert hardware_lock.judge([bytes(leaf), *chain[1:]], CHALLENGE)["status"] == "not_genuine"
    assert hardware_lock.judge([chain[0], chain[2]], CHALLENGE)["status"] == "not_genuine"
    assert hardware_lock.judge(chain[1:], CHALLENGE)["status"] == "not_genuine"
    assert hardware_lock.judge([b"\x30\x03abc"], CHALLENGE)["status"] == "not_genuine"
    assert hardware_lock.judge([], CHALLENGE)["status"] == "not_genuine"
    assert hardware_lock.judge(chain, CHALLENGE, {"abc"})["status"] == "revoked"
    assert hardware_lock.judge(chain, CHALLENGE, {"999"})["status"] == "locked"
    monkeypatch.setattr(cert_chain, "GOOGLE_ROOTS", frozenset())
    assert hardware_lock.judge(chain, CHALLENGE)["status"] == "unknown_root"


def test_an_attestation_below_another_one_is_refused(build, keys):
    chain = build()
    below = certificate("fake", "leaf", keys["other"], keys["leaf"], description())
    assert hardware_lock.judge([below, *chain], CHALLENGE)["status"] == "not_genuine"


@pytest.mark.parametrize("data", [b"", b"\x30", b"\x30\x80", b"\x30\x85\x01\x01\x01\x01\x01", b"\x1f" + b"\xff" * 9, b"\x30\x05\x00"])
def test_broken_bytes_never_escape_as_another_error(data):
    with pytest.raises(cert_chain.CertificateError):
        cert_chain.parse_certificate(data)


def output(chain):
    lines = ["ADAPT_ATTEST cert " + base64.b64encode(item).decode() for item in chain]
    return "\r\n".join(["WARNING: linker noise", *lines, f"ADAPT_ATTEST ok {len(chain)}", ""])


def test_output_must_be_complete(build):
    chain = build()
    assert hardware_lock.parse_output(output(chain)) == (chain, None)
    assert hardware_lock.parse_output(output(chain).replace("ok 3", "ok 4")) == ([], "no_answer")
    assert hardware_lock.parse_output("ADAPT_ATTEST cert ***")[1] == "unreadable"
    assert hardware_lock.parse_output("ADAPT_ATTEST error ProviderException") == ([], "ProviderException")
    assert hardware_lock.parse_output("") == ([], "no_answer")


@pytest.fixture
def phone(monkeypatch):
    state = {"api": "36", "locked": "1", "stdout": "", "commands": []}

    class Session:
        def __init__(self, serial):
            pass

        def query(self, args):
            return {"status": "observed", "text": {"ro.build.version.sdk": state["api"], "ro.boot.flash.locked": state["locked"]}[args[-1]]}

    def run(adb, serial, args, **kwargs):
        state["commands"].append(args)
        return {"status": "observed", "stdout": state["stdout"]}

    monkeypatch.setattr(hardware_lock.dev, "Session", Session)
    monkeypatch.setattr(hardware_lock, "resolve_adb", lambda: Path("adb"))
    monkeypatch.setattr(hardware_lock.helper_jar, "ensure", lambda *args: False)
    monkeypatch.setattr(hardware_lock, "_guard_and_run", run)
    monkeypatch.setattr(hardware_lock.secrets, "token_bytes", lambda size: CHALLENGE)
    return state


def command(*extra):
    result = CliRunner().invoke(app, ["detect", "attest", "-s", "SERIAL", "--json", *extra])
    return result.exit_code, json.loads(result.stdout)


def test_the_command_points_out_a_phone_that_contradicts_its_hardware(phone, build):
    phone["stdout"] = output(build(locked=False, state=2))
    code, report = command()
    assert code == 1 and report["status"] == "unlocked" and report["contradiction"] is True and report["phone_says_locked"] is True
    text = CliRunner().invoke(app, ["detect", "attest", "-s", "SERIAL"]).stdout
    assert "Trust the secure hardware" in " ".join(text.split())
    assert safety.match_agent_shell_shape(phone["commands"][0]) == "attest_read"


def test_claims_of_a_forged_answer_are_kept_apart(phone, build):
    phone["stdout"] = output(build(signer="other"))
    code, report = command()
    assert code == 1 and report["status"] == "not_genuine" and report["locked"] is None and report["untrusted_claims"]["locked"] is True


def test_no_answer_old_android_and_an_unreadable_list(phone, build, monkeypatch):
    phone["stdout"] = "ADAPT_ATTEST error ProviderException"
    code, report = command()
    assert code == 2 and report["status"] == "not_available" and report["failure"]["id"] == "device.attest_unavailable"

    def offline(*args, **kwargs):
        raise OSError("offline")
    monkeypatch.setattr(hardware_lock.urllib.request, "urlopen", offline)
    assert command("--check-revoked")[1]["status"] == "refused"
    phone["api"], phone["commands"] = "28", []
    assert command()[1]["status"] == "not_available" and not phone["commands"]


def test_the_packaged_helper_matches_its_source():
    bundle = helper_jar.load(hardware_lock.RESOURCE, "adapt-attest", "AdaptAttest.java", hardware_lock.ENTRY)
    assert bundle.remote_path.startswith("/data/local/tmp/adapt-attest-")
