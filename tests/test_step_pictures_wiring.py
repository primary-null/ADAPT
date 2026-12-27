"""Several screenshots in one call, and pictures after chosen steps, as a client receives them. No phone is involved."""
from __future__ import annotations

import base64
import io
import json
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from adapt_adb import cli_flow
from adapt_adb.flow import FlowValidationError
from adapt_adb.mcp import agent_tools, observe
from adapt_adb.mcp import tools as mcp_tools
from adapt_adb.mcp.server import call_seconds, dispatch_tool_call


def png(size=(270, 600)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (10, 90, 200)).save(out, format="PNG")
    return out.getvalue()


@pytest.fixture
def phone(monkeypatch):
    state = {"shots": 0, "fail_from": None}

    def run(argv, **_):
        if "devices" in argv:
            return subprocess.CompletedProcess(argv, 0, "List of devices attached\nPHONE_A\tdevice\n", "")
        if "screencap" in argv:
            state["shots"] += 1
            failed = state["fail_from"] is not None and state["shots"] >= state["fail_from"]
            return subprocess.CompletedProcess(argv, int(failed), b"" if failed else png(), b"")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(mcp_tools, "resolve_adb", lambda: Path("/mock/tool"))
    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr("adapt_adb.doctor.preflight_adb_server", lambda *a, **k: None)
    for module in (observe, agent_tools):
        monkeypatch.setattr(module, "_SLEEP", lambda _s: None)
    return state


def call(name, **args):
    result = dispatch_tool_call(name, {"device": "PHONE_A", **args})
    return [item.type for item in result.content], json.loads(result.content[-1].text), result


def test_burst_returns_every_picture_and_its_time(phone):
    kinds, meta, result = call("screenshot", count=3)
    assert kinds == ["image"] * 3 + ["text"] and result.is_error is False
    assert meta["count"] == 3 and [shot["width"] for shot in meta["shots"]] == [270] * 3
    assert meta["shots"][0]["at_ms"] == 0 and "content_notice" in meta


def test_one_picture_answers_as_before(phone):
    kinds, meta, _ = call("screenshot", count=1)
    assert kinds == ["image", "text"] and "shots" not in meta and "count" not in meta


@pytest.mark.parametrize("args", [{"count": 0}, {"count": 9}, {"count": True}, {"count": 2, "interval_ms": 2001}])
def test_burst_limits_are_checked_first(phone, args):
    _, answer, result = call("screenshot", **args)
    assert result.is_error and answer["error"] == "invalid_params" and phone["shots"] == 0


def test_burst_failure_and_bad_region_are_errors(phone):
    assert call("screenshot", count=2, region=[0, 0, 9000, 50])[1]["invalid_arguments"] == ["region"]
    phone["fail_from"] = 1
    kinds, answer, _ = call("screenshot", count=2)
    assert kinds == ["text"] and answer["error"] == "screenshot_failed"


def test_steps_return_a_picture_for_each_chosen_step(phone):
    pause = {"tool": "pause", "args": {"duration_ms": 10}}
    kinds, answer, _ = call("run_steps", steps=[{**pause, "screenshot": True}, pause, {**pause, "screenshot": True}])
    assert kinds == ["image", "image", "text"] and answer["ok"] is True
    assert [item["step"] for item in answer["pictures"]] == [1, 3]
    assert [step.get("screenshot") for step in answer["steps"]] == ["taken", None, "taken"]
    kinds, answer, _ = call("run_steps", steps=[{**pause, "screenshot": True}], observe="screenshot")
    assert kinds == ["image", "image", "text"] and answer["observed"] == "screenshot"


def test_a_picture_that_fails_does_not_fail_the_step(phone):
    phone["fail_from"] = 1
    kinds, answer, _ = call("run_steps", steps=[{"tool": "pause", "args": {"duration_ms": 10}, "screenshot": True}])
    assert kinds == ["text"] and answer["ok"] is True and "pictures" not in answer
    assert answer["steps"][0]["screenshot_error"] == "screenshot_failed"


def test_the_lease_covers_the_pictures():
    pause = {"tool": "pause", "args": {"duration_ms": 10}}
    assert call_seconds("run_steps", {"steps": [{**pause, "screenshot": True}]}) == call_seconds("run_steps", {"steps": [pause]}) + 15


def flow_file(tmp_path, shot=True):
    step = {"tool": "pause", "args": {"duration_ms": 10}, **({"screenshot": True} if shot else {})}
    path = tmp_path / "a.flow.json"
    path.write_text(json.dumps({"schema": "adapt.flow/1", "name": "Look", "steps": [step]}))
    return path


def test_flow_run_saves_full_size_pictures_in_a_new_folder(phone, tmp_path):
    folder = tmp_path / "pictures"
    report = cli_flow.execute_flow(flow_file(tmp_path), devices=["PHONE_A"], yes=True, pictures=folder)
    assert report["ok"] and [Path(item).name for item in report["pictures"]] == ["step01.png"]
    assert (folder / "step01.png").read_bytes() == png()
    with pytest.raises(FlowValidationError):
        cli_flow.execute_flow(flow_file(tmp_path), devices=["PHONE_A"], yes=True, pictures=folder)


def test_flow_run_names_pictures_by_phone_and_previews_without_a_folder(phone, tmp_path):
    folder = tmp_path / "pictures"
    preview = cli_flow.execute_flow(flow_file(tmp_path), devices=["PHONE_A"], pictures=folder)
    assert preview["steps"][0]["screenshot"] is True and not folder.exists()
    cli_flow.execute_flow(flow_file(tmp_path), devices=["PHONE_A", "PHONE_B"], yes=True, pictures=folder)
    assert sorted(item.name for item in folder.iterdir()) == ["phone1-step01.png", "phone2-step01.png"]


def test_flow_run_refuses_a_folder_when_no_step_asks_for_a_picture(phone, tmp_path):
    with pytest.raises(FlowValidationError, match="screenshot"):
        cli_flow.execute_flow(flow_file(tmp_path, shot=False), devices=["PHONE_A"], yes=True, pictures=tmp_path / "p")


def test_pictures_are_jpeg(phone):
    result = dispatch_tool_call("screenshot", {"device": "PHONE_A", "count": 2})
    assert all(base64.b64decode(item.data).startswith(b"\xff\xd8\xff") for item in result.content[:-1])
