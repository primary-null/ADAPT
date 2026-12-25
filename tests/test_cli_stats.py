"""`adapt stats` (`adapt_adb.cli_stats.stats_app`) on a temporary state folder. Offline."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from adapt_adb import cli_stats, metrics

runner = CliRunner()
DAY = 86400


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv(metrics.ENV_STATE_DIR, str(tmp_path / "state"))
    monkeypatch.delenv(metrics.ENV_OPT_OUT, raising=False)
    path = tmp_path / "state" / "metrics"
    path.mkdir(parents=True)
    return path


def _ts(age_s: float) -> str:
    return datetime.fromtimestamp(time.time() - age_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rec(tool: str, ms: int, *, age_s: float = 60, error: str | None = None, fid: str | None = None,
         session: str = "s1", model: str | None = None, sdk: int | None = None) -> dict:
    return {"ts": _ts(age_s), "tool": tool, "ok": error is None, "error": error, "failure_id": fid,
            "duration_ms": ms, "api_version": "1.0", "session": session, "device_model": model,
            "android_sdk": sdk, "adapt_version": "0.1.1"}


def _write(folder, records, name=metrics.CALLS_FILE, extra: bytes = b""):
    data = "".join(json.dumps(r) + "\n" for r in records).encode() + extra
    (folder / name).write_bytes(data)


def _json(*args: str) -> dict:
    result = runner.invoke(cli_stats.stats_app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_percentile_is_nearest_rank():
    assert cli_stats.percentile([], 50) is None
    assert cli_stats.percentile([7], 95) == 7
    assert cli_stats.percentile([4, 1, 3, 2], 50) == 2
    values = list(range(1, 101))
    assert cli_stats.percentile(values, 50) == 50
    assert cli_stats.percentile(values, 95) == 95
    assert cli_stats.percentile(values, 100) == 100


def test_summary_per_tool_failures_and_sessions(folder):
    records = [_rec("ui_summary", ms, session="a", model="Pixel 8 Pro", sdk=35) for ms in range(100, 1100, 100)]
    records += [
        _rec("tap", 20, error="need_device", fid="device.explicit_required", session="b"),
        _rec("tap", 30, error="need_device", fid="device.explicit_required", session="b"),
        _rec("tap", 40, session="b"),
        _rec("ui_tap_text", 50, error="adb_timeout", fid="adb.timeout", session="c"),
        _rec("tap", 60, error="adb_timeout", fid="adb.timeout", session="c"),
        _rec("doctor", 70, error="no_adb", session="c"),
    ]
    # Older half in the rotated file.
    _write(folder, records[:5], name=metrics.ROTATED_FILE)
    _write(folder, records[5:])
    out = _json()
    assert out["schema"] == cli_stats.STATS_SCHEMA
    assert out["total_calls"] == 16 and out["failed_calls"] == 5
    assert out["failure_rate"] == round(5 / 16, 4)
    assert out["sessions"] == 3 and out["skipped_lines"] == 0
    tools = {t["tool"]: t for t in out["tools"]}
    assert [t["tool"] for t in out["tools"]][:2] == ["ui_summary", "tap"]
    assert tools["ui_summary"] == {"tool": "ui_summary", "calls": 10, "failures": 0, "failure_rate": 0.0,
                                   "p50_ms": 500, "p95_ms": 1000}
    assert tools["tap"]["calls"] == 4 and tools["tap"]["failures"] == 3 and tools["tap"]["failure_rate"] == 0.75
    top = out["top_failures"]
    assert [t["failure_id"] for t in top] == ["adb.timeout", "device.explicit_required", None]
    by_id = {(t["failure_id"], t["error"]): t for t in top}
    assert by_id[("adb.timeout", "adb_timeout")]["count"] == 2
    assert by_id[("adb.timeout", "adb_timeout")]["tools"] == [{"tool": "tap", "count": 1}, {"tool": "ui_tap_text", "count": 1}]
    assert by_id[("device.explicit_required", "need_device")]["tools"] == [{"tool": "tap", "count": 2}]
    assert by_id[(None, "no_adb")]["count"] == 1
    phones = {(p["device_model"], p["android_sdk"]): p for p in out["phones"]}
    assert phones[("Pixel 8 Pro", 35)] == {"device_model": "Pixel 8 Pro", "android_sdk": 35, "calls": 10, "failures": 0}


def test_top_failures_are_capped_at_ten(folder):
    _write(folder, [_rec("tap", 1, error="adb_timeout", fid=f"x.{i}") for i in range(15)])
    assert len(_json()["top_failures"]) == 10


def test_wrong_arguments_are_counted_per_tool(folder):
    bad = [{**_rec("tap", 1, error="invalid_params"), "invalid_args": args} for args in (["x"], ["x", "y"], None, "x")]
    _write(folder, [*bad, {**_rec("swipe", 1, error="invalid_params"), "invalid_args": ["unknown"]}, _rec("tap", 1)])
    assert _json()["invalid_arguments"] == [
        {"tool": "tap", "argument": "x", "count": 2}, {"tool": "swipe", "argument": "unknown", "count": 1},
        {"tool": "tap", "argument": "y", "count": 1}]
    text = runner.invoke(cli_stats.stats_app, []).output
    assert "WRONG ARGUMENT" in text and max(map(len, text.splitlines()[5:])) <= 100
    _write(folder, [_rec("tap", 1)])
    assert _json()["invalid_arguments"] == [] and "WRONG ARGUMENT" not in runner.invoke(cli_stats.stats_app, []).output


def test_days_window_and_all(folder):
    _write(folder, [_rec("tap", 1, age_s=60), _rec("tap", 1, age_s=3 * DAY), _rec("tap", 1, age_s=30 * DAY)])
    assert _json()["total_calls"] == 2
    assert _json("--days", "1")["total_calls"] == 1
    assert _json("--days", "0")["total_calls"] == 3
    assert runner.invoke(cli_stats.stats_app, ["--days", "-1"]).exit_code != 0


def test_tool_filter(folder):
    _write(folder, [_rec("tap", 1), _rec("tap", 2, error="adb_timeout"), _rec("swipe", 3)])
    out = _json("--tool", "tap")
    assert out["tool_filter"] == "tap" and out["total_calls"] == 2
    assert [t["tool"] for t in out["tools"]] == ["tap"]


def test_corrupt_and_partial_lines_are_skipped_and_counted(folder):
    _write(folder, [_rec("tap", 5)], extra=b'{"ts": "2026-\n\x00\x01garbage\n{"tool":"tap"}\n')
    out = _json()
    assert out["total_calls"] == 1 and out["skipped_lines"] == 3
    text = runner.invoke(cli_stats.stats_app, []).output
    assert "skipped lines: 3" in text


def test_text_output_fits_100_columns(folder):
    long_tool = "t" * 60
    _write(folder, [_rec(long_tool, 123456789, error="adb_timeout", fid="adb.timeout"),
                    *[_rec(f"tool_{i}", 10, error="internal_error", fid=f"some.very.long.failure.id.number.{i}" * 2)
                      for i in range(12)]])
    result = runner.invoke(cli_stats.stats_app, [])
    assert result.exit_code == 0
    lines = [line for line in result.output.splitlines() if not line.startswith("Log: ")]
    assert max(len(line) for line in lines) <= 100
    assert "TOOL" in result.output and "TOP FAILURES" in result.output and "P95 MS" in result.output


def test_empty_log_says_so(folder):
    result = runner.invoke(cli_stats.stats_app, [])
    assert result.exit_code == 0
    assert "No tool calls recorded" in result.output
    out = _json()
    assert out["total_calls"] == 0 and out["tools"] == [] and out["first_call"] is None


def test_records_written_by_metrics_are_summarised(folder):
    metrics.record_tool_call("device_info", {"device": "SERIAL", "model": "SM-F926B", "sdk": 33}, 0.25)
    metrics.record_tool_call("tap", {"error": "adb_timeout", "failure": {"id": "adb.timeout"}}, 0.5, device="SERIAL")
    out = _json()
    assert out["total_calls"] == 2 and out["failed_calls"] == 1
    assert out["top_failures"][0]["failure_id"] == "adb.timeout"
    assert out["phones"] == [{"device_model": "SM-F926B", "android_sdk": 33, "calls": 2, "failures": 1}]


def test_opt_out_is_reported_in_text(folder, monkeypatch):
    monkeypatch.setenv(metrics.ENV_OPT_OUT, "0")
    assert "Recording is off" in runner.invoke(cli_stats.stats_app, []).output
    assert _json()["recording"] is False


def test_clear_asks_and_keeps_files_when_declined(folder):
    _write(folder, [_rec("tap", 1)])
    result = runner.invoke(cli_stats.stats_app, ["--clear"], input="n\n")
    assert result.exit_code == 1
    assert (folder / metrics.CALLS_FILE).exists()


def test_clear_confirmed_deletes_only_metrics_files(folder):
    _write(folder, [_rec("tap", 1)])
    _write(folder, [_rec("tap", 1)], name=metrics.ROTATED_FILE)
    other = folder / "notes.txt"
    other.write_text("keep")
    result = runner.invoke(cli_stats.stats_app, ["--clear"], input="y\n")
    assert result.exit_code == 0 and "Deleted 2" in result.output
    assert not (folder / metrics.CALLS_FILE).exists() and not (folder / metrics.ROTATED_FILE).exists()
    assert other.exists()


def test_clear_with_yes_does_not_ask(folder):
    _write(folder, [_rec("tap", 1)])
    result = runner.invoke(cli_stats.stats_app, ["--clear", "--yes", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.output) == {"schema": cli_stats.STATS_SCHEMA, "cleared": 1}
    again = runner.invoke(cli_stats.stats_app, ["--clear", "--yes"])
    assert again.exit_code == 0 and "No metrics files" in again.output


def test_stats_is_an_adapt_command(folder):
    from adapt_adb.cli import app

    result = CliRunner().invoke(app, ["--no-banner", "--no-tips", "stats", "--json"])
    assert result.exit_code == 0 and json.loads(result.stdout)["total_calls"] == 0
