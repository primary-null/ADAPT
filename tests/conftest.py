"""Shared test isolation.

`adb.resolve_adb_details` reads the real ~/.profile of whoever runs the tests to find the
platform-tools folder `adapt setup` registered. A developer who ran `adapt setup` on a POSIX
host and runs the tests from a shell without that folder on PATH would otherwise change the
outcome of every test that resolves adb for real. Tests of that lookup re-enable it
explicitly (tests/test_registered_managed_adb.py).
"""

from __future__ import annotations

import pytest

import adapt_adb.adb as adb_mod

REAL_MANAGED_REGISTRATION = adb_mod._real_managed_registration


@pytest.fixture(autouse=True)
def _ignore_the_runners_registered_managed_copy(monkeypatch):
    monkeypatch.setattr(adb_mod, "_real_managed_registration", lambda override_var: None)


@pytest.fixture(autouse=True)
def _not_an_elevated_windows_session(monkeypatch):
    """CI Windows runners run as Administrator, which adds ADAPT's elevated-session warning to
    every human CLI run. Tests start from a normal session; the tests of that warning set
    `_is_windows_admin` (or `_privilege_warning_text`) themselves."""
    import adapt_adb.cli as cli_mod
    import adapt_adb.doctor as doctor_mod

    monkeypatch.setattr(cli_mod, "_is_windows_admin", lambda: False)
    monkeypatch.setattr(doctor_mod, "_is_windows_admin", lambda: False)


@pytest.fixture(autouse=True)
def _device_leases_in_a_temporary_folder(tmp_path_factory, monkeypatch):
    """MCP servers created by tests keep their phone leases in a temporary folder, never in the
    real per-user state directory an `adapt mcp` on this computer uses."""
    from adapt_adb.mcp import leases

    folder = tmp_path_factory.mktemp("leases")
    monkeypatch.setattr(leases, "default_lease_dir", lambda: folder)


@pytest.fixture(autouse=True)
def _no_real_phone_is_asked_whether_it_is_locked(monkeypatch):
    """After a failed step ADAPT asks the phone whether it was locked. tests/test_screen_lock.py covers that."""
    from adapt_adb import screen_lock

    monkeypatch.setattr(screen_lock, "phone_state", lambda adb, serial: None)


@pytest.fixture(autouse=True)
def _no_direct_windows_listener_answers(monkeypatch):
    """Tests describe the adb server through faked `netstat` and process queries. The direct
    Windows calls would describe the computer running the tests instead, so they give no answer
    here; tests/test_win_listener.py covers them on their own."""
    import adapt_adb.doctor as doctor_mod

    monkeypatch.setattr(doctor_mod, "listener_pids", lambda port: None)
    monkeypatch.setattr(doctor_mod, "process_owner", lambda pid: None)
    monkeypatch.setattr(doctor_mod, "_ADB_VERSION_CACHE", {})
