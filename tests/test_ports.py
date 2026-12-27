"""Port links: only ADAPT's own are closed (offline)."""

import json
import subprocess

import pytest
from typer.testing import CliRunner

from adapt_adb import cli_input, cli_ports, ports, safety
from adapt_adb.cli import app

PHONE = "SERIAL9"


class Links:
    """A phone's links, answering the same commands adb does."""

    def __init__(self):
        self.rows, self.commands, self.refuse = [], [], ""

    def __call__(self, args, timeout=10):
        safety.validate_adb_args(args)
        self.commands.append(args)
        direction, rest = args[2], args[3:]
        if rest == ["--list"]:
            shown = [r for r in self.rows if r[0] == direction]
            return subprocess.CompletedProcess(args, 0, "".join(f"{PHONE if direction == 'forward' else 'host-9'} {a} {b}\n" for _, a, b in shown), "")
        if rest[0] == self.refuse:
            return subprocess.CompletedProcess(args, 1, "", "refused")
        if rest[0] == "--no-rebind":
            self.rows.append((direction, rest[1], rest[2]))
        elif rest[0] == "--remove":
            self.rows = [r for r in self.rows if r[:2] != (direction, rest[1])]
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture
def phone(monkeypatch, tmp_path):
    links = Links()
    monkeypatch.setattr(ports.metrics, "state_root", lambda: tmp_path)
    monkeypatch.setattr(cli_ports, "resolve_adb", lambda: "adb")
    monkeypatch.setattr(cli_ports, "preflight_adb_server", lambda *a: None)
    monkeypatch.setattr(cli_input, "grouped_devices", lambda *a, **k: [{"device": PHONE, "state": "device"}])
    monkeypatch.setattr(cli_input, "_run", lambda adb, args, timeout=10: links(args))
    return links


def run(*args, code=0):
    result = CliRunner().invoke(app, ["ports", args[0], "-s", PHONE, *args[1:], "--json"])
    assert result.exit_code == code, result.output
    return json.loads(result.stdout)


def test_close_removes_what_adapt_opened_and_nothing_else(phone):
    phone.rows = [("forward", "tcp:5000", "tcp:5000"), ("reverse", "tcp:9000", "localabstract:other")]
    assert run("open", "reverse", "8081")["opened"] and run("open", "forward", "9222", "9333")["opened"]
    assert [r["by_adapt"] for r in run("list")["links"]] == [False, True, False, True]
    assert len(run("close")["closed"]) == 2
    assert phone.rows == [("forward", "tcp:5000", "tcp:5000"), ("reverse", "tcp:9000", "localabstract:other")]
    assert run("close")["closed"] == [] and ports.recorded() == []


def test_a_linked_port_is_never_taken_over(phone):
    phone.rows = [("reverse", "tcp:8081", "tcp:9999")]
    assert "already linked" in run("open", "reverse", "8081", code=1)["message"]
    phone.rows = [("reverse", "tcp:8081", "tcp:8081")]
    assert run("open", "reverse", "8081") ["by_adapt"] is False
    run("close")
    assert phone.rows == [("reverse", "tcp:8081", "tcp:8081")]


def test_a_link_changed_by_another_program_is_left_alone(phone):
    run("open", "reverse", "8081")
    phone.rows = [("reverse", "tcp:8081", "tcp:9999")]
    result = run("close")
    assert result["closed"] == [] and len(result["already_gone"]) == 1 and len(phone.rows) == 1 and ports.recorded() == []


def test_one_port_and_failures(phone):
    run("open", "reverse", "8081")
    run("open", "reverse", "8082")
    assert len(run("close", "--port", "8082")["closed"]) == 1 and len(phone.rows) == 1
    phone.refuse = "--remove"
    assert run("close", code=1)["failed"] and len(ports.recorded()) == 1
    phone.refuse = "--no-rebind"
    run("open", "forward", "7000", code=1)
    assert len(ports.recorded()) == 1


@pytest.mark.parametrize("args", [("sideways", "80"), ("forward", "0"), ("reverse", "65536"), ("reverse", "80", "0")])
def test_bad_input_contacts_no_phone(phone, args):
    run("open", *args, code=1)
    assert phone.commands == []


def test_a_damaged_record_closes_nothing(phone, tmp_path):
    (tmp_path / "port-links.json").write_text("{broken", encoding="utf-8")
    phone.rows = [("reverse", "tcp:8081", "tcp:8081")]
    assert run("close")["closed"] == [] and phone.rows
