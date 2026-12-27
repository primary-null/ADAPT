"""`adapt app network-trial`, offline: a slow result counts only when the phone really was slow."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import dev_options, network_trial, rapid, safety
from adapt_adb import development as dev_app
from adapt_adb.network_trial import MeasureError, Speed, Target, measure, parse_url
from tests.fake_device import PKG, FakeDevice

SERIAL = "SERIAL1"
URL = "http://files.example.com:8080/big.bin"
LIMIT = ("global", None, "ingress_rate_limit_bytes_per_second")
NORMAL, SLOW = Speed(1_200_000, 0.3, 4_000_000.0), Speed(250_000, 12.0, 15_500.0)


# -- the address ------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://example.com/f", "ftp://example.com/f", "example.com/f", "http://", "http:///f", "http://user:pw@example.com/f",
    "http://example.com:0/f", "http://example.com:99999/f", "http://-example.com/f", "http://exa mple.com/f",
    "http://example.com;id/f", "http://$(id)/f", "http://[::1]/f", "http://example.com/a\r\nX: y", "http://example.com/" + "a" * 2048,
])
def test_unusable_addresses_are_refused(url):
    with pytest.raises(ValueError):
        parse_url(url)


def test_only_host_and_port_reach_the_phone():
    assert parse_url("http://example.com/a;b?c=$(d)#e") == Target("example.com", 80, "/a;b?c=$(d)")
    assert parse_url(URL) == Target("files.example.com", 8080, "/big.bin")
    shape = ["shell", "-T", "nc", "-w", "10"]
    assert safety.match_agent_shell_shape([*shape, "files.example.com", "8080"]) == "network_open"
    for bad in (["a;id", "80"], ["-l", "80"], ["a.com", "80;id"], ["a.com", "0"], ["a.com", "80", "sh"]):
        assert safety.match_agent_shell_shape([*shape, *bad]) != "network_open"


# -- the measurement --------------------------------------------------------


HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n"


@pytest.fixture
def stream(monkeypatch):
    """Feed `measure` timed chunks; the clock stands at 100 when it starts."""
    def use(*chunks, added_cr=False):
        monkeypatch.setattr(network_trial, "ADDED_CR", added_cr)
        monkeypatch.setattr(network_trial.time, "monotonic", lambda: 100.0)
        monkeypatch.setattr(network_trial, "_chunks", lambda *a: ((100.0 + at, data) for at, data in chunks))
    return use


def test_normal_speed_includes_connecting(stream):
    stream((1.0, HEAD + b"x" * (1_000_000 - len(HEAD))), (2.0, b"x" * 500_000))
    speed = measure(Path("adb"), SERIAL, parse_url(URL), limited=False)
    assert speed == Speed(1_500_000, 2.0, 750_000.0)


def test_limited_speed_leaves_out_the_first_burst_and_stops_after_the_window(stream):
    stream((1.0, HEAD + b"x" * 140_000), *((1.0 + second, b"x" * 16_000) for second in range(1, 60)))
    speed = measure(Path("adb"), SERIAL, parse_url(URL), limited=True)
    assert speed.rate == pytest.approx(16_000) and speed.seconds == pytest.approx(13.0)


def test_a_limited_download_that_ends_early_keeps_its_burst(stream):
    stream((0.1, HEAD + b"x" * 900_000), (0.5, b"x" * 900_000))
    assert measure(Path("adb"), SERIAL, parse_url(URL), limited=True).rate > network_trial.HELD


def test_a_large_file_is_cut_off(stream):
    stream((0.1, HEAD), *((0.1 + part / 100, b"x" * 100_000) for part in range(1, 1000)))
    assert measure(Path("adb"), SERIAL, parse_url(URL), limited=False).received < network_trial.MAX_BYTES + 100_001


def test_line_feeds_that_adb_wrote_as_two_bytes_count_once(stream):
    sent = HEAD + b"a\nb\r\n" * 100
    stream((1.0, sent.replace(b"\n", b"\r\n")), added_cr=True)
    assert measure(Path("adb"), SERIAL, parse_url(URL), limited=False).received == len(sent)


@pytest.mark.parametrize("chunks, message", [
    ([], "No file arrived"),
    ([(1.0, b"HTTP/1.1 2")], "No file arrived"),
    ([(1.0, b"HTTP/1.1 302 Found\r\n")], "302"),
    ([(1.0, b"HTTP/1.1 404 Not Found\r\r\n")], "404"),
    ([(1.0, b"SSH-2.0-server\r\n")], "like a web server"),
])
def test_anything_but_a_file_is_not_a_measurement(stream, chunks, message):
    stream(*chunks)
    with pytest.raises(MeasureError, match=message):
        measure(Path("adb"), SERIAL, parse_url(URL), limited=False)


def test_the_phone_command_is_always_stopped(monkeypatch):
    events = []

    class Process:
        def __init__(self, args, **_):
            assert args[1:] == ["-s", SERIAL, "shell", "-T", "nc", "-w", "10", "files.example.com", "8080"]
            self.stdin, self.stdout = io.BytesIO(), io.BytesIO(HEAD.replace(b"200", b"500"))

        def kill(self):
            events.append("kill")

        def wait(self):
            events.append("wait")

    monkeypatch.setattr(network_trial.subprocess, "Popen", Process)
    with pytest.raises(MeasureError, match="500"):
        measure(Path("adb"), SERIAL, parse_url(URL), limited=False)
    assert events == ["kill", "wait"]


# -- the command ------------------------------------------------------------


@pytest.fixture
def phone(monkeypatch, tmp_path):
    class State:
        def __init__(self):
            self.device = FakeDevice()
            self.speeds, self.seen, self.fail_slow = [NORMAL, SLOW, NORMAL], [], False
            self.flow, self.snapshot = tmp_path / "load.flow.json", tmp_path / "net.json"
            self.flow.write_text(json.dumps({"schema": "adapt.flow/1", "name": "Load", "package": PKG,
                                             "steps": [{"tool": "app_launch", "args": {"package": PKG}}]}), encoding="utf-8")

        def measure(self, _adb, _serial, _target, *, limited):
            self.seen.append((limited, self.device.settings.get(LIMIT)))
            speed = self.speeds[len(self.seen) - 1]
            if isinstance(speed, BaseException):
                raise speed
            return speed

        def step(self, tool, _args):
            if tool == "log_mark":
                return {"mark": "01-02 03:04:05.678"}
            if self.fail_slow and self.device.settings.get(LIMIT) == "16000":
                return {"error": "ui_no_match", "message": "No element matches.", "devices": []}
            return {"ok": True}

        def invoke(self, *extra, serial=SERIAL, url=URL):
            args = ["network-trial", "-s", serial, "--package", PKG, "--flow", str(self.flow), "--measure-url", url,
                    "--snapshot", str(self.snapshot), *extra]
            return CliRunner().invoke(dev_app.app_app, args)

        def report(self, exit_code):
            result = self.invoke("--yes", "--json")
            assert result.exit_code == exit_code, result.output
            return json.loads(result.stdout)

    state = State()
    for name in ("LOCALAPPDATA", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "state"))
    monkeypatch.delenv("ADAPT_DEVICE_LEASES", raising=False)
    monkeypatch.setattr(dev_options, "preflight_adb_server", lambda *a, **k: None)
    monkeypatch.setattr(dev_options, "_LOCK_ROOT", tmp_path / "locks")
    monkeypatch.setattr(dev_options, "resolve_adb", lambda: Path("adb"))
    monkeypatch.setattr(dev_options, "_run_process", state.device)
    monkeypatch.setattr(network_trial, "measure", state.measure)
    monkeypatch.setattr(network_trial, "SETTLE_S", 0)
    monkeypatch.setattr(rapid, "call_step_tool", state.step)
    monkeypatch.setattr(rapid, "crash_report", lambda *a, since: {"kind": "none_found", "time": None, "exception_class": None})
    monkeypatch.setattr(rapid.dev, "validate_app", lambda *a: {
        "status": "passed", "package_uid": 10123, "android_user": 10, "metadata": {"version_code": 42}})
    monkeypatch.setattr(rapid, "_guard_and_run", lambda *a, **k: {"status": "observed", "stdout": "7"})
    return state


def test_a_measured_slow_run_passes_and_the_limit_is_removed(phone):
    report = phone.report(0)
    assert report["status"] == "passed" and report["limit_proven"] and "measurably slow" in report["reason"]
    assert phone.seen == [(False, None), (True, "16000"), (False, None)] and LIMIT not in phone.device.settings
    assert [item["bytes_per_second"] for item in report["measurements"].values()] == [4_000_000, 15_500, 4_000_000]


def test_text_report_shows_the_three_speeds(phone):
    text = phone.invoke("--yes").output
    assert "Measured download: before 4,000 kB/s, limited 15.5 kB/s, after 4,000 kB/s" in text


@pytest.mark.parametrize("limited, gap", [
    (NORMAL, "did not enforce"), (Speed(0, 1.0, 0.0), "did not enforce"), (MeasureError("No file arrived."), "could not be measured"),
])
def test_an_unproven_limit_never_passes(phone, limited, gap):
    phone.speeds[1] = limited
    report = phone.report(2)
    assert report["status"] == "inconclusive" and not report["limit_proven"] and gap in report["gaps"][0]
    assert LIMIT not in phone.device.settings


@pytest.mark.parametrize("after", [SLOW, MeasureError("No file arrived.")])
def test_a_connection_that_stays_slow_is_a_gap(phone, after):
    phone.speeds[2] = after
    report = phone.report(2)
    assert report["status"] == "inconclusive" and report["restore"]["status"] == "restored" and len(report["gaps"]) == 1


@pytest.mark.parametrize("before, reason", [
    (Speed(200_000, 5.0, 40_000.0), "already slow"), (Speed(50_000, 0.1, 500_000.0), "too small"), (MeasureError("answered 404"), "404"),
])
def test_an_unusable_first_measurement_changes_nothing(phone, before, reason):
    phone.speeds[0] = before
    report = phone.report(1)
    assert report["status"] == "blocked" and reason in report["baseline"]["reason"]
    assert phone.device.writes() == [] and not phone.snapshot.exists() and len(phone.seen) == 1


def test_a_flow_that_fails_only_when_slow(phone):
    phone.fail_slow = True
    report = phone.report(1)
    assert report["status"] == "failed" and "slow connection" in report["reason"] and LIMIT not in phone.device.settings


def test_ctrl_c_during_the_slow_measurement_restores(phone):
    phone.speeds[1] = KeyboardInterrupt()
    report = phone.report(130)
    assert report["status"] == "cancelled" and report["restore"]["status"] == "restored"
    assert LIMIT not in phone.device.settings and len(phone.seen) == 2 and report["gaps"] == []


def test_an_existing_limit_comes_back_exactly(phone):
    phone.device.settings[LIMIT] = "625000"
    assert phone.report(0)["settings"][0]["original"] == "625000"
    assert phone.device.settings[LIMIT] == "625000"


def test_preview_contacts_nothing(phone, monkeypatch):
    monkeypatch.setattr(dev_options, "resolve_adb", lambda: pytest.fail("the phone was contacted"))
    result = phone.invoke()
    assert result.exit_code == 0 and "files.example.com" in result.output and phone.seen == []


@pytest.mark.parametrize("options", [{"serial": "192.0.2.5:5555"}, {"url": "https://example.com/f"}])
def test_wireless_phones_and_other_addresses_are_refused_first(phone, options):
    result = phone.invoke("--yes", "--json", **options)
    assert result.exit_code == 2 and json.loads(result.stdout)["status"] == "refused"
    assert phone.device.writes() == [] and phone.seen == []


def test_an_updated_preinstalled_app_has_one_version():
    block = "  Package [{0}] (1a2b):\n    versionCode={1} minSdk=30 targetSdk=36\n    versionName=v{1}\n    flags=[ HAS_CODE ]\n"
    dump = "Packages:\n" + block.format(PKG, 20) + "\nHidden system packages:\n" + block.format(PKG, 10)
    assert dev_app.parse_package_dump(dump, PKG)["version_code"] == 20
    assert dev_app.parse_package_dump(dump.replace("\n", "\r\n"), PKG)["version_code"] is not None
