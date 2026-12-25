"""The direct Windows answers behind the shared-server check, and what the check does with them."""

from __future__ import annotations

import os
import socket
import struct
import subprocess
import sys
from pathlib import Path

import pytest

import adapt_adb.doctor as doctor_mod
from adapt_adb import win_listener
from adapt_adb.doctor import UnsafeAdbServerError, preflight_adb_server
from adapt_adb.win_listener import AF_INET, AF_INET6, parse_listener_table

VERSION = "Android Debug Bridge version 1.0.41\nVersion 37.0.3-16887417\n"


def _row4(port: int, pid: int) -> bytes:
    return struct.pack("<I4s", 2, b"\x7f\0\0\1") + struct.pack(">HH", port, 0) + struct.pack("<III", 0, 0, pid)


def _row6(port: int, pid: int) -> bytes:
    return bytes(16) + struct.pack("<I", 0) + struct.pack(">HH", port, 0) + bytes(16) + struct.pack("<IIII", 0, 0, 2, pid)


def _table(*rows: bytes) -> bytes:
    return struct.pack("<I", len(rows)) + b"".join(rows)


@pytest.mark.parametrize("family, row", [(AF_INET, _row4), (AF_INET6, _row6)])
def test_table_gives_only_the_pids_on_that_port(family, row):
    raw = _table(row(80, 4), row(5037, 4242), row(5038, 7)) + b"\0" * 100
    assert parse_listener_table(raw, family, 5037) == [4242]
    assert parse_listener_table(_table(), family, 5037) == []


@pytest.mark.parametrize("raw", [b"", b"\1\0", struct.pack("<I", 2) + _row4(5037, 1), struct.pack("<I", 0xFFFFFFFF)])
def test_a_truncated_table_is_no_answer(raw):
    assert parse_listener_table(raw, AF_INET, 5037) is None


def test_one_unreadable_family_is_no_answer(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(win_listener, "_read_listener_table",
                        lambda family: _table(_row4(5037, 9)) if family == AF_INET else None)
    assert win_listener.listener_pids(5037) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows calls")
def test_real_listener_and_owner_of_this_process():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        assert win_listener.listener_pids(port) == [os.getpid()]
    assert win_listener.listener_pids(port) == []
    owner = win_listener.process_owner(os.getpid())
    assert owner is not None
    account = doctor_mod._current_windows_account()
    assert account and f"{owner[1]}\\{owner[2]}".casefold() == account.casefold()
    assert owner[0].is_file()


@pytest.mark.parametrize("pid", [0, -1])
def test_no_owner_without_a_process(pid):
    assert win_listener.process_owner(pid) is None


@pytest.fixture
def windows(monkeypatch, tmp_path):
    """A Windows host whose own user runs the selected adb as the server; returns the spawned argvs."""
    adb = tmp_path / "adb.exe"
    adb.write_bytes(b"x")
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append([str(part) for part in argv])
        return subprocess.CompletedProcess(argv, 0, VERSION, "")

    monkeypatch.setattr(doctor_mod.subprocess, "run", run)
    monkeypatch.setattr(doctor_mod, "_detect_host_os", lambda: "windows")
    monkeypatch.setattr(doctor_mod, "_current_windows_account", lambda: "HOST\\alice")
    monkeypatch.setattr(doctor_mod, "listener_pids", lambda port: [4242])
    monkeypatch.setattr(doctor_mod, "process_owner", lambda pid: (adb, "HOST", "alice"))
    return adb, calls


def _check(adb: Path) -> None:
    preflight_adb_server(adb, ["devices"], environ={})


def test_repeated_checks_ask_the_adb_version_once(windows):
    adb, calls = windows
    for _ in range(3):
        _check(adb)
    assert calls == [[str(adb), "version"]]


def test_a_replaced_adb_file_is_asked_again(windows):
    adb, calls = windows
    _check(adb)
    adb.write_bytes(b"another build")
    _check(adb)
    assert len(calls) == 2


def test_owner_and_listener_are_read_again_every_time(windows, monkeypatch):
    adb, _calls = windows
    _check(adb)
    monkeypatch.setattr(doctor_mod, "process_owner", lambda pid: (adb, "HOST", "mallory"))
    with pytest.raises(UnsafeAdbServerError):
        _check(adb)
    monkeypatch.setattr(doctor_mod, "process_owner", lambda pid: (Path("C:/other/adb.exe"), "HOST", "alice"))
    with pytest.raises(UnsafeAdbServerError):
        _check(adb)


@pytest.mark.parametrize("pids", [[0], [0, 4242], [4242, 4243]])
def test_unclear_listeners_are_refused(windows, monkeypatch, pids):
    adb, _calls = windows
    monkeypatch.setattr(doctor_mod, "listener_pids", lambda port: pids)
    with pytest.raises(UnsafeAdbServerError):
        _check(adb)


def test_no_listener_needs_no_further_question(windows, monkeypatch):
    adb, calls = windows
    monkeypatch.setattr(doctor_mod, "listener_pids", lambda port: [])
    _check(adb)
    assert calls == []


def test_without_a_direct_answer_netstat_is_used(windows, monkeypatch):
    adb, calls = windows
    monkeypatch.setattr(doctor_mod, "listener_pids", lambda port: None)
    _check(adb)
    assert calls[0] == ["netstat", "-ano"]
