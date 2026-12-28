"""Per-phone leases between MCP sessions (`adapt_adb.mcp.leases`). Offline: adb is faked."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from adapt_adb.mcp import api_version
from adapt_adb.mcp import leases as L
from adapt_adb.mcp import tools as mcp_tools
from adapt_adb.mcp.access import LEASED_TOOLS, MUTATING_TOOLS, OBSERVATION_TOOLS, AccessPolicy

SERIAL = "SERIAL0001"
MDNS = f"adb-{SERIAL}-AbC123._adb-tls-connect._tcp"
ADDRESS = "192.0.2.10:5555"
ROOT = Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def manager(folder: Path, holder: str, clock: Clock | None = None, **kwargs: Any) -> L.LeaseManager:
    m = L.LeaseManager(folder, holder_id=holder, clock=clock or Clock(), **kwargs)
    m.set_client(f"Client{holder}", "1.0")
    return m


def lease_file(folder: Path, key: str = SERIAL) -> Path:
    return folder / f"{L.key_digest(key)}.json"


def dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


# ---------------------------------------------------------------------------
# LeaseManager
# ---------------------------------------------------------------------------

def test_acquire_writes_hashed_file_without_serial(tmp_path: Path) -> None:
    a = manager(tmp_path, "A")
    assert a.acquire(SERIAL) is None
    path = lease_file(tmp_path)
    assert path.is_file() and len(path.stem) == 16
    raw = path.read_text(encoding="utf-8")
    record = json.loads(raw)
    assert set(record) == {"holder", "pid", "client", "started_at", "last_used", "expires_at"}
    assert record["holder"] == "A" and record["pid"] == os.getpid()
    assert record["client"] == {"name": "ClientA", "version": "1.0"}
    assert record["expires_at"] == record["last_used"] + L.LEASE_TTL_SECONDS + L.DEFAULT_CALL_SECONDS
    for name in os.listdir(tmp_path):
        assert SERIAL not in name
    assert SERIAL not in raw and "192.0.2" not in raw
    assert a.held_keys == {SERIAL}


def test_same_holder_renews_and_keeps_start(tmp_path: Path) -> None:
    clock = Clock()
    a = manager(tmp_path, "A", clock)
    a.acquire(SERIAL)
    first = json.loads(lease_file(tmp_path).read_text())
    clock.now += 30
    assert a.acquire(SERIAL) is None
    second = json.loads(lease_file(tmp_path).read_text())
    assert second["started_at"] == first["started_at"]
    assert second["last_used"] == first["last_used"] + 30


def test_other_live_holder_is_refused_and_named(tmp_path: Path) -> None:
    clock = Clock()
    a, b = manager(tmp_path, "A", clock), manager(tmp_path, "B", clock)
    a.acquire(SERIAL, call_s=5)
    a.finish(SERIAL)
    clock.now += 20
    holder = b.acquire(SERIAL)
    assert holder is not None
    assert holder.client == "ClientA 1.0"
    assert holder.expires_in_s == L.LEASE_TTL_SECONDS - 20
    assert holder.since.endswith("Z")
    assert json.loads(lease_file(tmp_path).read_text())["holder"] == "A"  # unchanged
    assert b.held_keys == frozenset()


def test_expired_lease_is_taken_over(tmp_path: Path) -> None:
    clock = Clock()
    a, b = manager(tmp_path, "A", clock), manager(tmp_path, "B", clock)
    a.acquire(SERIAL)
    a.finish(SERIAL)
    clock.now += L.LEASE_TTL_SECONDS + 1
    assert b.acquire(SERIAL) is None
    assert json.loads(lease_file(tmp_path).read_text())["holder"] == "B"
    # A's late finish or release must not touch B's lease.
    a.finish(SERIAL)
    a.release(SERIAL)
    assert json.loads(lease_file(tmp_path).read_text())["holder"] == "B"


def test_lease_of_ended_process_is_taken_over(tmp_path: Path) -> None:
    gone = manager(tmp_path, "A", pid=dead_pid())
    gone.acquire(SERIAL)
    assert manager(tmp_path, "B").acquire(SERIAL) is None


def test_unreadable_lease_is_taken_over(tmp_path: Path) -> None:
    tmp_path.mkdir(exist_ok=True)
    lease_file(tmp_path).write_bytes(b"{not json")
    assert manager(tmp_path, "B").acquire(SERIAL) is None


def test_far_future_expiry_counts_as_stale(tmp_path: Path) -> None:
    clock = Clock()
    a = manager(tmp_path, "A", Clock(clock.now + 100_000))  # its clock ran far ahead
    a.acquire(SERIAL)
    assert manager(tmp_path, "B", clock).acquire(SERIAL) is None


def test_pid_alive() -> None:
    assert L.pid_alive(os.getpid())
    assert not L.pid_alive(dead_pid())
    assert not L.pid_alive(0) and not L.pid_alive(None) and not L.pid_alive(True)


def test_finish_keeps_ttl_from_end_of_call(tmp_path: Path) -> None:
    clock = Clock()
    a = manager(tmp_path, "A", clock)
    a.acquire(SERIAL, call_s=300)
    clock.now += 100
    a.finish(SERIAL)
    record = json.loads(lease_file(tmp_path).read_text())
    assert record["expires_at"] == clock.now + L.LEASE_TTL_SECONDS


def test_release_and_release_all(tmp_path: Path) -> None:
    a = manager(tmp_path, "A")
    a.acquire(SERIAL)
    a.acquire("OTHER0002")
    a.release(SERIAL)
    assert not lease_file(tmp_path).exists() and lease_file(tmp_path, "OTHER0002").exists()
    a.release_all()
    assert not lease_file(tmp_path, "OTHER0002").exists()
    assert a.held_keys == frozenset()
    assert manager(tmp_path, "B").acquire(SERIAL) is None


def test_client_text_is_cleaned(tmp_path: Path) -> None:
    a = L.LeaseManager(tmp_path, holder_id="A")
    a.set_client("Evil\x1b[31mClient" + "x" * 200, "1\n2")
    assert "\x1b" not in a.client_name and len(a.client_name) <= 64
    assert a.client_version == "1 2"


def test_env_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from adapt_adb.mcp import server

    for value in ("0", "false", "OFF", "no"):
        assert not L.leases_enabled({L.ENV_VAR: value})
        monkeypatch.setenv(L.ENV_VAR, value)
        assert server.new_lease_manager() is None
    assert L.leases_enabled({}) and L.leases_enabled({L.ENV_VAR: "1"})
    monkeypatch.delenv(L.ENV_VAR)
    assert isinstance(server.new_lease_manager(), L.LeaseManager)


def test_default_dir_is_per_user_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.undo()  # the conftest fixture points it at a temporary folder
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert L.default_lease_dir() == tmp_path / "adapt" / "leases"


# ---------------------------------------------------------------------------
# Races
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("stale", ["expired", "missing"])
def test_concurrent_acquire_threads_exactly_one_wins(tmp_path: Path, stale: str) -> None:
    clock = Clock()
    if stale == "expired":
        old = manager(tmp_path, "OLD", clock)
        old.acquire(SERIAL)
        old.finish(SERIAL)
        clock.now += L.LEASE_TTL_SECONDS + 5
    contenders = [manager(tmp_path, f"T{i}", clock) for i in range(8)]
    barrier = threading.Barrier(len(contenders))
    results: dict[str, Any] = {}

    def run(m: L.LeaseManager) -> None:
        barrier.wait()
        results[m.holder_id] = m.acquire(SERIAL)

    threads = [threading.Thread(target=run, args=(m,)) for m in contenders]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    winners = [h for h, r in results.items() if r is None]
    assert len(results) == len(contenders) and len(winners) == 1
    assert json.loads(lease_file(tmp_path).read_text())["holder"] == winners[0]


def test_concurrent_takeover_processes_exactly_one_wins(tmp_path: Path) -> None:
    gone = manager(tmp_path, "OLD", pid=dead_pid())
    gone.acquire(SERIAL)
    start = time.time() + 1.5
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from adapt_adb.mcp.leases import LeaseManager\n"
        "m = LeaseManager(Path(sys.argv[1]), holder_id=sys.argv[2])\n"
        "time.sleep(max(0, float(sys.argv[3]) - time.time()))\n"
        "print('won' if m.acquire(sys.argv[4]) is None else 'busy')\n"
        "time.sleep(1.0)\n"  # stay alive so the winner's lease stays live for the others
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    procs = [
        subprocess.Popen([sys.executable, "-c", script, str(tmp_path), f"P{i}", str(start), SERIAL],
                         stdout=subprocess.PIPE, text=True, env=env)
        for i in range(4)
    ]
    outputs = [p.communicate(timeout=60)[0].strip() for p in procs]
    assert sorted(outputs) == ["busy", "busy", "busy", "won"], outputs


# ---------------------------------------------------------------------------
# Phone keys
# ---------------------------------------------------------------------------

@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(mcp_tools, "_PHONE_KEYS", {})

    def probe(adb_path: Any, transport: str) -> str | None:
        calls.append(transport)
        return SERIAL if transport == ADDRESS else None

    monkeypatch.setattr(mcp_tools, "_probe_hardware_serial", probe)
    return calls


def test_twin_transports_share_one_key(probes: list[str]) -> None:
    adb = Path("adb")
    assert mcp_tools.phone_key(adb, {"device": SERIAL, "transport": "usb"}) == SERIAL
    assert mcp_tools.phone_key(adb, {"device": MDNS, "transport": "tcp"}) == SERIAL
    assert mcp_tools.phone_key(adb, {"device": ADDRESS, "transport": "tcp"}) == SERIAL
    assert mcp_tools.phone_key(adb, {"device": ADDRESS, "transport": "tcp"}) == SERIAL
    assert probes == [ADDRESS]  # probed once, then cached


def test_failed_probe_falls_back_to_transport_name(probes: list[str]) -> None:
    other = "192.0.2.11:5555"
    assert mcp_tools.phone_key(Path("adb"), {"device": other, "transport": "tcp"}) == other
    assert mcp_tools.phone_key(Path("adb"), {"device": other, "transport": "tcp"}) == other
    assert probes == [other]


# ---------------------------------------------------------------------------
# Dispatcher: two sessions on one phone
# ---------------------------------------------------------------------------

def test_leased_tools_are_the_acting_tools() -> None:
    assert LEASED_TOOLS == MUTATING_TOOLS
    assert not LEASED_TOOLS & OBSERVATION_TOOLS


class FakeAdb:
    """One ready phone listed under USB and IP:PORT; records every device command."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.listed = [
            {"device": SERIAL, "state": "device", "transport": "usb", "model": "Example", "product": "example"},
            {"device": ADDRESS, "state": "device", "transport": "tcp", "model": "Example", "product": "example"},
        ]

    def run_adb(self, adb_path: Any, args: list[str], *, serial: str | None = None, **kwargs: Any) -> Any:
        self.commands.append([serial or "", *args])
        out = SERIAL if args[-1:] == ["ro.serialno"] else ""
        return subprocess.CompletedProcess(args, 0, out, "")

    def acted(self) -> list[list[str]]:
        return [c for c in self.commands if "input" in c]


@pytest.fixture
def adb(monkeypatch: pytest.MonkeyPatch) -> FakeAdb:
    fake = FakeAdb()
    monkeypatch.setattr(mcp_tools, "_PHONE_KEYS", {})
    monkeypatch.setattr(mcp_tools, "resolve_adb", lambda: Path("adb"))
    monkeypatch.setattr(mcp_tools, "list_connected_devices", lambda *a, **k: [dict(d) for d in fake.listed])
    monkeypatch.setattr(mcp_tools, "run_adb", fake.run_adb)
    monkeypatch.setattr(mcp_tools, "capture_ui_summary", lambda *a, **k: {
        "nodes": [], "total": 0, "truncated": False, "tree": {"ids": [], "parents": [], "scrollable": []}})
    monkeypatch.setattr(mcp_tools, "capture_screenshot_jpeg", lambda *a, **k: ("AAAA", {"width": 1, "height": 1}))
    return fake


def payload(result: Any) -> dict[str, Any]:
    return json.loads(result.content[-1].text)


def test_second_session_gets_device_busy_and_no_command(tmp_path: Path, adb: FakeAdb) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    clock = Clock()
    first, second = manager(tmp_path, "A", clock), manager(tmp_path, "B", clock)
    policy_a, policy_b = AccessPolicy(), AccessPolicy()

    ok = dispatch_tool_call("tap", {"x": 1, "y": 2, "device": SERIAL}, policy=policy_a, leases=first)
    assert not ok.is_error and len(adb.acted()) == 1

    clock.now += 10
    # The same phone under its other transport name: one lease.
    busy = dispatch_tool_call("tap", {"x": 3, "y": 4, "device": ADDRESS}, policy=policy_b, leases=second)
    data = payload(busy)
    assert busy.is_error and data["error"] == "device_busy"
    assert data["device"] == ADDRESS
    assert data["held_by"] == {"client": "ClientA 1.0", "since": data["held_by"]["since"],
                               "expires_in_s": L.LEASE_TTL_SECONDS - 10}
    assert data["failure"]["id"] == "device.busy"
    assert data["failure"]["retry"] == "after_user_action" and data["failure"]["ask_user"]
    assert data["devices"] == [{"device": ADDRESS, "state": "device"}]
    assert len(adb.acted()) == 1  # nothing ran for the second session
    assert busy.meta == api_version.result_meta()

    # Read-only tools of the second session still work while the phone is leased.
    shot = dispatch_tool_call("screenshot", {"device": SERIAL}, policy=policy_b, leases=second)
    assert not shot.is_error
    summary = dispatch_tool_call("ui_summary", {"device": SERIAL}, policy=policy_b, leases=second)
    assert not summary.is_error and "error" not in payload(summary)
    assert second.held_keys == frozenset()

    # The first session acting again renews; after the TTL from its last call, the second wins.
    clock.now += 50
    assert not dispatch_tool_call("key", {"key": "BACK", "device": SERIAL}, policy=policy_a, leases=first).is_error
    clock.now += L.LEASE_TTL_SECONDS - 1
    assert payload(dispatch_tool_call("tap", {"x": 5, "y": 6, "device": SERIAL}, policy=policy_b,
                                      leases=second))["error"] == "device_busy"
    clock.now += 2
    late = dispatch_tool_call("tap", {"x": 5, "y": 6, "device": SERIAL}, policy=policy_b, leases=second)
    assert not late.is_error and adb.acted()[-1][-2:] == ["5", "6"]


def test_release_frees_the_phone_at_once(tmp_path: Path, adb: FakeAdb) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    first, second = manager(tmp_path, "A"), manager(tmp_path, "B")
    dispatch_tool_call("tap", {"x": 1, "y": 2, "device": SERIAL}, leases=first)
    assert payload(dispatch_tool_call("tap", {"x": 1, "y": 2, "device": SERIAL}, leases=second))["error"] == "device_busy"
    first.release_all()
    assert not dispatch_tool_call("tap", {"x": 1, "y": 2, "device": SERIAL}, leases=second).is_error


def test_read_only_tools_never_touch_leases(tmp_path: Path, adb: FakeAdb, monkeypatch: pytest.MonkeyPatch) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    m = manager(tmp_path, "A")
    monkeypatch.setattr(m, "acquire", lambda *a, **k: pytest.fail("read-only tool took a lease"))
    for name in ("screenshot", "ui_summary", "device_info"):
        dispatch_tool_call(name, {"device": SERIAL}, leases=m)
    assert not list(tmp_path.glob("*.json"))


def test_without_lease_manager_nothing_is_leased(tmp_path: Path, adb: FakeAdb) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    manager(tmp_path, "A").acquire(SERIAL)
    assert not dispatch_tool_call("tap", {"x": 1, "y": 2, "device": SERIAL}).is_error


def test_unusable_lease_folder_does_not_block_acting(tmp_path: Path, adb: FakeAdb) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    blocker = tmp_path / "file"
    blocker.write_text("x")
    m = manager(blocker / "leases", "A")  # a folder under a file cannot be created
    assert not dispatch_tool_call("tap", {"x": 1, "y": 2, "device": SERIAL}, leases=m).is_error
    assert len(adb.acted()) == 1


def test_need_device_refusal_takes_no_lease(tmp_path: Path, adb: FakeAdb) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    m = manager(tmp_path, "A")
    assert payload(dispatch_tool_call("tap", {"x": 1, "y": 2}, leases=m))["error"] == "need_device"
    assert m.held_keys == frozenset()


def test_named_agents_of_one_session_take_turns(tmp_path: Path, adb: FakeAdb) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    clock = Clock()
    session, other = manager(tmp_path, "A", clock), manager(tmp_path, "B", clock)

    def tap(leases: L.LeaseManager = session, **named: str) -> Any:
        return payload(dispatch_tool_call("tap", {"x": 1, "y": 2, "device": SERIAL, **named}, leases=leases))

    assert tap()["ok"] and tap(agent="carbon")["ok"]  # the lead hands the phone over at once
    acted = len(adb.acted())
    for refused in (tap(), tap(agent="neon")):
        assert refused["error"] == "device_busy" and refused["held_by"]["agent"] == "carbon"
        assert refused["message"].startswith("Agent carbon of this session is using this phone")
    assert "agent carbon" in tap(other)["message"] and len(adb.acted()) == acted
    clock.now += L.LEASE_TTL_SECONDS - 1
    assert tap(agent="carbon")["ok"]  # still its own, and renewed
    clock.now += L.LEASE_TTL_SECONDS - 1
    assert tap(agent="neon")["error"] == "device_busy"
    clock.now += 2
    assert tap(agent="neon")["ok"]
    session.release_all()
    assert tap(other)["ok"]


def test_the_name_reaches_no_tool_and_is_checked(tmp_path: Path, adb: FakeAdb) -> None:
    from adapt_adb.mcp.server import dispatch_tool_call

    for name, args in (("key", {"key": "BACK"}), ("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4})):
        assert not dispatch_tool_call(name, {**args, "device": SERIAL, "agent": "carbon"}, leases=manager(tmp_path, "A")).is_error
    for bad in ("", "-x", "a\nb", "x" * 41):
        assert payload(dispatch_tool_call("key", {"key": "BACK", "device": SERIAL, "agent": bad}))["error"] == "invalid_params"
    advertised = {t["name"] for t in mcp_tools.TOOL_SCHEMAS if "agent" in t["inputSchema"]["properties"]}
    assert advertised == LEASED_TOOLS


def test_two_sdk_sessions_and_release_on_shutdown(tmp_path: Path, adb: FakeAdb) -> None:
    pytest.importorskip("mcp")
    import anyio
    from mcp import Client

    from adapt_adb.mcp.server import create_server

    first, second = L.LeaseManager(tmp_path, holder_id="A"), L.LeaseManager(tmp_path, holder_id="B")

    async def run() -> None:
        async with Client(create_server(leases=first)) as one:
            assert not (await one.call_tool("tap", {"x": 1, "y": 2, "device": SERIAL})).is_error
            async with Client(create_server(leases=second)) as two:
                busy = await two.call_tool("swipe", {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "device": SERIAL})
                data = payload(busy)
                assert busy.is_error and data["error"] == "device_busy"
                assert data["held_by"]["client"] != "unknown"  # the first client's initialize name
                assert not (await two.call_tool("ui_summary", {"device": SERIAL})).is_error
        # The first server stopped: its lease is gone, so a new session can act at once.
        assert not lease_file(tmp_path).exists()
        async with Client(create_server(leases=second)) as two:
            assert not (await two.call_tool("tap", {"x": 1, "y": 2, "device": SERIAL})).is_error

    anyio.run(run)
    assert len(adb.acted()) == 2


def test_session_resource_names_phone_sharing(monkeypatch: pytest.MonkeyPatch) -> None:
    from adapt_adb.mcp import resources

    assert "Phone sharing: on" in resources.read_topic("session", AccessPolicy())["text"]
    monkeypatch.setenv(L.ENV_VAR, "0")
    assert "Phone sharing: off" in resources.read_topic("session", AccessPolicy())["text"]
    assert "Phone sharing" not in resources.read_topic("session", AccessPolicy(read_only=True))["text"]
