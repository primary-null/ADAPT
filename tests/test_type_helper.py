"""Offline checks for the bundled Unicode paste and key helper."""

import json
import shutil
from dataclasses import replace
from subprocess import CompletedProcess
from zipfile import ZipFile

import pytest

from adapt_adb import helper_jar, keys, type_helper
from adapt_adb.safety import match_agent_shell_shape, validate_adb_args


def test_jar_and_source_match_the_receipt(tmp_path):
    bundle = type_helper.load()
    receipt = json.loads((type_helper.RESOURCE / "build.json").read_text(encoding="utf-8"))
    assert bundle.name == type_helper.NAME
    assert bundle.sha256 == receipt["jar_sha256"]
    assert receipt["entry"] == type_helper.ENTRY
    assert receipt["min_api"] == 29
    with ZipFile(bundle.jar) as jar:
        assert jar.read("classes.dex").startswith(b"dex\n")

    for name in ("build.json", "AdaptType.java", bundle.jar.name):
        shutil.copy(type_helper.RESOURCE / name, tmp_path)
    (tmp_path / "AdaptType.java").write_text("// Changed source", encoding="utf-8")
    with pytest.raises(helper_jar.HelperBundleError):
        helper_jar.load(tmp_path, type_helper.NAME, "AdaptType.java", type_helper.ENTRY)


def test_paste_shape_takes_no_text():
    bundle = type_helper.load()
    argv = type_helper.paste_argv(bundle)
    assert argv == [
        "shell", "-T", "app_process", f"-Djava.class.path={bundle.remote_path}",
        "/", type_helper.ENTRY, "paste", "0",
    ]
    assert match_agent_shell_shape(argv) == "type_paste"
    assert match_agent_shell_shape([*argv, "extra"]) is None
    assert match_agent_shell_shape(argv[:-1]) is None
    validate_adb_args(argv)


@pytest.mark.parametrize(("name", "numbers"), [
    ("CTRL+C", ["113", "31"]),
    ("ALT+SHIFT+TAB", ["57", "59", "61"]),
    ("META+CTRL+ALT+F12", ["117", "113", "57", "142"]),
    ("SHIFT+META+ALT+CTRL+0", ["59", "117", "57", "113", "7"]),
])
def test_key_shapes_preserve_the_order(name, numbers):
    bundle = type_helper.load()
    argv = type_helper.keys_argv(bundle, keys.parse_key(name), display=9999)
    assert argv == [
        "shell", "-T", "app_process", f"-Djava.class.path={bundle.remote_path}",
        "/", type_helper.ENTRY, "keys", "9999", *numbers,
    ]
    assert match_agent_shell_shape(argv) == f"type_keys{len(numbers)}"
    assert match_agent_shell_shape([*argv[:8], "31", *numbers[1:]]) is None
    validate_adb_args(argv)


@pytest.mark.parametrize("display", [-1, True, 10000, "00", "01", "١", "0;id"])
def test_invalid_display_is_refused(display):
    bundle = type_helper.load()
    with pytest.raises(type_helper.TypeHelperError):
        type_helper.paste_argv(bundle, display)
    with pytest.raises(type_helper.TypeHelperError):
        type_helper.keys_argv(bundle, keys.parse_key("CTRL+C"), display)


def test_another_helper_jar_is_refused():
    bundle = replace(type_helper.load(), name="adapt-touch")
    with pytest.raises(type_helper.TypeHelperError):
        type_helper.paste_argv(bundle)


@pytest.mark.parametrize("codes", [
    (),
    ("KEYCODE_A",),
    ("KEYCODE_A", "KEYCODE_CTRL_LEFT"),
    ("KEYCODE_CTRL_LEFT", "KEYCODE_SHIFT_LEFT"),
    ("KEYCODE_CTRL_LEFT", "KEYCODE_CTRL_LEFT", "KEYCODE_A"),
    ("KEYCODE_CTRL_LEFT", "KEYCODE_ALT_LEFT", "KEYCODE_SHIFT_LEFT", "KEYCODE_META_LEFT", "KEYCODE_A", "KEYCODE_B"),
    ("KEYCODE_CTRL_LEFT", "KEYCODE_UNKNOWN"),
    ("KEYCODE_CTRL_LEFT", "31;id"),
])
def test_invalid_key_codes_are_refused(codes):
    with pytest.raises(type_helper.TypeHelperError):
        type_helper.keys_argv(type_helper.load(), codes)


def test_key_code_table_covers_the_public_key_names():
    codes = type_helper.KEY_CODES
    assert set(codes) == {f"KEYCODE_{name}" for name in keys.KEYS} | set(keys.MODIFIERS.values())
    assert len(codes) == len(set(codes.values()))
    for name in keys.KEYS:
        assert type_helper.keys_argv(type_helper.load(), keys.parse_key(f"CTRL+{name}"))[-1] == str(
            codes[f"KEYCODE_{name}"]
        )


def test_valid_paste_text_is_encoded_without_changes():
    text = "é 中文 👩\u200d💻 e\u0301"
    assert type_helper.needs_paste(text)
    assert not type_helper.needs_paste("Enter text")
    assert type_helper.check_text(text) == text.encode("utf-8")
    assert type_helper.check_text("🙂" * 2000) == "🙂".encode() * 2000


@pytest.mark.parametrize("text", [
    "", "a" * 2001, "🙂" * 2049,
    "a\x00b", "a\x1fb", "a\x7fb", "a\x80b", "a\x9fb", "a\u2028b", "a\u2029b",
    "a\nb", "a\rb", "a\tb", "\ud800", "a\udfff",
])
def test_invalid_paste_text_is_refused(text):
    with pytest.raises(type_helper.TypeHelperError) as exc:
        type_helper.check_text(text)
    assert exc.value.failure_id == "input.text_invalid"


@pytest.mark.parametrize(("code", "stdout", "status", "restored"), [
    (0, "ADAPT_TYPE ok\n", "ok", True),
    (0, "link output\r\nADAPT_TYPE ok clipboard_not_restored\r\n", "ok", False),
    (3, "ADAPT_TYPE clipboard_busy\n", "clipboard_busy", None),
    (1, "ADAPT_TYPE failed text_invalid\n", "failed", None),
    (1, "ADAPT_TYPE failed IllegalStateException clipboard_not_restored\n", "failed", False),
    (2, "ADAPT_TYPE usage\n", "failed", None),
    (5, "ADAPT_TYPE timeout clipboard_not_restored\n", "failed", False),
    (5, "ADAPT_TYPE ok\n", "failed", None),
    (0, "ADAPT_TYPE clipboard_busy\n", "failed", None),
    (0, "ADAPT_TYPE ok extra\n", "failed", None),
    (0, "ADAPT_TYPE ok\nADAPT_TYPE ok\n", "failed", None),
    (0, "", "failed", None),
])
def test_outcome(code, stdout, status, restored):
    assert type_helper.outcome(code, stdout) == {"status": status, "clipboard_restored": restored}


@pytest.mark.parametrize("sdk", [29, 30, 34])
def test_key_fallback_keeps_order_and_counts_completed_presses(sdk):
    calls = []

    def run(command):
        calls.append(command)
        if command[0] == "getprop":
            return CompletedProcess(command, 0, str(sdk), "")
        if command[1] == "keycombination":
            return CompletedProcess(command, 1, "", "Error: Unknown command: keycombination")
        return CompletedProcess(command, 0, "", "")

    def combine(codes):
        calls.append(["helper", *codes])
        return True

    result = keys.send(keys.plan(["TAB", "SPACE", "CTRL+C", "ENTER", "ALT+TAB"]), run, str, combine)
    assert result == {"ok": True, "presses_sent": 5}
    assert calls == [
        ["getprop", "ro.build.version.sdk"],
        ["input", "keyevent", "KEYCODE_TAB", "KEYCODE_SPACE"],
        *([["input", "keycombination", "KEYCODE_CTRL_LEFT", "KEYCODE_C"]] if sdk == 34 else []),
        ["helper", "KEYCODE_CTRL_LEFT", "KEYCODE_C"],
        ["input", "keyevent", "KEYCODE_ENTER"],
        ["helper", "KEYCODE_ALT_LEFT", "KEYCODE_TAB"],
    ]


def test_key_fallback_stops_on_partial_failure():
    calls = []

    def run(command):
        calls.append(command)
        return CompletedProcess(command, 0, "30" if command[0] == "getprop" else "", "")

    def combine(codes):
        calls.append(["helper", *codes])
        return codes == keys.parse_key("CTRL+C")

    result = keys.send(keys.plan(["CTRL+C", "TAB", "ALT+TAB", "ENTER"]), run, str, combine)
    assert result == {
        "error": "key_combination_unsupported", "message": keys.HELPER_FAILED, "presses_sent": 2,
    }
    assert calls == [
        ["getprop", "ro.build.version.sdk"], ["helper", "KEYCODE_CTRL_LEFT", "KEYCODE_C"],
        ["input", "keyevent", "KEYCODE_TAB"], ["helper", "KEYCODE_ALT_LEFT", "KEYCODE_TAB"],
    ]


@pytest.mark.parametrize("code", [0, 1])
def test_native_keycombination_result_is_kept_when_the_command_exists(code):
    calls = []

    def run(command):
        calls.append(command)
        if command[0] == "getprop":
            return CompletedProcess(command, 0, "31", "")
        return CompletedProcess(command, code, "", "")

    def combine(codes):
        pytest.fail(f"Fallback called for {codes}")

    result = keys.send(keys.plan(["CTRL+C"]), run, lambda _: "native error", combine)
    if code:
        assert result == {"error": "adb_error", "message": "native error", "presses_sent": 0}
    else:
        assert result == {"ok": True, "presses_sent": 1}
    assert calls[-1] == ["input", "keycombination", "KEYCODE_CTRL_LEFT", "KEYCODE_C"]
