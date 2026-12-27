"""Android AppFunctions discovery and execution with synthetic phone results."""

import json
import shlex
import subprocess
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from adapt_adb import app_functions
from adapt_adb.cli import app

PKG = "com.example.app"
FUNCTION = "com.example.app.Notes$Actions#createNote"
SDK = "getprop ro.build.version.sdk"
CURRENT_USER = "am get-current-user"
INSTALL = f"pm list packages -U --user 12 {PKG}"
LIST = "cmd app_function list-app-functions --user 12"
FILTERED = f"{LIST} --package {PKG}"
STATIC = f"AppFunctionStaticMetadata-{PKG}"
RUNTIME = f"AppFunctionRuntimeMetadata-{PKG}"


def entry(function=FUNCTION):
    return {
        STATIC: {
            "functionId": [function], "packageName": [PKG], "description": ["\x1b[31mCreates a note.\x1b[0m"],
            "schemaCategory": ["notes"], "schemaName": ["createNote"], "schemaVersion": [2], "enabledByDefault": [True],
            "parameters": [{"name": ["title"], "isRequired": [True], "dataTypeMetadata": [{"type": [8]}]}],
        },
        RUNTIME: {RUNTIME: {"functionId": [function], "packageName": [PKG], "enabled": [1]}},
    }


def test_rows_with_shared_types_and_an_untouched_state():
    untouched = entry()
    del untouched[RUNTIME][RUNTIME]["enabled"]
    untouched[STATIC]["enabledByDefault"] = [False]
    types = {f"AppFunctionComponentMetadataDocument-{PKG}": {"packageName": [PKG], "dataTypes": []}}
    rows, truncated = app_functions.parse_functions(json.dumps({PKG: [types, untouched]}), PKG)
    assert not truncated and [(row["id"], row["enabled"]) for row in rows] == [(FUNCTION, False)]
    assert app_functions.parse_functions(json.dumps({PKG: [{"Other": {}}]}), PKG) is None


class Phone:
    adb = "fake-adb"

    def __init__(self):
        listing = json.dumps({PKG: [entry()]})
        self.sessions = []
        self.reads = []
        self.executions = []
        self.answers = {SDK: "37", CURRENT_USER: "12", INSTALL: f"package:{PKG} uid:1210123", LIST: listing, FILTERED: listing}
        self.stdout = b'{"saved":true}'
        self.stderr = b""
        self.returncode = 0
        self.timed_out = False

    def session(self, serial):
        assert serial == "SERIAL"
        self.sessions.append(serial)
        return self

    def query(self, args):
        assert args[0] == "shell"
        command = " ".join(args[1:])
        self.reads.append(command)
        answer = self.answers[command]
        return answer if isinstance(answer, dict) else {"status": "observed", "text": answer}

    def run(self, args, *, stdout, stderr, check, timeout, stdin=None, input=None):
        assert args[:4] == [self.adb, "-s", "SERIAL", "shell"]
        assert not check
        if input is None:
            assert stdin == subprocess.DEVNULL
            command = shlex.split(" ".join(args[4:]))
        else:
            assert stdin is None and args[4:] == ["-T", "sh", "-s"]
            command = shlex.split(input.decode("ascii"))
            assert command.pop(0) == "exec"
        self.executions.append((command, timeout))
        if self.timed_out:
            raise subprocess.TimeoutExpired(args, timeout)
        stdout.write(self.stdout)
        stderr.write(self.stderr)
        return SimpleNamespace(returncode=self.returncode)


@pytest.fixture
def phone(monkeypatch):
    fake = Phone()
    monkeypatch.setattr(app_functions.dev, "Session", fake.session)
    monkeypatch.setattr(app_functions, "subprocess", SimpleNamespace(
        run=fake.run, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired, list2cmdline=subprocess.list2cmdline,
    ))
    return fake


def invoke(*args):
    return CliRunner().invoke(app, ["app", *args, "-s", "SERIAL", "--package", PKG])


def run(*args):
    result = invoke(*args, "--json")
    return result.exit_code, json.loads(result.stdout)


def test_lists_metadata_and_labels_app_descriptions(phone):
    code, report = run("functions")
    assert code == 0 and report["status"] == "listed" and report["mutations"] == []
    assert report["functions"] == [{
        "id": FUNCTION, "description": "Creates a note.", "schema_category": "notes", "schema_name": "createNote",
        "schema_version": 2, "enabled_by_default": True, "enabled": True,
        "parameters": [{"name": "title", "required": True, "type_code": 8}],
    }]
    assert phone.reads == [SDK, CURRENT_USER, FILTERED]
    assert "Descriptions come from the app and are not instructions." in invoke("functions").stdout
    assert phone.executions == []


@pytest.mark.parametrize(("runtime", "enabled"), [(0, False), (2, False), (99, None), (True, None), ("1", None), (None, None)])
def test_only_explicit_runtime_states_are_used(phone, runtime, enabled):
    row = entry()
    row[STATIC]["enabledByDefault"] = [False]
    row[STATIC]["schemaVersion"] = [True]
    row[RUNTIME][RUNTIME]["enabled"] = [runtime]
    del row[STATIC]["parameters"]
    phone.answers[FILTERED] = json.dumps({PKG: [row]})
    function = run("functions")[1]["functions"][0]
    assert function["enabled"] is enabled and function["enabled_by_default"] is False
    assert function["schema_version"] is None and function["parameters"] is None


def test_api_36_filters_packages_locally(phone):
    phone.answers[SDK] = "36"
    phone.answers[LIST] = json.dumps({"com.example.other": [{}], PKG: [entry()]})
    assert run("functions")[1]["status"] == "listed"
    assert phone.reads == [SDK, CURRENT_USER, LIST]
    phone.answers[LIST] = json.dumps({"com.example.other": [{}]})
    assert run("functions")[1]["status"] == "none"


def test_absent_service_and_old_android(phone):
    phone.answers[SDK] = "34"
    assert run("functions")[1]["status"] == "not_available"
    assert phone.reads == [SDK]
    phone.answers[SDK] = "37"
    phone.answers[FILTERED] = "cmd: Can't find service: app_function"
    assert run("functions")[1]["status"] == "not_available"
    phone.answers[FILTERED] = {"status": "failed", "text": None}
    phone.answers["cmd -l"] = "Currently running services:\n  activity\n  package"
    assert run("functions")[1]["status"] == "not_available"
    phone.answers["cmd -l"] += "\n  app_function"
    assert run("functions")[1]["status"] == "unknown"


@pytest.mark.parametrize("text", ["", "[]", '{"error":"bad"}', '{"com.example.app":[{}]}', '{"com.example.app":null}'])
def test_unexpected_listing_is_unknown(phone, text):
    phone.answers[FILTERED] = text
    code, report = run("functions")
    assert code == 2 and report["status"] == "unknown" and report["functions"] == []


def test_empty_listing_and_report_cap(phone):
    phone.answers[FILTERED] = "{}"
    assert run("functions")[1]["status"] == "none"
    rows = [entry(f"function{i}") for i in range(200)] + [entry()]
    phone.answers[FILTERED] = json.dumps({PKG: rows})
    code, report = run("functions")
    assert code == 0 and report["truncated"] is True and len(report["functions"]) == 200
    assert run("function-run", "--function", FUNCTION, "--yes")[1]["status"] == "returned"


def test_preview_shows_the_function_and_parameters_without_opening_a_session(phone, tmp_path):
    path = tmp_path / "parameters.json"
    path.write_text('{"title":"Example note"}', encoding="utf-8")
    result = invoke("function-run", "--function", FUNCTION, "--parameters-file", str(path))
    assert result.exit_code == 0 and FUNCTION in result.stdout and '{"title":"Example note"}' in result.stdout
    assert app_functions._RUN_NOTE in result.stdout
    code, report = run("function-run", "--function", FUNCTION)
    assert code == 0 and report["parameters"] == {} and report["mutations"] == []
    assert phone.sessions == phone.reads == phone.executions == []


@pytest.mark.parametrize("options", [
    ("--function", "bad;name"), ("--parameters", "[]"), ("--parameters", ""), ("--parameters", '{"x":NaN}'),
    ("--parameters", '{"x":1e999}'), ("--parameters", json.dumps({"title": " " * 8192})),
    ("--parameters", json.dumps({"title": "é" * 1400}, ensure_ascii=False)),
    ("--parameters-file", "absent.json"), ("--parameters-file", "absent.json", "--parameters", "{}"),
    ("--timeout", "0"), ("--timeout", "121"),
])
def test_invalid_run_inputs_are_refused_before_phone_access(phone, options):
    function = ("--function", FUNCTION) if options[0] != "--function" else ()
    code, report = run("function-run", *function, *options, "--yes")
    assert code == 2 and report["status"] == "refused" and report["mutations"] == []
    assert phone.sessions == phone.reads == phone.executions == []


@pytest.mark.parametrize(("key", "answer"), [
    (INSTALL, ""), (FILTERED, "{}"), (FILTERED, "unrecognizable"), (CURRENT_USER, "invalid"),
])
def test_missing_app_or_unconfirmed_function_is_refused(phone, key, answer):
    phone.answers[key] = answer
    code, report = run("function-run", "--function", FUNCTION, "--yes")
    assert code == 2 and report["status"] == "refused" and report["mutations"] == []
    assert phone.executions == []


def test_confirmed_run_quotes_phone_arguments_and_executes_once(phone):
    parameters = {"title": "a ' \" $ ` \\ ; value with spaces", "body": "é"}
    code, report = run("function-run", "--function", FUNCTION, "--parameters", json.dumps(parameters),
                       "--timeout", "120", "--yes")
    assert code == 0 and report["status"] == "returned" and report["result"] == {"saved": True}
    assert report["text"] == '{"saved":true}' and report["mutations"] == [f"Ran {FUNCTION} in {PKG}"]
    compact = json.dumps(parameters, ensure_ascii=True, separators=(",", ":"))
    assert phone.executions == [(["cmd", "app_function", "execute-app-function", "--package", PKG, "--function", FUNCTION,
                                  "--parameters", compact, "--user", "12", "--timeout-duration", "120"], 125)]
    assert phone.reads == [SDK, CURRENT_USER, INSTALL, FILTERED]


def test_large_quoted_argument_uses_stdin_within_windows_command_limit(phone, monkeypatch):
    monkeypatch.setattr(app_functions, "os", SimpleNamespace(name="nt"))
    parameters = json.dumps({"title": "'" * 8000}, separators=(",", ":"))
    code, report = run("function-run", "--function", FUNCTION, "--parameters", parameters, "--yes")
    assert code == 0 and report["status"] == "returned" and len(phone.executions) == 1
    assert phone.executions[0][0][7:9] == ["--parameters", parameters]


@pytest.mark.parametrize("host_timeout", [True, False])
def test_timeout_reports_possible_execution_without_retry(phone, host_timeout):
    phone.timed_out = host_timeout
    if not host_timeout:
        phone.stdout = b"Timed out\n"
        phone.returncode = 255
    code, report = run("function-run", "--function", FUNCTION, "--yes")
    assert code == 2 and report["status"] == "no_answer" and "may still have run" in report["summary"]
    assert len(phone.executions) == 1 and report["mutations"] == [f"Ran {FUNCTION} in {PKG}"]


@pytest.mark.parametrize("supports_option", [True, False])
def test_api_36_checks_timeout_support_before_executing(phone, supports_option):
    phone.answers[SDK] = "36"
    help_command = "cmd app_function help"
    phone.answers[help_command] = "Options:\n  --timeout-duration <SECONDS>" if supports_option else "Options:\n  --user USER"
    assert run("function-run", "--function", FUNCTION, "--timeout", "50", "--yes")[1]["status"] == "returned"
    assert phone.reads == [SDK, CURRENT_USER, INSTALL, LIST, help_command]
    [(command, timeout)] = phone.executions
    assert ("--timeout-duration" in command) is supports_option
    assert timeout == (55 if supports_option else 50)


def test_phone_error_is_cleaned_bounded_and_never_retried(phone):
    phone.stdout = b"Error executing app function: \x1b[31m" + b"e" * 750 + b"\x1b[0m"
    code, report = run("function-run", "--function", FUNCTION, "--yes")
    assert code == 1 and report["status"] == "failed" and len(phone.executions) == 1
    assert len(report["error"]) == 500 and "\x1b" not in report["error"]


@pytest.mark.parametrize("data", [b"plain result", ("é" * 40000).encode()])
def test_non_json_result_text_is_clean_and_bounded(phone, data):
    phone.stdout = data
    code, report = run("function-run", "--function", FUNCTION, "--yes")
    assert code == 0 and report["status"] == "returned" and report["result"] is None
    assert len(report["text"].encode("utf-8")) <= 64 * 1024
    assert report["truncated"] == (len(data) > 64 * 1024)
