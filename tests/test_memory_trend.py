from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import development, safety
from adapt_adb import memory_trend as mt


def row(value, pid=10, start=123):
    return {"pid": pid, "start_ticks": start, "total_pss_kb": value * 1024,
            "private_dirty_kb": 2, "java_heap_kb": 3, "native_heap_kb": 4}


def test_verdicts():
    assert mt.judge([row(x) for x in (10, 20, 21, 22, 22)])[0] == "steady"
    assert mt.judge([row(x) for x in (10, 20, 26, 32, 38)])[0] == "growing"
    assert mt.judge([row(10), row(20), row(30, 11), row(40)])[0] == "unclear"
    missing = [row(x) for x in (10, 20, 30, 40)]
    missing[2]["native_heap_kb"] = None
    assert mt.judge(missing)[0] == "unclear"


def dump(value=10000, pid=10):
    return f"""** MEMINFO in pid {pid} [com.example.app] **
                   Pss  Private  Private  SwapPss
                 Total    Dirty    Clean    Dirty
        TOTAL    {value} 2000 3000 0
 App Summary
           Java Heap: 1000
         Native Heap: 2000
            Graphics: 3000
           TOTAL PSS: {value}
"""


def setup(monkeypatch, values=None):
    monkeypatch.setattr(mt, "resolve_adb", lambda: Path("adb"))
    monkeypatch.setattr(mt.time, "sleep", lambda _: None)
    calls = []
    def guard(_adb, _serial, args, **_kwargs):
        calls.append(args)
        if args[1] == "cat":
            output = "10 (app) S " + " ".join(["0"] * 18 + ["123", "0"])
        elif args[2] == "meminfo":
            output = dump() if values is None else values
        else:
            output = "ACTIVITY MANAGER SERVICES (dumpsys activity services)\n  (nothing)"
        return {"status": "observed", "stdout": output}
    monkeypatch.setattr(mt, "_guard_and_run", guard)
    return calls


def test_watch_only_reads(monkeypatch):
    calls = setup(monkeypatch)
    report = mt.memory_trend("SERIAL", "com.example.app", cycles=4)
    assert len(report["samples"]) == 4
    assert report["samples"][0]["start_ticks"] == 123
    assert report["samples"][0]["running_services"] == 0
    assert report["verdict"] == "steady"
    assert all(c[:2] in (["shell", "cat"], ["shell", "dumpsys"]) for c in calls)
    assert "com.other.app" not in str(report)


def test_no_process_refuses(monkeypatch):
    setup(monkeypatch, "No process found for: com.example.app")
    with pytest.raises(ValueError) as exc:
        mt.memory_trend("SERIAL", "com.example.app")
    assert exc.value.failure_id == "app.memory_not_running"


def test_malformed(monkeypatch):
    setup(monkeypatch, "not memory data")
    assert mt.memory_trend("SERIAL", "com.example.app", cycles=4)["verdict"] == "unclear"


@pytest.mark.parametrize("cycles,interval", [(3, 1), (21, 1), (4, 0), (4, 61)])
def test_bounds(cycles, interval):
    with pytest.raises(ValueError):
        mt.memory_trend("SERIAL", "com.example.app", cycles=cycles, interval=interval)


def test_failed_flow(monkeypatch):
    setup(monkeypatch)
    calls = []
    def flow(_path, **kwargs):
        if not kwargs["yes"]:
            return {"package": "com.example.app"}
        calls.append(1)
        return {"ok": len(calls) < 3}
    monkeypatch.setattr(mt, "execute_flow", flow)
    report = mt.memory_trend("SERIAL", "com.example.app", flow=Path("flow.json"), yes=True)
    assert report["status"] == "flow_failed" and len(report["samples"]) == 2


def test_cancel(monkeypatch):
    setup(monkeypatch)
    monkeypatch.setattr(mt.time, "sleep", lambda _: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        mt.memory_trend("SERIAL", "com.example.app", cycles=4)


def test_shapes():
    assert safety.match_agent_shell_shape(["-s", "SERIAL", "shell", "cat", "/proc/10/stat"]) == "memory_process_stat"
    assert safety.match_agent_shell_shape(["-s", "SERIAL", "shell", "cat", "/proc/10/status"]) is None
    assert safety.match_agent_shell_shape(["-s", "SERIAL", "shell", "dumpsys", "activity", "services", "com.example.app", "extra"]) is None


def test_cli_json(monkeypatch):
    setup(monkeypatch)
    result = CliRunner().invoke(development.app_app, ["memory-trend", "-s", "SERIAL", "--package", "com.example.app", "--cycles", "4", "--json"])
    assert result.exit_code == 0
    assert '"schema_version": 1' in result.stdout


def test_flow_requires_approval(monkeypatch):
    monkeypatch.setattr(mt, "execute_flow", lambda *_args, **_kwargs: {"package": "com.example.app"})
    with pytest.raises(ValueError, match="--yes"):
        mt.memory_trend("SERIAL", "com.example.app", flow=Path("flow.json"))


def test_restart_is_reported_even_when_run_is_short():
    verdict, detail = mt.judge([row(10), row(11, 11)], interrupted=True)
    assert verdict == "unclear" and "restarted" in detail
