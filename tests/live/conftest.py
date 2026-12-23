"""Live tests on a real phone, driven through ADAPT's MCP server over stdio.

Opt-in: everything under tests/live is skipped unless ADAPT_LIVE_DEVICE names one adb
transport (a USB serial or IP:PORT from `adapt devices`). The suite installs, launches and
stops only `dev.adapt.fixture`. See docs/live-testing.md.

A JSON report is written to the path in ADAPT_LIVE_REPORT, or to `--live-report PATH` when
pytest is started on this folder (`pytest tests/live --live-report out.json`).
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import platform
import sys
import tempfile
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import pytest

LIVE_ENV = "ADAPT_LIVE_DEVICE"
REPORT_ENV = "ADAPT_LIVE_REPORT"
FIXTURE_PACKAGE = "dev.adapt.fixture"
LIVE_DIR = Path(__file__).resolve().parent
REPO_ROOT = LIVE_DIR.parents[1]
FIXTURE_DIR = LIVE_DIR / "fixture_app"

# Filled while the suite runs; written as the JSON report at the end.
_REPORT: dict[str, Any] = {"tests": [], "device": {}, "notes": {}}


def live_device() -> str | None:
    value = (os.environ.get(LIVE_ENV) or "").strip()
    return value or None


def record_note(key: str, value: Any) -> None:
    """Keep an observation (for example which busy outcome a phone gave) in the report."""
    _REPORT["notes"][key] = value


# ---------------------------------------------------------------------------
# pytest hooks
# ---------------------------------------------------------------------------

def pytest_addoption(parser):
    # Only registered when pytest starts on this folder (pytest only reads options from
    # conftests it loads at startup); ADAPT_LIVE_REPORT works in every case.
    with contextlib.suppress(ValueError):
        parser.addoption("--live-report", default=None, help="Write the live-test JSON report to this path.")


def pytest_configure(config):
    config.addinivalue_line("markers", f"live: needs a real phone named by {LIVE_ENV}; skipped otherwise")


def _is_live_item(item) -> bool:
    try:
        Path(str(item.fspath)).resolve().relative_to(LIVE_DIR)
    except ValueError:
        return False
    return True


def pytest_collection_modifyitems(config, items):
    skip = pytest.mark.skip(reason=f"live phone tests: set {LIVE_ENV}=SERIAL to run them")
    for item in items:
        if _is_live_item(item):
            item.add_marker(pytest.mark.live)
            if live_device() is None:
                item.add_marker(skip)


def pytest_runtest_logreport(report):
    if live_device() is None or not _is_live_item(report):
        return
    if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
        entry = {
            "test": report.nodeid.split("::")[-1],
            "outcome": report.outcome,
            "duration_s": round(report.duration, 3),
        }
        if report.outcome != "passed":
            text = report.longreprtext or ""
            entry["detail"] = text[-2000:]
        _REPORT["tests"].append(entry)


def pytest_sessionfinish(session, exitstatus):
    if live_device() is None or not _REPORT["tests"]:
        return
    path = os.environ.get(REPORT_ENV)
    with contextlib.suppress(ValueError, AttributeError):
        path = session.config.getoption("--live-report") or path
    if not path:
        return
    receipt_file = FIXTURE_DIR / "build.json"
    receipt = json.loads(receipt_file.read_text(encoding="utf-8")) if receipt_file.is_file() else {}
    counts: dict[str, int] = {}
    for entry in _REPORT["tests"]:
        counts[entry["outcome"]] = counts.get(entry["outcome"], 0) + 1
    report = {
        "schema_version": 1,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "device": {"transport": live_device(), **_REPORT["device"]},
        "host": {"os": platform.system(), "python": platform.python_version()},
        "fixture": {"apk_sha256": receipt.get("apk_sha256"), "source_sha256": receipt.get("source_sha256")},
        "counts": counts,
        "tests": _REPORT["tests"],
        "notes": _REPORT["notes"],
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes((json.dumps(report, indent=2) + "\n").encode("utf-8"))


# ---------------------------------------------------------------------------
# MCP client
# ---------------------------------------------------------------------------

@dataclass
class ToolResult:
    name: str
    arguments: dict[str, Any]
    is_error: bool
    payload: dict[str, Any]
    images: list[Any] = field(default_factory=list)

    def describe(self) -> str:
        return f"{self.name}({json.dumps(self.arguments)}) -> is_error={self.is_error} payload={json.dumps(self.payload)[:3000]}"


class LiveMcp:
    """A real ADAPT MCP server on stdio, reached through the MCP client SDK.

    The async session lives on an anyio event loop in a helper thread; tests call it
    synchronously through a blocking portal.
    """

    def __init__(self, device: str, env: dict[str, str] | None = None):
        import anyio.from_thread
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.device = device
        self._stack = contextlib.ExitStack()
        log = tempfile.NamedTemporaryFile(prefix="adapt-live-mcp-", suffix=".log", delete=False, mode="w", encoding="utf-8")
        self.stderr_log = Path(log.name)
        self._stack.callback(log.close)
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "adapt_adb", "mcp"],
            env={**os.environ, **(env or {})},
            cwd=str(REPO_ROOT),
        )
        self.portal = self._stack.enter_context(anyio.from_thread.start_blocking_portal())
        read, write = self._stack.enter_context(self.portal.wrap_async_context_manager(stdio_client(params, errlog=log)))
        self.session = self._stack.enter_context(self.portal.wrap_async_context_manager(ClientSession(read, write)))
        self.portal.call(self.session.initialize)

    def close(self) -> None:
        self._stack.close()

    def call(self, name: str, arguments: dict[str, Any] | None = None, *, timeout_s: float = 120) -> ToolResult:
        arguments = dict(arguments or {})
        result = self.portal.call(partial(self.session.call_tool, name, arguments, read_timeout_seconds=timeout_s))
        payload: dict[str, Any] = {}
        images = []
        for item in getattr(result, "content", None) or []:
            kind = getattr(item, "type", None)
            if kind == "text" and not payload:
                try:
                    payload = json.loads(item.text)
                except ValueError:
                    payload = {"_unparsed_text": item.text}
            elif kind == "image":
                images.append(item)
        return ToolResult(name, arguments, bool(getattr(result, "is_error", False)), payload, images)

    def device_call(self, name: str, **arguments: Any) -> ToolResult:
        return self.call(name, {"device": self.device, **arguments})


@pytest.fixture(scope="session")
def device() -> str:
    serial = live_device()
    if serial is None:
        pytest.skip(f"set {LIVE_ENV} to run live tests")
    return serial


@pytest.fixture(scope="session")
def mcp(device):
    client = LiveMcp(device)
    try:
        yield client
    finally:
        # Never leave the fixture running (and never busy) on the phone.
        with contextlib.suppress(Exception):
            client.device_call("app_stop", package=FIXTURE_PACKAGE)
        client.close()


def set_device_report(info: dict[str, Any]) -> None:
    _REPORT["device"].update({k: v for k, v in info.items() if v is not None})


def decode_image(item: Any) -> bytes:
    return base64.b64decode(item.data)
