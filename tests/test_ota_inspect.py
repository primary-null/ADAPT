"""Inspect synthetic Android update archives with an offline server and phone."""

import io
import json
import re
import struct
from copy import copy
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
from typer.testing import CliRunner

from adapt_adb import cli, ota_inspect

METADATA = """pre-device=oriole|raven,bluejay
pre-build=example/oriole/oriole:15/TEST.1/123:user/release-keys
post-build=example/oriole/oriole:15/TEST.2/124:user/release-keys
post-build-incremental=124
post-sdk-level=35
post-security-patch-level=2025-06-05
post-timestamp=1750000000
ota-type=AB
"""
PHONE = {"ro.product.device": "oriole", "ro.build.version.security_patch": "2025-06-05",
         "ro.build.date.utc": "1750000000", "ro.build.version.sdk": "35"}


def varint(value):
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def integer(field, value):
    return varint(field << 3) + varint(value)


def message(field, value):
    return varint((field << 3) | 2) + varint(len(value)) + value


def payload(manifest, trailing=b""):
    return struct.pack(">4sQQI", b"CrAU", 2, len(manifest), 0) + manifest + trailing


def write_zip(tmp_path, members, compression=ZIP_STORED):
    path = tmp_path / "example.zip"
    with ZipFile(path, "w", compression) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


class Phone:
    def __init__(self):
        self.answers = PHONE.copy()
        self.calls = []

    def query(self, args):
        assert len(args) == 3 and args[:2] == ["shell", "getprop"]
        self.calls.append(args[2])
        answer = self.answers[args[2]]
        return answer if isinstance(answer, dict) else {"status": "observed", "text": answer}


@pytest.fixture
def phone(monkeypatch):
    fake = Phone()

    def session(serial):
        assert serial == "SERIAL"
        return fake

    monkeypatch.setattr(ota_inspect.dev, "Session", session)
    return fake


def run(source, *args, json_output=True):
    # Register the group for this invocation without changing the main CLI's registration.
    app = copy(cli.app)
    app.registered_groups = [group for group in app.registered_groups if group.name != "ota"]
    app.add_typer(ota_inspect.ota_app, name="ota")
    return CliRunner().invoke(app, ["ota", "inspect", str(source), *args, *(["--json"] if json_output else [])])


@pytest.mark.parametrize("compression", [ZIP_STORED, ZIP_DEFLATED])
def test_reads_ota_metadata_and_payload_without_opening_a_phone(tmp_path, monkeypatch, compression):
    def unexpected_session(serial):
        pytest.fail("An inspection without --serial opened a phone session.")

    monkeypatch.setattr(ota_inspect.dev, "Session", unexpected_session)
    partition = message(1, b"system") + message(7, integer(1, 204800))
    unknown_fixed_fields = varint((61 << 3) | 1) + bytes(8) + varint((62 << 3) | 5) + bytes(4)
    manifest = (integer(3, 4096) + integer(12, 5) + message(13, partition) + unknown_fixed_fields
                + integer(14, 1750000100) + integer(16, 1) + message(13, message(1, b"vendor")))
    path = write_zip(tmp_path, {ota_inspect.METADATA: METADATA,
                              ota_inspect.PAYLOAD: payload(manifest, bytes(1024 * 64))}, compression)
    result = run(path)
    report = json.loads(result.stdout)
    assert result.exit_code == 0
    assert report["schema_version"] == 1 and report["kind"] == "ota"
    assert report["metadata"] == {
        "pre-device": ["oriole", "raven", "bluejay"], "pre-build": METADATA.splitlines()[1].split("=", 1)[1],
        "post-build": METADATA.splitlines()[2].split("=", 1)[1], "post-build-incremental": "124",
        "post-sdk-level": 35, "post-security-patch-level": "2025-06-05", "post-timestamp": 1750000000,
        "ota-type": "AB", "incremental": True,
    }
    assert report["payload"] == {
        "version": 2, "block_size": 4096, "minor_version": 5, "max_timestamp": 1750000100, "partial_update": True,
        "partitions": [{"name": "system", "size": 204800}, {"name": "vendor", "size": None}],
    }
    assert report["mutations"] == [] and report["comparison"] is None
    assert report["note"] == "ADAPT did not check the file's signature."
    assert "system: 204800 bytes" in run(path, json_output=False).stdout


@pytest.mark.parametrize(("changes", "expected", "code"), [
    ({}, "not_older", 0),
    ({"ro.product.device": "bluejay"}, "not_older", 0),
    ({"ro.product.device": "example"}, "wrong_device", 1),
    ({"ro.build.version.security_patch": "2025-07-05"}, "older_patch_level", 1),
    ({"ro.build.date.utc": "1750000001"}, "older_build", 1),
    ({"ro.build.version.security_patch": "2025-02-30", "ro.build.date.utc": "maybe"}, "unknown", 2),
    ({"ro.product.device": "unexpected device"}, "unknown", 2),
])
def test_compares_using_only_read_only_properties(tmp_path, phone, changes, expected, code):
    phone.answers.update(changes)
    path = write_zip(tmp_path, {ota_inspect.METADATA: METADATA})
    result = run(path, "-s", "SERIAL")
    report = json.loads(result.stdout)
    assert result.exit_code == code and report["comparison"] == expected
    assert report["phone"]["sdk_level"] == 35 and report["mutations"] == []
    assert phone.calls == list(PHONE)


@pytest.mark.parametrize(("device", "before", "cutoff", "android"), [
    ("oriole", "2025-05-04", "2025-05-05", 15),
    ("rango", "2026-05-04", "2026-05-05", 16),
])
def test_rollback_warning_is_conditional_until_phone_patch_is_observed(tmp_path, phone, device, before, cutoff, android):
    old = write_zip(tmp_path, {ota_inspect.METADATA: f"pre-device={device}\npost-security-patch-level={before}"})
    result = run(old)
    warning = json.loads(result.stdout)["rollback"][0]
    assert result.exit_code == 1 and not phone.calls
    assert warning["patch_level"] == cutoff and warning["checked_at"] == "2026-12-27"
    assert f"older Android {android} builds" in warning["warning"]
    assert "If the phone has already taken that update" in warning["warning"]
    assert warning["phone_at_or_after_update"] is False
    phone.answers.update({"ro.product.device": device, "ro.build.version.security_patch": cutoff})
    result = run(old, "-s", "SERIAL")
    warning = json.loads(result.stdout)["rollback"][0]
    assert result.exit_code == 1 and warning["phone_at_or_after_update"] is True
    assert "Do not flash this file. The phone may stop starting." in warning["warning"]
    current = write_zip(tmp_path, {ota_inspect.METADATA: f"pre-device={device}\npost-security-patch-level={cutoff}"})
    assert json.loads(run(current).stdout)["rollback"] == []


def test_recognizes_factory_image_without_opening_nested_archive(tmp_path, phone):
    path = write_zip(tmp_path, {"oriole-test.1/image-example.zip": b"not an archive", "oriole-test.1/flash-all.sh": "echo",
                               "oriole-test.1/bootloader-example.img": bytes(32)})
    result = run(path)
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and report["kind"] == "factory_image"
    assert report["factory_image"] == {"codename": "oriole", "build": "test.1"}
    assert report["metadata"] is None and report["payload"] is None
    assert "does not state its patch level" in report["rollback"][0]["warning"]
    assert run(path, "-s", "SERIAL").exit_code == 2
    phone.answers["ro.product.device"] = "example"
    result = run(path, "-s", "SERIAL")
    assert result.exit_code == 1 and json.loads(result.stdout)["comparison"] == "wrong_device"


def test_unknown_zip_and_invalid_serial_never_read_phone(tmp_path, phone):
    path = write_zip(tmp_path, {"notes.txt": "Example."})
    result = run(path, "-s", "SERIAL")
    assert result.exit_code == 2 and json.loads(result.stdout)["kind"] == "unknown"
    path = write_zip(tmp_path, {ota_inspect.METADATA: METADATA})
    result = run(path, "--serial=--wrong")
    assert result.exit_code == 2 and json.loads(result.stdout)["failure"]["id"] == "input.serial_invalid"
    assert not phone.calls


def test_malformed_metadata_stays_unknown(tmp_path, phone):
    path = write_zip(tmp_path, {ota_inspect.METADATA: "post-timestamp=later\rpost-security-patch-level=2025-02-30"})
    result = run(path, "-s", "SERIAL")
    report = json.loads(result.stdout)
    assert result.exit_code == 2 and report["kind"] == "unknown"
    assert report["metadata"]["post-timestamp"] is None and report["metadata"]["post-security-patch-level"] is None
    assert not phone.calls


def test_ambiguous_duplicate_metadata_is_refused(tmp_path):
    path = write_zip(tmp_path, {ota_inspect.METADATA: METADATA})
    with ZipFile(path, "a") as archive, pytest.warns(UserWarning, match="Duplicate name"):
        archive.writestr(ota_inspect.METADATA, "pre-device=example")
    result = run(path)
    assert result.exit_code == 2 and "duplicate" in json.loads(result.stdout)["summary"]


def test_refuses_unanswered_phone(tmp_path, phone):
    path = write_zip(tmp_path, {ota_inspect.METADATA: METADATA})
    phone.answers["ro.product.device"] = {"status": "timeout", "text": None}
    result = run(path, "-s", "SERIAL")
    report = json.loads(result.stdout)
    assert result.exit_code == 2 and report["failure"]["id"] == "device.unanswered"
    assert report["status"] == "refused" and report["mutations"] == []


@pytest.mark.parametrize("manifest", [b"\x80", b"\x6a\x05\x00", b"\x7b", b"\x18" + b"\xff" * 10])
def test_malformed_manifest_is_refused(tmp_path, manifest):
    result = run(write_zip(tmp_path, {ota_inspect.PAYLOAD: payload(manifest)}))
    assert result.exit_code == 2 and json.loads(result.stdout)["status"] == "refused"


def test_size_limits_refuse_before_reading_members(tmp_path):
    header = struct.pack(">4sQQI", b"CrAU", 2, ota_inspect.MAX_MANIFEST + 1, 0)
    result = run(write_zip(tmp_path, {ota_inspect.PAYLOAD: header}))
    assert result.exit_code == 2 and "larger than 32 MiB" in json.loads(result.stdout)["summary"]
    result = run(write_zip(tmp_path, {ota_inspect.METADATA: bytes(ota_inspect.MAX_METADATA + 1)}, ZIP_DEFLATED))
    assert result.exit_code == 2 and "larger than 1 MiB" in json.loads(result.stdout)["summary"]


class Response(io.BytesIO):
    def __init__(self, data, url, status, headers):
        super().__init__(data)
        self.url, self.status, self.headers = url, status, headers

    def geturl(self):
        return self.url


class Opener:
    def __init__(self, data, *, status=206, content_range=None, final_url=None):
        self.data, self.status, self.content_range, self.final_url = data, status, content_range, final_url
        self.calls = []

    def open(self, request, timeout):
        assert timeout == 20 and request.get_header("Accept-encoding") == "identity"
        assert "SERIAL" not in str(request.headers) + request.full_url
        start, end = map(int, re.fullmatch(r"bytes=([0-9]+)-([0-9]+)", request.get_header("Range")).groups())
        self.calls.append((start, end))
        headers = {"Content-Range": self.content_range or f"bytes {start}-{end}/{len(self.data)}"}
        return Response(self.data[start:end + 1], self.final_url or request.full_url, self.status, headers)


def test_https_reads_zip_directory_and_payload_head_in_ranges(tmp_path, monkeypatch, phone):
    path = write_zip(tmp_path, {ota_inspect.METADATA: METADATA,
                              ota_inspect.PAYLOAD: payload(integer(3, 4096), bytes(1024 * 1024))})
    opener = Opener(path.read_bytes())
    monkeypatch.setattr(ota_inspect, "build_opener", lambda *handlers: opener)
    result = run("https://example.com/update.zip", "-s", "SERIAL")
    assert result.exit_code == 0 and json.loads(result.stdout)["payload"]["block_size"] == 4096
    assert opener.calls[0] == (0, 0)
    assert sum(end - start + 1 for start, end in opener.calls) < 16 * 1024


@pytest.mark.parametrize("options", [{"status": 200}, {"content_range": "bytes 1-1/10"},
                                     {"final_url": "http://example.com/update.zip"}])
def test_range_refuses_full_responses_inconsistent_offsets_and_insecure_destinations(options):
    with pytest.raises(ota_inspect.dev.DevelopmentError):
        ota_inspect.RangeReader("https://example.com/update.zip", opener=Opener(b"1234567890", **options))


def test_range_total_budget_includes_probe_and_repeated_reads(monkeypatch):
    monkeypatch.setattr(ota_inspect, "MAX_REMOTE", 6)
    opener = Opener(b"0123456789")
    with ota_inspect.RangeReader("https://example.com/update.zip", opener=opener) as reader:
        assert reader.seek(-3, io.SEEK_END) == 7
        assert reader.read(3) == b"789" and reader.read(10) == b""
        assert reader.seek(-3, io.SEEK_CUR) == 7 and reader.read(2) == b"78"
        with pytest.raises(ota_inspect.dev.DevelopmentError, match="32 MiB"):
            reader.read(1)
    assert opener.calls == [(0, 0), (7, 9), (7, 8)]


@pytest.mark.parametrize("url", ["http://example.com/file.zip", "ftp://example.com/file.zip", "file:///example.zip",
                                 "x://example.com/file.zip",
                                 "https://user@example.com/file.zip", "https://user:pass@example.com/file.zip"])
def test_refuses_other_schemes_and_credentials_before_request(monkeypatch, url):
    def unexpected_opener(*handlers):
        pytest.fail("A refused address opened an HTTP connection.")

    monkeypatch.setattr(ota_inspect, "build_opener", unexpected_opener)
    result = run(url)
    assert result.exit_code == 2 and json.loads(result.stdout)["status"] == "refused"


def test_insecure_redirect_is_rejected_before_following_it():
    redirect = ota_inspect._HttpsRedirect()
    request = ota_inspect.Request("https://example.com/update.zip", headers={"Range": "bytes=0-0"})
    with pytest.raises(ota_inspect.dev.DevelopmentError, match="HTTPS"):
        redirect.redirect_request(request, None, 302, "Found", {}, "http://example.com/update.zip")
    follow = redirect.redirect_request(request, None, 302, "Found", {}, "https://example.com/next.zip")
    assert follow.get_header("Range") == "bytes=0-0"
