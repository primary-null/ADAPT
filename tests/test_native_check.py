"""`adapt app native-check` judges synthetic APKs and ELF headers; it extracts nothing and never passes bad input."""
from __future__ import annotations

import json
import struct
import warnings
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import dev_options
from adapt_adb import native_check as nc
from adapt_adb.development import app_app
from tests.fake_device import FakeDevice

runner = CliRunner()
SERIAL = "SERIAL1"
ARM64 = "lib/arm64-v8a/libexample.so"
ARM32 = "lib/armeabi-v7a/libexample.so"
LOAD, RELRO, R, RW = 1, 0x6474E552, 4, 6


def elf(bits=64, align=16384, segments=None, *, phnum=None, table=None, endian=1) -> bytes:
    """A library made of headers only. A segment is (type, offset, address, file size, memory size, flags, align)."""
    segments = segments or [(LOAD, 0, 0, 64, 64, 5, align), (LOAD, 64, align + 64, 16, 32, RW, align)]
    wide = bits == 64
    header_size, entry = (64, 56) if wide else (52, 32)
    table = header_size if table is None else table
    ident = b"\x7fELF" + bytes([2 if wide else 1, endian, 1]) + bytes(9)
    header = struct.pack("<HHIQQQIHHHHHH" if wide else "<HHIIIIIHHHHHH", 3, 183, 1, 0, table, 0, 0, header_size, entry,
                         len(segments) if phnum is None else phnum, 0, 0, 0)
    body = b""
    for kind, offset, address, file_size, memory_size, flags, alignment in segments:
        if wide:
            body += struct.pack("<IIQQQQQQ", kind, flags, offset, address, address, file_size, memory_size, alignment)
        else:
            body += struct.pack("<IIIIIIII", kind, offset, address, address, file_size, memory_size, flags, alignment)
    start = ident + header
    return start + bytes(max(0, table - len(start))) + body + bytes(128)


def manifest(package="com.example.app", version=42, split=None, required=None, *, utf16=False) -> bytes:
    """A compiled AndroidManifest.xml with only its first element."""
    strings = ["manifest", "package", "versionCode", "split", "requiredSplitTypes", package, split or "", required or ""]
    if utf16:
        encoded = [struct.pack("<H", len(s)) + s.encode("utf-16-le") + bytes(2) for s in strings]
    else:
        encoded = [struct.pack("BB", len(s), len(s.encode())) + s.encode() + b"\0" for s in strings]
    offsets = [sum(map(len, encoded[:i])) for i in range(len(encoded))]
    text = b"".join(encoded)
    text += bytes(-len(text) % 4)
    strings_start = 28 + 4 * len(strings)
    pool = struct.pack("<HHIIIIII", 0x0001, 28, strings_start + len(text), len(strings), 0, 0 if utf16 else 0x100, strings_start, 0)
    pool += struct.pack(f"<{len(offsets)}I", *offsets) + text

    def attribute(name, raw=None, number=None):
        value = 0xFFFFFFFF if raw is None else raw
        return struct.pack("<IIIHBBI", 0xFFFFFFFF, name, value, 8, 0, 0x10 if raw is None else 3, number if raw is None else raw)

    attributes = [attribute(1, raw=5), attribute(2, number=version)]
    if split:
        attributes.append(attribute(3, raw=6))
    if required:
        attributes.append(attribute(4, raw=7))
    element = struct.pack("<IIHHHHHH", 0xFFFFFFFF, 0, 20, 20, len(attributes), 0, 0, 0) + b"".join(attributes)
    element = struct.pack("<HHIII", 0x0102, 16, 16 + len(element), 1, 0xFFFFFFFF) + element
    return struct.pack("<HHI", 0x0003, 8, 8 + len(pool) + len(element)) + pool + element


def make_apk(path: Path, libraries=(), *, meta=None, extra_entries=()) -> Path:
    """`libraries` holds (name, data) or (name, data, {"stored": bool, "at": remainder modulo 16384})."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        if meta is not False:
            archive.writestr("AndroidManifest.xml", manifest() if meta is None else meta, compress_type=zipfile.ZIP_DEFLATED)
        for name, data, *options in libraries:
            options = options[0] if options else {}
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_STORED if options.get("stored", True) else zipfile.ZIP_DEFLATED
            if info.compress_type == zipfile.ZIP_STORED:
                pad = (options.get("at", 0) - (archive.fp.tell() + 30 + len(name.encode()))) % 16384
                pad += 16384 if 0 < pad < 4 else 0
                if pad:
                    info.extra = struct.pack("<HH", 0xD935, pad - 4) + bytes(pad - 4)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # the duplicate-name test writes a name twice on purpose
                archive.writestr(info, data)
        for name, data in extra_entries:
            archive.writestr(name, data)
    return path


def check(tmp_path, *libraries, **kwargs):
    return nc.check_native([make_apk(tmp_path / "app.apk", libraries, **kwargs)])


def only(report):
    assert len(report["libraries"]) == 1
    return report["libraries"][0]


def patch_central(path: Path, name: str, field: int, value: int) -> None:
    """Overwrite a 32-bit field of one central directory record."""
    data = bytearray(path.read_bytes())
    at = data.find(b"PK\x01\x02")
    while data[at + 46:at + 46 + len(name)] != name.encode():
        at = data.find(b"PK\x01\x02", at + 4)
    struct.pack_into("<I", data, at + field, value)
    path.write_bytes(data)


# --- verdicts -----------------------------------------------------------------------------------

def test_aligned_library_is_ready(tmp_path):
    report = check(tmp_path, (ARM64, elf()))
    library = only(report)
    assert (report["status"], report["exit_code"], library["verdict"]) == ("ready", 0, "ready")
    assert library["stored_uncompressed"] is True and library["zip_aligned"] is True and library["zip_offset"] % 16384 == 0
    assert library["min_load_alignment"] == 16384 and library["segments_congruent"] is True
    assert report["package"] == "com.example.app" and report["phone"] is None
    assert "necessary, not sufficient" in report["note"] and report["guide"].endswith("page-sizes")


def test_4kb_elf_alignment_asks_for_a_rebuild(tmp_path):
    report = check(tmp_path, (ARM64, elf(align=4096)))
    library = only(report)
    assert (report["status"], report["exit_code"]) == ("not_ready", 1)
    assert library["causes"] == ["elf_alignment"] and library["min_load_alignment"] == 4096
    assert nc.FIX_ELF in library["reason"] and nc.FIX_ZIP not in library["reason"]


def test_smallest_load_alignment_decides(tmp_path):
    segments = [(LOAD, 0, 0, 64, 64, 5, 65536), (LOAD, 64, 4160, 16, 16, RW, 4096)]
    assert only(check(tmp_path, (ARM64, elf(segments=segments))))["min_load_alignment"] == 4096


def test_offset_and_address_must_agree(tmp_path):
    segments = [(LOAD, 0, 0, 64, 64, 5, 16384), (LOAD, 64, 16384 + 128, 16, 16, RW, 16384)]
    library = only(check(tmp_path, (ARM64, elf(segments=segments))))
    assert library["segments_congruent"] is False and library["causes"] == ["elf_alignment"]


def test_misplaced_in_the_zip_asks_for_packaging(tmp_path):
    library = only(check(tmp_path, (ARM64, elf(), {"at": 4096})))
    assert library["causes"] == ["zip_alignment"] and library["zip_offset"] % 16384 == 4096
    assert nc.FIX_ZIP in library["reason"] and nc.FIX_ELF not in library["reason"]


def test_both_causes_are_named(tmp_path):
    library = only(check(tmp_path, (ARM64, elf(align=4096), {"at": 4096})))
    assert library["causes"] == ["elf_alignment", "zip_alignment"]


def test_compressed_library_needs_no_zip_alignment(tmp_path):
    library = only(check(tmp_path, (ARM64, elf(), {"stored": False})))
    assert library["verdict"] == "ready" and library["stored_uncompressed"] is False
    assert library["zip_offset"] is None and library["zip_aligned"] is None
    assert only(check(tmp_path, (ARM64, elf(align=4096), {"stored": False})))["causes"] == ["elf_alignment"]


@pytest.mark.parametrize("segments,good", [
    # The first, second and fourth examples on Google's page.
    ([(LOAD, 0, 0, 64, 0xCFAF0, 5, 0x4000), (LOAD, 64, 0xDFAF0 - 0xDFAF0 % 0x4000 + 64, 16, 0x4510, RW, 0x4000),
      (RELRO, 64, 0xDC040, 16, 0x1510, 4, 1)], False),
    ([(LOAD, 0, 0, 64, 64, 5, 0x4000), (LOAD, 64, 0x4040, 16, 0x8000, RW, 0x4000), (RELRO, 64, 0x4040, 16, 0x3FC0, 4, 1)], True),
    ([(LOAD, 0, 0, 64, 64, 5, 0x4000), (LOAD, 64, 0x4040, 16, 0x980, RW, 0x4000), (RELRO, 64, 0x4040, 16, 0x980, 4, 1)], True),
    # RELRO alone in its segment, but the next writable segment starts in the same 16 KB page.
    ([(LOAD, 64, 0x4040, 16, 0x100, RW, 0x4000), (LOAD, 64, 0x4340, 16, 0x100, RW, 0x100),
      (RELRO, 64, 0x4040, 16, 0x100, 4, 1)], False),
])
def test_relro_sharing_a_page_with_writable_data(tmp_path, segments, good):
    library = only(check(tmp_path, (ARM64, elf(segments=segments))))
    assert library["relro_ok"] is good
    if good:
        assert library["verdict"] == "ready"
    else:
        assert library["verdict"] == "not_aligned"


def test_relro_is_its_own_cause(tmp_path):
    segments = [(LOAD, 64, 0x4040, 16, 0x2000, RW, 0x4000), (RELRO, 64, 0x4040, 16, 0x100, 4, 1)]
    library = only(check(tmp_path, (ARM64, elf(segments=segments))))
    assert library["causes"] == ["elf_relro"] and "RELRO" in library["reason"]


def test_32_bit_only_is_not_affected(tmp_path):
    report = check(tmp_path, (ARM32, elf(32, align=4096), {"at": 4}))
    assert only(report)["verdict"] == "not_affected"
    assert (report["status"], report["exit_code"]) == ("ready", 0) and "only 32-bit" in report["summary"]


def test_mixed_abis_judge_only_64_bit(tmp_path):
    report = check(tmp_path, (ARM32, elf(32, align=4096)), ("lib/x86/libexample.so", elf(32, align=4096)),
                   (ARM64, elf()), ("lib/x86_64/libexample.so", elf(align=4096)))
    verdicts = {item["abi"]: item["verdict"] for item in report["libraries"]}
    assert verdicts == {"armeabi-v7a": "not_affected", "x86": "not_affected", "arm64-v8a": "ready", "x86_64": "not_aligned"}
    assert report["status"] == "not_ready" and "1 of 2" in report["summary"]
    assert report["libraries"][0]["abi"] == "x86_64"  # problems first


def test_only_direct_lib_so_files_count(tmp_path):
    report = check(tmp_path, extra_entries=[("assets/libx.so", b"x"), ("lib/arm64-v8a/sub/libx.so", b"x"),
                                            ("lib/arm64-v8a/notes.txt", b"x")])
    assert (report["status"], report["exit_code"], report["libraries"]) == ("no_native_code", 0, [])
    assert "give all of them" in report["note"]


@pytest.mark.parametrize("utf16", [False, True])
def test_manifest_strings_in_both_encodings(tmp_path, utf16):
    report = check(tmp_path, (ARM64, elf()), meta=manifest("com.example.other", utf16=utf16))
    assert report["package"] == "com.example.other" and report["status"] == "ready"


@pytest.mark.parametrize("cut", [4, 12, 60, -30])
def test_damaged_manifest_is_incomplete(tmp_path, cut):
    report = check(tmp_path, (ARM64, elf()), meta=manifest()[:cut])
    assert report["status"] == "incomplete" and "manifest" in report["problems"][0]


# --- split APKs ---------------------------------------------------------------------------------

def build(tmp_path, split_meta=None, base_meta=None, library=None):
    base = make_apk(tmp_path / "base.apk", meta=base_meta)
    split = make_apk(tmp_path / "split.apk", [(ARM64, library or elf())], meta=split_meta or manifest(split="config.arm64_v8a"))
    return base, split


def test_base_and_split_apks_are_one_build(tmp_path):
    report = nc.check_native(list(build(tmp_path)))
    assert report["status"] == "ready" and only(report)["apk"] == "split.apk"
    assert [item["split"] for item in report["apks"]] == [None, "config.arm64_v8a"]


def test_missing_base_is_incomplete(tmp_path):
    report = nc.check_native([build(tmp_path)[1]])
    assert (report["status"], report["exit_code"]) == ("incomplete", 2)
    assert "base APK is missing" in report["problems"][0]


def test_misaligned_split_without_base_is_still_not_ready(tmp_path):
    report = nc.check_native([build(tmp_path, library=elf(align=4096))[1]])
    assert (report["status"], report["exit_code"]) == ("not_ready", 1) and report["problems"]


@pytest.mark.parametrize("split_meta,words", [
    (manifest("com.example.other", split="config.arm64_v8a"), "different apps"),
    (manifest(version=43, split="config.arm64_v8a"), "different version codes"),
    (manifest(), "More than one base"),
])
def test_apks_that_are_not_one_build(tmp_path, split_meta, words):
    report = nc.check_native(list(build(tmp_path, split_meta)))
    assert report["status"] == "incomplete" and any(words in problem for problem in report["problems"])


def test_same_split_twice(tmp_path):
    base, split = build(tmp_path)
    again = tmp_path / "other" / "split.apk"
    again.parent.mkdir()
    again.write_bytes(split.read_bytes())
    report = nc.check_native([base, split, again])
    assert report["status"] == "incomplete" and report["apks"][2]["file"] == "split.apk (2)"
    assert any("same split" in problem for problem in report["problems"])


def test_base_that_needs_an_abi_split(tmp_path):
    base = make_apk(tmp_path / "base.apk", meta=manifest(required="base__abi,base__density"))
    report = nc.check_native([base])
    assert report["status"] == "incomplete" and "processor" in report["problems"][0]


# --- untrusted input ----------------------------------------------------------------------------

@pytest.mark.parametrize("data", [
    b"", b"not an elf file at all, just text", elf()[:40], elf()[:90], elf(endian=2),
    elf(phnum=0), elf(phnum=0xFFFF), elf(phnum=100), elf(table=8), elf(table=10**6)[:200],
    elf(segments=[(RELRO, 0, 0, 0, 8, 4, 1)]),
    elf(segments=[(LOAD, 10**9, 0, 16, 16, 5, 16384)]),
    elf(segments=[(LOAD, 0, 0, 64, 8, 5, 16384)]),
    elf(segments=[(LOAD, 0, 0, 64, 64, 5, 12288)]),
    elf(segments=[(LOAD, 0, 0, 64, 64, 5, 16384), (RELRO, 0, 10**9, 8, 8, 4, 1)]),
])
@pytest.mark.parametrize("stored", [True, False])
def test_truncated_or_lying_elf_is_unreadable(tmp_path, data, stored):
    report = check(tmp_path, (ARM64, data, {"stored": stored}))
    assert only(report)["verdict"] == "unreadable" and only(report)["reason"]
    assert (report["status"], report["exit_code"]) == ("incomplete", 2)


@pytest.mark.parametrize("name,bits", [(ARM64, 32), (ARM32, 64)])
def test_code_in_the_wrong_processor_folder(tmp_path, name, bits):
    assert only(check(tmp_path, (name, elf(bits))))["verdict"] == "unreadable"


def test_compressed_headers_too_far_away(tmp_path, monkeypatch):
    monkeypatch.setattr(nc, "MAX_HEADER_REACH", 1000)
    far = (ARM64, elf(table=5000), {"stored": False})
    assert "too far" in only(check(tmp_path, far))["reason"]
    assert only(check(tmp_path, (ARM64, elf(table=5000))))["verdict"] == "ready"  # stored: a seek costs nothing


def test_total_decompression_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(nc, "MAX_INFLATED", 300)
    report = check(tmp_path, (ARM64, elf(), {"stored": False}), ("lib/x86_64/libexample.so", elf(), {"stored": False}))
    assert sorted(item["verdict"] for item in report["libraries"]) == ["ready", "unreadable"]


@pytest.mark.parametrize("name", [ARM64, "AndroidManifest.xml"])
def test_duplicate_names_are_incomplete(tmp_path, name):
    report = check(tmp_path, (ARM64, elf()), (name, elf()))
    assert report["status"] == "incomplete" and "same file name twice" in report["problems"][0]
    assert report["libraries"] == []


@pytest.mark.parametrize("field,value", [
    (20, 10**6),  # compressed size runs into the next entry
    (42, 0),  # local header offset points at another entry
    (24, 10**6),  # uncompressed size disagrees
])
def test_lying_directory_never_passes(tmp_path, field, value):
    path = make_apk(tmp_path / "app.apk", [(ARM64, elf()), ("lib/x86_64/libexample.so", elf())])
    patch_central(path, ARM64, field, value)
    report = nc.check_native([path])
    assert (report["status"], report["exit_code"]) == ("incomplete", 2)


def test_oversized_directory_is_refused_before_it_is_loaded(tmp_path, monkeypatch):
    monkeypatch.setattr(nc, "MAX_DIRECTORY_BYTES", 10)
    report = check(tmp_path)
    assert report["status"] == "incomplete" and "too large" in report["problems"][0]


def test_too_many_files_and_libraries(tmp_path, monkeypatch):
    monkeypatch.setattr(nc, "MAX_LIBRARIES", 1)
    report = check(tmp_path, (ARM64, elf()), (ARM32, elf(32)))
    assert report["status"] == "incomplete" and "too many native libraries" in report["problems"][0]
    monkeypatch.setattr(nc, "MAX_ENTRIES", 1)
    assert "too many files" in check(tmp_path, (ARM64, elf()))["problems"][0]


def test_not_an_apk(tmp_path):
    text = tmp_path / "notes.apk"
    text.write_text("hello")
    empty = tmp_path / "empty.apk"
    empty.write_bytes(b"")
    plain_zip = make_apk(tmp_path / "plain.zip", meta=False)
    bad_manifest = make_apk(tmp_path / "bad.apk", meta=b"<manifest/>")
    for path in (text, empty, plain_zip, bad_manifest, tmp_path / "missing.apk", tmp_path):
        report = nc.check_native([path])
        assert (report["status"], report["exit_code"]) == ("incomplete", 2), path
        assert report["apks"][0]["readable"] is False and str(tmp_path) not in json.dumps(report)


def test_names_are_cleaned_before_printing(tmp_path):
    report = check(tmp_path, ("lib/arm64-v8a/lib\x1b[31m\u202e.so", elf()))
    assert only(report)["name"] == "lib?[31m?.so"
    text = "\n".join(nc.render(report))
    assert "\x1b" not in text and "\u202e" not in text


def test_nothing_is_extracted(tmp_path):
    check(tmp_path, (ARM64, elf()), ("lib/x86_64/libexample.so", elf(), {"stored": False}))
    assert [item.name for item in tmp_path.iterdir()] == ["app.apk"]


# --- the command --------------------------------------------------------------------------------

def test_json_output_and_exit_codes_with_a_path_with_spaces(tmp_path):
    good = make_apk(tmp_path / "my builds (release)" / "app release.apk", [(ARM64, elf())])
    result = runner.invoke(app_app, ["native-check", str(good), "--json"])
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and report["status"] == "ready" and "failure" not in report
    assert report["apks"][0]["file"] == "app release.apk" and "my builds" not in result.stdout

    bad = make_apk(tmp_path / "my builds (release)" / "old.apk", [(ARM64, elf(align=4096))])
    result = runner.invoke(app_app, ["native-check", str(bad), "--json"])
    assert result.exit_code == 1 and json.loads(result.stdout)["failure"]["id"] == "app.native_not_ready"

    result = runner.invoke(app_app, ["native-check", str(tmp_path / "none.apk"), "--json"])
    assert result.exit_code == 2 and json.loads(result.stdout)["failure"]["id"] == "app.native_incomplete"


def test_human_output_is_one_line_per_library(tmp_path):
    path = make_apk(tmp_path / "app.apk", [(ARM64, elf()), ("lib/x86_64/libold.so", elf(align=4096))])
    result = runner.invoke(app_app, ["native-check", str(path)])
    lines = result.stdout.splitlines()
    assert result.exit_code == 1
    assert lines[0].startswith("libold.so  x86_64  not aligned: ") and lines[1].startswith("libexample.so  arm64-v8a  ready: ")
    assert lines[2].startswith("Verdict: not ready (1 of 2")


def test_many_libraries_list_problems_and_count_the_rest(tmp_path):
    libraries = [(f"lib/arm64-v8a/lib{i:02}.so", elf()) for i in range(14)] + [("lib/arm64-v8a/libold.so", elf(align=4096))]
    text = nc.render(check(tmp_path, *libraries))
    assert text[0].startswith("libold.so") and text[1] == "Not listed: 14 ready, 0 not affected (32-bit). --json lists every library."
    assert len(text) == 4


@pytest.fixture
def phone(monkeypatch, tmp_path):
    monkeypatch.setattr(dev_options, "preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr(dev_options, "resolve_adb", lambda: Path("adb"))
    monkeypatch.setattr(dev_options, "_LOCK_ROOT", tmp_path / "locks")
    device = FakeDevice()
    monkeypatch.setattr(dev_options, "_run_process", device)
    return device


@pytest.mark.parametrize("page_size,proves,words", [("4096", False, "proves nothing"), ("16384", True, "compatibility mode")])
def test_phone_page_size_says_what_it_can_prove(tmp_path, phone, page_size, proves, words):
    phone.page_size = page_size
    path = make_apk(tmp_path / "app.apk", [(ARM64, elf())])
    result = runner.invoke(app_app, ["native-check", str(path), "-s", SERIAL, "--json"])
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and report["phone"]["page_size"] == int(page_size)
    assert report["phone"]["can_test_16kb"] is proves and words in report["phone"]["meaning"]
    assert phone.writes() == []
    assert "Phone: " in runner.invoke(app_app, ["native-check", str(path), "-s", SERIAL]).stdout


def test_unreadable_phone_is_unknown_and_does_not_change_the_apk_verdict(tmp_path, phone):
    phone.fail = lambda shell: "error: device offline"
    path = make_apk(tmp_path / "app.apk", [(ARM64, elf())])
    result = runner.invoke(app_app, ["native-check", str(path), "-s", SERIAL, "--json"])
    report = json.loads(result.stdout)
    assert result.exit_code == 0 and report["status"] == "ready"
    assert report["phone"]["page_size"] is None and report["phone"]["can_test_16kb"] is None
    assert report["failure"]["id"] == report["phone"]["failure_id"]


def test_a_bad_serial_is_refused(tmp_path):
    path = make_apk(tmp_path / "app.apk")
    result = runner.invoke(app_app, ["native-check", str(path), "-s", " bad ", "--json"])
    assert result.exit_code == 2 and json.loads(result.stdout)["failure"]["id"] == "input.serial_invalid"
