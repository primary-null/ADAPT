"""Offline tests for burst screenshots (`capture_burst`) and per-step screenshots in flows and `run_steps`."""

from __future__ import annotations

import base64
import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from adapt_adb import flow
from adapt_adb.mcp import agent_tools
from adapt_adb.mcp import steps as mcp_steps
from adapt_adb.mcp import tools as mcp_tools
from adapt_adb.render import screenshot as ss


class FakeClock:
    """Monotonic clock whose time advances only when tests or `wait` move it."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _decode_rgb(b64_jpeg: str) -> tuple[tuple[int, int], tuple[int, int, int]]:
    with Image.open(io.BytesIO(base64.b64decode(b64_jpeg))) as img:
        rgb = img.convert("RGB")
        return rgb.size, rgb.getpixel((rgb.width // 2, rgb.height // 2))


def _ok_proc(data: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(["adb"], 0, stdout=data, stderr=b"")


def _fail_proc(stderr: bytes = b"screencap failed") -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(["adb"], 1, stdout=b"", stderr=stderr)


# ---------------------------------------------------------------------------
# Burst screenshots (`render/screenshot.py`)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_count", [0, 1, 9, -2, True, False, 2.0, "3", None])
def test_burst_rejects_invalid_count(bad_count: Any) -> None:
    called: list[Any] = []
    with pytest.raises(ss.BurstError) as exc_info:
        ss.capture_burst(Path("adb"), "SER001", bad_count, runner=lambda *a, **k: called.append(a))
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.failure_id == "mcp.invalid_params"
    assert called == []


@pytest.mark.parametrize("bad_interval", [-1, 2001, True, False, 100.0, "100", None])
def test_burst_rejects_invalid_interval(bad_interval: Any) -> None:
    called: list[Any] = []
    with pytest.raises(ss.BurstError) as exc_info:
        ss.capture_burst(
            Path("adb"), "SER001", 2, interval_ms=bad_interval, runner=lambda *a, **k: called.append(a)
        )
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.failure_id == "mcp.invalid_params"
    assert called == []


def test_burst_limits_accept_edges() -> None:
    png = _make_png((20, 180, 40))
    clock = FakeClock()

    def runner(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[bytes]:
        clock.advance(0.05)
        return _ok_proc(png)

    images, meta = ss.capture_burst(
        Path("adb"), "SER001", ss.MAX_BURST, interval_ms=ss.MAX_BURST_INTERVAL_MS,
        runner=runner, clock=clock, wait=clock.sleep,
    )
    assert len(images) == ss.MAX_BURST
    assert meta["count"] == ss.MAX_BURST
    assert meta["requested_interval_ms"] == ss.MAX_BURST_INTERVAL_MS
    assert "stopped" not in meta
    assert [s["at_ms"] for s in meta["shots"]] == [i * ss.MAX_BURST_INTERVAL_MS for i in range(ss.MAX_BURST)]


def test_burst_ordering_timing_and_deferred_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    colors = [(220, 30, 30), (30, 220, 30), (30, 30, 220)]
    pngs = [_make_png(c) for c in colors]
    clock = FakeClock(start=50.0)
    events: list[str] = []
    durations = [0.06, 0.12, 0.04]
    idx = 0

    def runner(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal idx
        events.append(f"capture:{idx}")
        clock.advance(durations[idx])
        data = pngs[idx]
        idx += 1
        return _ok_proc(data)

    real_scale = ss.scale_png_to_jpeg

    def tracked_scale(*args: Any, **kwargs: Any) -> tuple[bytes, int, int, int]:
        events.append("decode")
        clock.advance(5.0)  # slow decoding must not affect burst timing
        return real_scale(*args, **kwargs)

    monkeypatch.setattr(ss, "scale_png_to_jpeg", tracked_scale)

    images, meta = ss.capture_burst(
        Path("adb"), "SER001", 3, interval_ms=250, max_dimension=512,
        runner=runner, clock=clock, wait=clock.sleep,
    )

    # All captures finish before any decode begins.
    assert events == ["capture:0", "capture:1", "capture:2", "decode", "decode", "decode"]
    assert meta["count"] == 3
    assert meta["requested_interval_ms"] == 250
    assert "stopped" not in meta
    assert [(s["at_ms"], s["took_ms"]) for s in meta["shots"]] == [(0, 60), (250, 120), (500, 40)]
    assert all(s["width"] == 64 and s["height"] == 48 and s["max_dimension"] == 512 for s in meta["shots"])
    assert len(clock.waits) == 2
    assert clock.waits[0] == pytest.approx(0.19)
    assert clock.waits[1] == pytest.approx(0.13)

    # Pictures stay in capture order (red, green, blue).
    decoded = [_decode_rgb(b64)[1] for b64 in images]
    assert decoded[0][0] > 180 and decoded[0][1] < 80
    assert decoded[1][1] > 180 and decoded[1][0] < 80
    assert decoded[2][2] > 180 and decoded[2][0] < 80


def test_burst_slow_capture_continues_immediately() -> None:
    png = _make_png((100, 100, 100))
    clock = FakeClock(start=0.0)
    # Shot 0 is slower than interval_ms (350ms > 200ms); shot 1 is fast (50ms < 200ms).
    durations = [0.35, 0.05, 0.08]
    i = 0

    def runner(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal i
        clock.advance(durations[i])
        i += 1
        return _ok_proc(png)

    images, meta = ss.capture_burst(
        Path("adb"), "SER001", 3, interval_ms=200, runner=runner, clock=clock, wait=clock.sleep,
    )
    assert len(images) == 3
    # No wait after shot 0; shot 1 starts immediately at 350ms, then waits 150ms for shot 2 at 550ms.
    assert len(clock.waits) == 1 and clock.waits[0] == pytest.approx(0.15)
    assert [(s["at_ms"], s["took_ms"]) for s in meta["shots"]] == [(0, 350), (350, 50), (550, 80)]


def test_burst_stops_at_raw_png_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    png = _make_png((80, 90, 100))
    # Room for exactly 2 raw PNGs; the 3rd passes the limit and must stop the burst.
    monkeypatch.setattr(ss, "MAX_BURST_BYTES", len(png) * 2 + 10)
    calls = 0

    def runner(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        return _ok_proc(png)

    images, meta = ss.capture_burst(Path("adb"), "SER001", 5, interval_ms=0, runner=runner)
    assert calls == 3  # shot 3 crossed the limit; shots 4 and 5 were not attempted
    assert len(images) == 2
    assert meta["count"] == 2
    assert len(meta["shots"]) == 2
    assert meta["stopped"] == "size_limit"


def test_burst_cancel_before_capture_and_during_wait() -> None:
    png = _make_png((50, 60, 70))

    # Cancelled before first capture: adb is never called.
    called: list[int] = []
    with pytest.raises(ss.BurstCancelled):
        ss.capture_burst(
            Path("adb"), "SER001", 3, interval_ms=100,
            runner=lambda *a, **k: (called.append(1), _ok_proc(png))[1],
            cancelled=lambda: True,
        )
    assert called == []

    # Runner raising CallCancelled after a shot also raises BurstCancelled (never capture_failed).
    shot_n = 0

    def cancel_on_second(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal shot_n
        shot_n += 1
        if shot_n == 2:
            raise mcp_tools.CallCancelled()
        return _ok_proc(png)

    with pytest.raises(ss.BurstCancelled):
        ss.capture_burst(Path("adb"), "SER001", 3, interval_ms=0, runner=cancel_on_second)
    assert shot_n == 2

    # Cancelled part-way through the wait between shot 0 and shot 1.
    clock = FakeClock(start=0.0)
    shot_calls = 0

    def runner(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal shot_calls
        shot_calls += 1
        clock.advance(0.02)
        return _ok_proc(png)

    with pytest.raises(ss.BurstCancelled):
        ss.capture_burst(
            Path("adb"), "SER001", 3, interval_ms=1000,
            runner=runner, clock=clock, wait=clock.sleep,
            cancelled=lambda: clock.now >= 0.15,
        )
    assert shot_calls == 1
    assert clock.now < 0.30  # stopped during wait, well before the full 1000 ms


def test_burst_first_capture_failure_raises_and_later_failure_returns_partial() -> None:
    png = _make_png((40, 120, 200))

    # Empty serial raises ValueError as capture_screenshot_jpeg does.
    with pytest.raises(ValueError, match="serial"):
        ss.capture_burst(Path("adb"), "", 2, runner=lambda *a, **k: _ok_proc(png))

    # First capture failure raises RuntimeError as capture_screenshot_jpeg does.
    with pytest.raises(RuntimeError, match="device offline"):
        ss.capture_burst(Path("adb"), "SER001", 3, runner=lambda *a, **k: _fail_proc(b"device offline"))

    # Failure on shot 3 returns shots 1 and 2 with stopped="capture_failed".
    calls = 0

    def flaky(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal calls
        calls += 1
        if calls == 3:
            return _fail_proc(b"lost connection")
        return _ok_proc(png)

    images, meta = ss.capture_burst(Path("adb"), "SER001", 5, interval_ms=0, runner=flaky)
    assert calls == 3
    assert len(images) == 2
    assert meta["count"] == 2
    assert len(meta["shots"]) == 2
    assert meta["stopped"] == "capture_failed"


def test_burst_region_crops_each_shot_and_rejects_out_of_bounds_region() -> None:
    # Left half red, right half blue on a 100x80 screen.
    img = Image.new("RGB", (100, 80), (220, 20, 20))
    img.paste(Image.new("RGB", (50, 80), (20, 20, 220)), (50, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png = buf.getvalue()

    images, meta = ss.capture_burst(
        Path("adb"), "SER001", 2, region=[50, 10, 90, 50], runner=lambda *a, **k: _ok_proc(png),
    )
    assert len(images) == 2 and meta["count"] == 2
    for shot, b64 in zip(meta["shots"], images):
        assert shot["region"] == [50, 10, 90, 50]
        assert shot["screen"] == [100, 80]
        assert shot["width"] == 40 and shot["height"] == 40 and shot["scale"] == 1.0
        size, pixel = _decode_rgb(b64)
        assert size == (40, 40) and pixel[2] > 180 and pixel[0] < 80

    with pytest.raises(ss.RegionError) as exc_info:
        ss.capture_burst(
            Path("adb"), "SER001", 2, region=[0, 0, 200, 50], runner=lambda *a, **k: _ok_proc(png),
        )
    assert exc_info.value.failure_id == "mcp.invalid_params"


# ---------------------------------------------------------------------------
# Per-step screenshots (`flow.py` and `mcp/steps.py`)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [1, 0, "true", "false", None, [], {}])
def test_step_screenshot_rejects_non_boolean(bad_value: Any) -> None:
    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.validate_steps([{"tool": "key", "args": {"key": "BACK"}, "screenshot": bad_value}])
    assert exc_info.value.code == "invalid_step"
    assert exc_info.value.step_index == 0


def test_step_screenshot_rejected_inside_args() -> None:
    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.validate_steps([{"tool": "key", "args": {"key": "BACK", "screenshot": True}}])
    assert exc_info.value.code == "unknown_key"
    assert "screenshot" in exc_info.value.message


def test_step_screenshot_limit_and_false_counts_as_absent() -> None:
    assert flow.MAX_STEP_SCREENSHOTS == 4
    four_true_plus_false = [
        {"tool": "key", "args": {"key": "BACK"}, "screenshot": True},
        {"tool": "key", "args": {"key": "BACK"}, "screenshot": False},
        {"tool": "key", "args": {"key": "BACK"}, "screenshot": True},
        {"tool": "key", "args": {"key": "BACK"}, "screenshot": True},
        {"tool": "key", "args": {"key": "BACK"}, "screenshot": True},
        {"tool": "key", "args": {"key": "BACK"}, "screenshot": False},
    ]
    normalized = flow.validate_steps(four_true_plus_false)
    assert [s.get("screenshot") for s in normalized] == [True, None, True, True, True, None]
    assert "screenshot" not in normalized[1] and "screenshot" not in normalized[5]

    five_true = [{"tool": "key", "args": {"key": "BACK"}, "screenshot": True} for _ in range(5)]
    with pytest.raises(flow.FlowValidationError) as exc_info:
        flow.validate_steps(five_true)
    assert exc_info.value.code == "invalid_flow"
    assert exc_info.value.step_index == 4


def test_step_screenshot_allowed_for_every_step_tool() -> None:
    sample_args: dict[str, dict[str, Any]] = {
        "tap": {"x": 10, "y": 20},
        "swipe": {"x1": 10, "y1": 20, "x2": 30, "y2": 40},
        "pinch": {"x": 200, "y": 200, "start_distance": 60, "end_distance": 120},
        "pause": {"duration_ms": 100},
        "key": {"key": "BACK"},
        "type": {"text": "hello"},
        "ui_tap_text": {"text": "OK"},
        "ui_wait": {"text": "OK"},
        "app_launch": {"package": "com.example.app"},
        "app_stop": {"package": "com.example.app"},
        "app_open_link": {"uri": "https://example.com"},
        "app_state": {"package": "com.example.app"},
        "log_mark": {},
    }
    assert set(sample_args) == set(flow.ALLOWED_STEP_TOOLS)
    for tool_name, args in sample_args.items():
        validated = flow.validate_steps([{"tool": tool_name, "args": args, "screenshot": True}])
        assert validated[0]["screenshot"] is True


def test_flow_run_steps_picture_taken_failed_and_exception() -> None:
    events: list[str] = []

    def fake_call(tool: str, _args: dict[str, Any]) -> dict[str, Any]:
        events.append(f"call:{tool}")
        return {"met": True} if tool == "ui_wait" else {"ok": True}

    def fake_picture(index: int) -> str | None:
        events.append(f"pic:{index}")
        if index == 0:
            return None
        if index == 1:
            return "capture_error"
        raise RuntimeError("boom")

    steps = [
        {"tool": "key", "args": {"key": "BACK"}, "expect": {"text": "Home"}, "screenshot": True},
        {"tool": "tap", "args": {"x": 10, "y": 20}, "screenshot": True},
        {"tool": "key", "args": {"key": "HOME"}, "screenshot": True},
        {"tool": "log_mark", "args": {}},
    ]
    report = flow.run_steps(steps, fake_call, device="SER001", picture=fake_picture)

    assert report["status"] == "passed"
    assert report["steps_run"] == 4
    # Picture for step 0 runs AFTER its expect (ui_wait) passed.
    assert events == ["call:key", "call:ui_wait", "pic:0", "call:tap", "pic:1", "call:key", "pic:2", "call:log_mark"]
    assert report["steps"][0]["screenshot"] == "taken"
    assert "screenshot_error" not in report["steps"][0]
    assert report["steps"][1]["screenshot"] == "failed"
    assert report["steps"][1]["screenshot_error"] == "capture_error"
    assert report["steps"][2]["screenshot"] == "failed"
    assert report["steps"][2]["screenshot_error"] == "screenshot_failed"
    assert "screenshot" not in report["steps"][3] and "screenshot_error" not in report["steps"][3]


def test_flow_run_steps_picture_none_marks_not_taken() -> None:
    steps = [
        {"tool": "key", "args": {"key": "BACK"}, "screenshot": True},
        {"tool": "key", "args": {"key": "HOME"}, "screenshot": False},
    ]
    report = flow.run_steps(steps, lambda *a: {"ok": True}, device="SER001")
    assert report["status"] == "passed"
    assert report["steps"][0]["screenshot"] == "not_taken"
    assert "screenshot_error" not in report["steps"][0]
    assert "screenshot" not in report["steps"][1]


def test_flow_run_steps_picture_respects_time_limit() -> None:
    clock = FakeClock(start=10.0)
    pic_calls: list[int] = []

    def slow_call(_tool: str, _args: dict[str, Any]) -> dict[str, Any]:
        clock.advance(5.0)
        return {"ok": True}

    steps = [
        {"tool": "key", "args": {"key": "BACK"}, "screenshot": True},
        {"tool": "key", "args": {"key": "HOME"}},
    ]
    report = flow.run_steps(
        steps, slow_call, device="SER001", timeout_s=5, clock=clock,
        picture=lambda idx: (pic_calls.append(idx), None)[1],
    )
    assert pic_calls == []
    assert report["status"] == "timed_out"
    assert report["steps_run"] == 1
    assert report["steps"][0]["ok"] is True
    assert report["steps"][0]["screenshot"] == "failed"
    assert report["steps"][0]["screenshot_error"] == "time_limit"


def test_flow_run_steps_failed_step_or_expect_takes_no_picture() -> None:
    pic_calls: list[int] = []
    picture = lambda idx: (pic_calls.append(idx), None)[1]

    # Step itself fails.
    report = flow.run_steps(
        [{"tool": "key", "args": {"key": "BACK"}, "screenshot": True}],
        lambda *a: {"error": "adb_error", "message": "failed"},
        device="SER001",
        picture=picture,
    )
    assert report["status"] == "failed"
    assert pic_calls == []
    assert "screenshot" not in report["steps"][0]

    # Step succeeds, expect fails.
    report2 = flow.run_steps(
        [{"tool": "key", "args": {"key": "BACK"}, "expect": {"text": "Done"}, "screenshot": True}],
        lambda tool, _args: {"met": False} if tool == "ui_wait" else {"ok": True},
        device="SER001",
        picture=picture,
    )
    assert report2["status"] == "failed"
    assert pic_calls == []
    assert "screenshot" not in report2["steps"][0]


def test_flow_run_steps_cancel_during_or_before_picture() -> None:
    steps = [
        {"tool": "key", "args": {"key": "BACK"}},
        {"tool": "key", "args": {"key": "HOME"}, "screenshot": True},
    ]

    # 1. Picture raises CallCancelled.
    def cancel_pic(_idx: int) -> str | None:
        raise mcp_tools.CallCancelled()

    res1 = flow.run_steps(steps, lambda *a: {"ok": True}, device="SER001", picture=cancel_pic)
    assert res1["status"] == "cancelled" and res1["steps_run"] == 1

    # 2. Picture raises another error while cancelled() is True.
    flag = {"cancelled": False}

    def err_on_cancel(_idx: int) -> str | None:
        flag["cancelled"] = True
        raise RuntimeError("interrupted")

    res2 = flow.run_steps(
        steps, lambda *a: {"ok": True}, device="SER001",
        cancelled=lambda: flag["cancelled"], picture=err_on_cancel,
    )
    assert res2["status"] == "cancelled" and res2["steps_run"] == 1

    # 3. cancelled() flips True during the step call before picture runs.
    flag2 = {"cancelled": False}
    pic_calls: list[int] = []

    def call_sets_cancel(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if args.get("key") == "HOME":
            flag2["cancelled"] = True
        return {"ok": True}

    res3 = flow.run_steps(
        steps, call_sets_cancel, device="SER001",
        cancelled=lambda: flag2["cancelled"],
        picture=lambda idx: (pic_calls.append(idx), None)[1],
    )
    assert res3["status"] == "cancelled" and res3["steps_run"] == 1 and pic_calls == []


def test_flow_file_parse_bind_and_preview_preserve_screenshot(tmp_path: Path) -> None:
    payload = {
        "schema": flow.FLOW_SCHEMA,
        "name": "shot-flow",
        "variables": ["LABEL"],
        "steps": [
            {"tool": "ui_tap_text", "args": {"text": "${LABEL}"}, "screenshot": True},
            {"tool": "key", "args": {"key": "BACK"}, "screenshot": False},
            {"tool": "log_mark", "args": {}},
        ],
    }
    path = tmp_path / "shot.flow.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    flow_def = flow.load_flow_file(path)
    assert flow_def.steps[0]["screenshot"] is True
    assert "screenshot" not in flow_def.steps[1]
    assert "screenshot" not in flow_def.steps[2]

    preview_before = flow.preview_steps(flow_def.steps, redact_templates=True)
    assert preview_before[0]["screenshot"] is True
    assert "screenshot" not in preview_before[1]
    assert "screenshot" not in preview_before[2]

    bound = flow.bind_flow(flow_def, {"LABEL": "Settings"}, device="SER001")
    assert bound[0]["screenshot"] is True
    assert bound[0]["args"]["text"] == "Settings"
    assert "screenshot" not in bound[1]
    assert "screenshot" not in bound[2]

    preview_after = flow.preview_steps(bound)
    assert preview_after[0]["screenshot"] is True
    assert "screenshot" not in preview_after[1]
    assert "screenshot" not in preview_after[2]


def test_steps_without_screenshot_key_are_byte_for_byte_unchanged() -> None:
    clock = FakeClock(start=20.0)
    plain_steps = [
        {"tool": "key", "args": {"key": "BACK"}, "label": "Back"},
        {"tool": "tap", "args": {"x": 5, "y": 6}},
    ]
    false_steps = [
        {"tool": "key", "args": {"key": "BACK"}, "label": "Back", "screenshot": False},
        {"tool": "tap", "args": {"x": 5, "y": 6}, "screenshot": False},
    ]

    assert json.dumps(flow.preview_steps(plain_steps), sort_keys=True) == json.dumps(
        flow.preview_steps(false_steps), sort_keys=True
    )
    assert list(flow.preview_steps(plain_steps)[0]) == ["index", "label", "tool", "args", "expect"]

    def fake_call(_tool: str, _args: dict[str, Any]) -> dict[str, Any]:
        clock.advance(0.1)
        return {"ok": True}

    r1 = flow.run_steps(plain_steps, fake_call, device="SER001", clock=clock)
    clock2 = FakeClock(start=20.0)
    r2 = flow.run_steps(
        false_steps,
        lambda t, a: (clock2.advance(0.1), {"ok": True})[1],
        device="SER001",
        clock=clock2,
        picture=lambda _i: None,
    )
    assert json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True)
    assert all("screenshot" not in s and "screenshot_error" not in s for s in r1["steps"])


def test_mcp_tool_run_steps_passes_picture_and_formats_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_tools, "_target", lambda dev: (Path("adb"), dev or "SER001"))
    clock = FakeClock(start=1.0)
    monkeypatch.setattr(agent_tools, "_MONOTONIC", clock)

    def run_one(_tool: str, _args: dict[str, Any]) -> dict[str, Any]:
        clock.advance(0.05)
        return {"ok": True}

    checked = mcp_steps.check_steps({
        "device": "SER001",
        "steps": [
            {"tool": "key", "args": {"key": "BACK"}, "screenshot": True},
            {"tool": "key", "args": {"key": "HOME"}, "screenshot": True},
            {"tool": "log_mark", "args": {}},
        ],
    })

    seen: list[int] = []

    def pic(index: int) -> str | None:
        seen.append(index)
        return None if index == 0 else "screenshot_failed"

    payload = mcp_steps.tool_run_steps("SER001", checked, 30, run_one, picture=pic)
    assert payload["ok"] is True
    assert seen == [0, 1]
    assert payload["steps"][0]["screenshot"] == "taken"
    assert "screenshot_error" not in payload["steps"][0]
    assert payload["steps"][1]["screenshot"] == "failed"
    assert payload["steps"][1]["screenshot_error"] == "screenshot_failed"
    assert "screenshot" not in payload["steps"][2] and "screenshot_error" not in payload["steps"][2]

    # Without `picture`, requested steps report `not_taken`.
    payload_no_pic = mcp_steps.tool_run_steps("SER001", checked, 30, run_one)
    assert payload_no_pic["steps"][0]["screenshot"] == "not_taken"
    assert "screenshot" not in payload_no_pic["steps"][2]

    # CallCancelled from `picture` propagates as CallCancelled from `tool_run_steps`.
    with pytest.raises(mcp_tools.CallCancelled):
        mcp_steps.tool_run_steps(
            "SER001", checked, 30, run_one,
            picture=lambda _idx: (_ for _ in ()).throw(mcp_tools.CallCancelled()),
        )
