"""`adapt upgrade`: offline, with faked process lists, a faked uv and faked checks.

Nothing here runs uv, lists real processes or stops anything. Folders are temporary; paths and
process names are placeholders.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from adapt_adb import upgrade
from adapt_adb.cli import app
from adapt_adb.upgrade import Proc

EXE = ".exe" if os.name == "nt" else ""
COMMIT = "0123456789abcdef0123456789abcdef01234567"


# --- a fake uv tool folder ---------------------------------------------------------------------


def make_env(tool_dir: Path, bin_dir: Path, checkout: Path, *, version="0.1.0", marker="old") -> Path:
    env = tool_dir / upgrade.PACKAGE
    site = env / ("Lib/site-packages" if os.name == "nt" else "lib/python3.11/site-packages")
    info = site / f"adapt_adb-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.4\nName: adapt-adb\nVersion: {version}\n", encoding="utf-8")
    (info / "direct_url.json").write_text(json.dumps({"url": checkout.as_uri(), "dir_info": {}}), encoding="utf-8")
    (site / "adapt_adb").mkdir()
    (site / "adapt_adb" / "_build_info.py").write_text(
        f"RELEASE = False\nCOMMIT = {COMMIT!r}\nDIRTY = True\nBUILD_DATE = '2026-12-01T00:00:00Z'\nSOURCE = None\n",
        encoding="utf-8")
    (env / "marker.txt").write_text(marker, encoding="utf-8")
    shim = bin_dir / f"adapt{EXE}"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim.write_text(f"shim-{marker}", encoding="utf-8")
    receipt = (
        "[tool]\n"
        f'requirements = [{{ name = "adapt-adb", extras = ["mcp"], directory = "{checkout.as_posix()}" }}]\n'
        "entrypoints = [\n"
        f'    {{ name = "adapt", install-path = "{shim.as_posix()}", from = "adapt-adb" }},\n'
        "]\n")
    (env / "uv-receipt.toml").write_text(receipt, encoding="utf-8")
    return env


@pytest.fixture
def box(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text('[project]\nname = "adapt-adb"\nversion = "0.2.0"\n', encoding="utf-8")
    tool_dir, bin_dir = tmp_path / "uv" / "tools", tmp_path / "bin"
    env = make_env(tool_dir, bin_dir, checkout)
    install = upgrade.read_install(str(tool_dir), str(bin_dir))
    return type("Box", (), {"tmp": tmp_path, "checkout": checkout, "tool_dir": tool_dir, "bin_dir": bin_dir,
                            "env": env, "install": install, "shim": bin_dir / f"adapt{EXE}"})


class FakeUv:
    """Answers `uv tool dir`, `uv tool install` and the two checks, and records every call."""

    def __init__(self, box, *, install_rc=0, version_rc=0, import_rc=0):
        self.box, self.calls = box, []
        self.install_rc, self.version_rc, self.import_rc = install_rc, version_rc, import_rc

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        out = ""
        if argv[1:3] == ["tool", "dir"]:
            out = str(self.box.bin_dir if "--bin" in argv else self.box.tool_dir)
            return subprocess.CompletedProcess(argv, 0, out + "\n", "")
        if argv[1:3] == ["tool", "install"]:
            assert kwargs["env"]["UV_TOOL_DIR"] == str(self.box.tool_dir)
            assert kwargs["env"]["UV_TOOL_BIN_DIR"] == str(self.box.bin_dir)
            if self.install_rc == 0 or self.install_rc == "partial":
                make_env(self.box.tool_dir, self.box.bin_dir, self.box.checkout, version="0.2.0", marker="new")
            rc = 0 if self.install_rc == "partial" else self.install_rc
            return subprocess.CompletedProcess(argv, rc, "", "" if rc == 0 else "error: build failed")
        if argv[-1] == "--version":
            marker = self.box.shim.read_text(encoding="utf-8")
            rc = self.version_rc if marker == "shim-new" else 0
            return subprocess.CompletedProcess(argv, rc, "adapt 0.2.0 (dev, commit 0123456)\n" if marker == "shim-new"
                                               else "adapt 0.1.0\n", "" if rc == 0 else "ModuleNotFoundError")
        if "-c" in argv:
            return subprocess.CompletedProcess(argv, self.import_rc, "", "" if self.import_rc == 0 else "ImportError")
        raise AssertionError(f"unexpected command {argv}")

    def installs(self):
        return [c for c in self.calls if c[1:3] == ["tool", "install"]]


def procs_with_server(box, *, own=False):
    """A client (pid 100) running the shim (200) -> env python (201) -> base python (202)."""
    env_python = str(box.env / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    base = str(box.tmp / "base" / f"python{EXE}")
    procs = [
        Proc(1, 0, "init", None, []),
        Proc(100, 1, "AIClient.exe", "C:/apps/AIClient.exe", ["C:/apps/AIClient.exe"]),
        Proc(200, 100, f"adapt{EXE}", str(box.shim), [str(box.shim), "mcp", "--read-only"]),
        Proc(201, 200, f"python{EXE}", env_python, [env_python, str(box.shim), "mcp", "--read-only"]),
        Proc(202, 201, f"python{EXE}", base, [base, str(box.shim), "mcp", "--read-only"]),
        # Programs that only mention the folder are never ADAPT processes.
        Proc(300, 1, "Code.exe", "C:/apps/Code.exe", ["C:/apps/Code.exe", str(box.env / "uv-receipt.toml")]),
        Proc(301, 1, f"uv{EXE}", "C:/bin/uv.exe", ["C:/bin/uv.exe", "tool", "install", "--force", str(box.checkout)]),
        Proc(302, 1, "powershell.exe", "C:/ps.exe", ["C:/ps.exe", "-Command", f"Get-Item {box.shim}"]),
    ]
    if own:  # this command, started through the shim from a terminal
        procs += [Proc(400, 1, "terminal.exe", "C:/t.exe", ["C:/t.exe"]),
                  Proc(401, 400, f"adapt{EXE}", str(box.shim), [str(box.shim), "upgrade"]),
                  Proc(402, 401, f"python{EXE}", env_python, [env_python, str(box.shim), "upgrade"]),
                  Proc(403, 402, f"python{EXE}", base, [base, str(box.shim), "upgrade"])]
    return procs


def invoke(box, procs, uv, *, alive=lambda pid: False, self_pid=403, **options):
    lines, killed = [], []
    args = dict(from_path=None, version=None, extras="mcp", stop=False, dry_run=False, json_output=False)
    args.update(options)
    code = upgrade.run(**args, echo=lines.append, which=lambda name: "uv", runner=uv,
                       list_procs=lambda: procs, kill=lambda pid, sig: killed.append(pid), alive=alive,
                       fetch=lambda url: [], popen=None, handoff=False, self_pid=self_pid)
    return code, "\n".join(lines), killed


# --- reading the install -----------------------------------------------------------------------


def test_reads_version_source_build_and_shim_from_the_receipt(box):
    install = box.install
    assert install.exists and install.version == "0.1.0"
    assert install.source == {"kind": "directory", "value": box.checkout.as_posix()}
    assert install.spec == f"adapt-adb[mcp] @ {box.checkout.as_uri()}"
    assert install.build["commit"] == COMMIT and install.build["dirty"] is True
    assert [Path(s) for s in install.shims] == [box.shim]
    assert "adapt 0.1.0 (dev, commit 0123456, dirty)" in upgrade.describe_installed(install)


def test_source_falls_back_to_pep_610_direct_url():
    assert upgrade.describe_source(None, {"url": "file:///C:/src/ADAPT", "dir_info": {}}) == {
        "kind": "directory", "value": "C:/src/ADAPT"}
    assert upgrade.describe_source(None, {"url": "https://example.invalid/a.whl", "archive_info": {}})["kind"] == "url"


# --- finding running servers -------------------------------------------------------------------


def test_only_processes_running_this_install_match(box):
    procs = {p.pid: p for p in procs_with_server(box)}
    assert [pid for pid, p in procs.items() if upgrade.is_adapt_process(p, box.install)] == [200, 201, 202]


def test_a_server_is_named_with_its_command_and_the_app_that_started_it(box):
    servers, own = upgrade.find_servers(procs_with_server(box), box.install, self_pid=999)
    assert len(servers) == 1 and own == []
    server = servers[0]
    assert server.pid == 200 and server.pids == [202, 201, 200]  # children first
    assert server.command == "adapt mcp --read-only"
    assert server.started_by == ["AIClient.exe (pid 100)", "init (pid 1)"]


def test_this_command_and_its_parents_are_never_servers(box):
    servers, own = upgrade.find_servers(procs_with_server(box, own=True), box.install, self_pid=403)
    assert [s.pid for s in servers] == [200]
    assert own == [403, 402, 401]


def test_windows_process_list_is_parsed_from_cim_json(box):
    rows = [{"ProcessId": 200, "ParentProcessId": 100, "Name": "adapt.exe", "ExecutablePath": str(box.shim),
             "CommandLine": f'"{box.shim}" mcp'},
            {"ProcessId": 4, "ParentProcessId": 0, "Name": "System", "ExecutablePath": None, "CommandLine": None}]

    def run(argv, **kwargs):
        assert argv[0] == "powershell" and "Win32_Process" in argv[-1] and kwargs["timeout"] > 0
        return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")

    procs = upgrade._list_windows(run)
    assert procs[0].argv == [str(box.shim), "mcp"] and procs[1].argv == []
    assert upgrade._list_windows(lambda argv, **k: subprocess.CompletedProcess(argv, 1, "", "denied")) is None


def test_linux_proc_entries_are_parsed(tmp_path):
    entry = tmp_path / "42"
    entry.mkdir()
    (entry / "stat").write_text("42 (adapt mcp) S 7 42 42 0", encoding="utf-8")
    (entry / "cmdline").write_bytes(b"/home/user/.local/share/uv/tools/adapt-adb/bin/python\0/home/user/.local/bin/adapt\0mcp\0")
    (tmp_path / "self").mkdir()
    procs = upgrade._list_proc_fs(tmp_path)
    assert procs[0].pid == 42 and procs[0].ppid == 7 and procs[0].name == "adapt mcp"
    assert procs[0].argv[1:] == ["/home/user/.local/bin/adapt", "mcp"]


# --- the command -------------------------------------------------------------------------------


def test_no_servers_installs_checks_and_removes_the_backup(box):
    uv = FakeUv(box)
    code, out, killed = invoke(box, [Proc(1, 0, "init", None, [])], uv)
    assert code == 0, out
    assert uv.installs() == [["uv", "tool", "install", "--force", "--reinstall-package", "adapt-adb",
                              f"adapt-adb[mcp] @ {box.checkout.resolve().as_uri()}"]]
    assert "Upgraded: adapt 0.2.0 (dev, commit 0123456)" in out and "was adapt 0.1.0" in out
    assert "To go back: adapt upgrade --from" in out
    assert (box.env / "marker.txt").read_text() == "new" and killed == []
    assert not list(box.tool_dir.parent.glob(upgrade.BACKUP_PREFIX + "*"))


def test_running_servers_refuse_and_name_them_without_changing_anything(box):
    uv = FakeUv(box)
    code, out, killed = invoke(box, procs_with_server(box), uv)
    assert code == 2
    assert "pid 200  adapt mcp --read-only  (started by AIClient.exe (pid 100)" in out
    assert "--stop-servers" in out and "close those apps" in out
    assert uv.installs() == [] and killed == []
    assert (box.env / "marker.txt").read_text() == "old" and box.shim.read_text() == "shim-old"


def test_stop_servers_stops_only_the_adapt_pids_it_found(box):
    uv = FakeUv(box)
    code, out, killed = invoke(box, procs_with_server(box, own=True), uv, stop=True)
    assert code == 0, out
    assert killed == [202, 201, 200]  # never the client (100), never this command (401-403), never others
    assert len(uv.installs()) == 1 and (box.env / "marker.txt").read_text() == "new"


def test_a_pid_that_stopped_being_adapt_is_left_alone(box):
    first = procs_with_server(box)
    servers, _ = upgrade.find_servers(first, box.install, self_pid=999)
    reused = [p for p in first if p.pid not in (201, 202)] + [Proc(202, 1, "notepad.exe", "C:/n.exe", ["C:/n.exe"])]
    killed, said = [], []
    left = upgrade.stop_servers(servers, box.install, list_procs=lambda: reused, kill=lambda pid, sig: killed.append(pid),
                                alive=lambda pid: False, emit=said.append, self_pid=999)
    assert killed == [200] and left == []
    assert any("pid 202 is no longer an ADAPT process" in line for line in said)


def test_servers_that_do_not_stop_leave_the_install_alone(box, monkeypatch):
    monkeypatch.setattr(upgrade, "STOP_TIMEOUT_S", 0)
    monkeypatch.setattr(upgrade, "KILL_TIMEOUT_S", 0)
    uv = FakeUv(box)
    code, out, killed = invoke(box, procs_with_server(box), uv, stop=True, alive=lambda pid: pid == 200)
    assert code == 1 and "did not stop" in out
    assert uv.installs() == [] and (box.env / "marker.txt").read_text() == "old"


@pytest.mark.parametrize("failure", [{"version_rc": 1}, {"import_rc": 1}, {"install_rc": 2}, {"install_rc": "partial", "version_rc": 1}])
def test_a_failed_install_or_check_puts_the_previous_install_back(box, failure):
    uv = FakeUv(box, **failure)
    code, out, _ = invoke(box, [Proc(1, 0, "init", None, [])], uv)
    assert code == 1
    assert "did not pass its checks" in out and "The previous install is back and works: adapt 0.1.0" in out
    assert (box.env / "marker.txt").read_text() == "old" and box.shim.read_text() == "shim-old"
    assert not list(box.tool_dir.parent.glob(upgrade.BACKUP_PREFIX + "*"))


def test_an_install_still_in_use_changes_nothing(box, monkeypatch):
    monkeypatch.setattr(upgrade, "IN_USE_TIMEOUT_S", 0)
    def locked(src, dst):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(upgrade.os, "replace", locked)
    uv = FakeUv(box)
    code, out, _ = invoke(box, [Proc(1, 0, "init", None, [])], uv)
    assert code == 1 and "still in use, so nothing was changed" in out
    assert uv.installs() == [] and (box.env / "marker.txt").read_text() == "old"
    assert not list(box.tool_dir.parent.glob(upgrade.BACKUP_PREFIX + "*"))


def test_dry_run_prints_the_plan_and_changes_nothing(box):
    uv = FakeUv(box)
    code, out, killed = invoke(box, procs_with_server(box), uv, dry_run=True, stop=True)
    assert code == 0 and "Dry run: nothing was changed." in out
    assert "pid 200  adapt mcp --read-only" in out and "uv tool install --force" in out
    assert uv.installs() == [] and killed == [] and (box.env / "marker.txt").read_text() == "old"


def test_dry_run_json_is_one_document(box):
    uv = FakeUv(box)
    code, out, _ = invoke(box, procs_with_server(box), uv, dry_run=True, json_output=True)
    data = json.loads(out)
    assert code == 0 and data["status"] == "planned"
    assert data["plan"]["servers"][0]["pid"] == 200 and data["plan"]["installed"]["version"] == "0.1.0"


def test_missing_uv_explains_how_to_get_it(box):
    lines = []
    code = upgrade.run(from_path=None, version=None, extras="mcp", stop=False, dry_run=False, json_output=False,
                       echo=lines.append, which=lambda name: None)
    assert code == 2 and upgrade.UV_INSTALL_DOCS in "\n".join(lines) and "pip" in "\n".join(lines)


# --- handing off to the helper (Windows, running from the install it replaces) ----------------


def test_handoff_starts_the_helper_outside_the_tool_folder_and_exits(box, monkeypatch):
    started = {}

    class Child:
        pid = 4242

    def popen(argv, **kwargs):
        started.update(argv=argv, kwargs=kwargs)
        return Child()

    lines = []
    uv = FakeUv(box)
    code = upgrade.run(from_path=None, version=None, extras="mcp", stop=False, dry_run=False, json_output=False,
                       echo=lines.append, which=lambda name: "uv", runner=uv,
                       list_procs=lambda: [Proc(1, 0, "init", None, [])],
                       popen=popen, handoff=True)
    out = "\n".join(lines)
    assert code == 0 and "helper pid 4242" in out and uv.installs() == []
    argv = started["argv"]
    assert argv[1:4] == ["-I", "-X", "utf8"] and argv[-2] == "--helper"
    assert not upgrade._under(argv[0], str(box.env)) and Path(argv[4]).name == "adapt_upgrade_helper.py"
    plan = json.loads(Path(argv[-1]).read_text(encoding="utf-8"))
    assert os.getpid() in plan["wait_pids"] and plan["mode"] == "handoff"
    assert (box.env / "marker.txt").read_text() == "old"


def test_the_helper_waits_and_changes_nothing_if_this_command_never_exits(box, monkeypatch):
    monkeypatch.setattr(upgrade, "OWN_EXIT_TIMEOUT_S", 0)
    source = upgrade.resolve_source(str(box.checkout), None, ["mcp"], box.install)
    plan = upgrade.build_plan(uv="uv", install=box.install, source=source, extras=["mcp"], servers=[],
                              own_pids=[123], handoff=True, backup_dir=str(box.tmp / "backup"))
    said = []
    result = upgrade.execute_plan(plan, emit=said.append, run=FakeUv(box), alive=lambda pid: True)
    assert result["status"] == "failed" and result["changed"] is False
    assert (box.env / "marker.txt").read_text() == "old"


def test_the_helper_file_runs_with_only_the_standard_library(tmp_path):
    tree = ast.parse(Path(upgrade.__file__).read_text(encoding="utf-8"))
    top = {alias.name.split(".")[0] for node in tree.body if isinstance(node, ast.Import) for alias in node.names}
    top |= {node.module.split(".")[0] for node in tree.body if isinstance(node, ast.ImportFrom) and node.module}
    assert top <= set(sys.stdlib_module_names) | {"__future__"}
    copy = tmp_path / "adapt_upgrade_helper.py"
    copy.write_text(Path(upgrade.__file__).read_text(encoding="utf-8"), encoding="utf-8")
    proc = subprocess.run([sys.executable, "-I", str(copy)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2 and "adapt upgrade" in proc.stderr


# --- choosing the source -----------------------------------------------------------------------


def test_from_a_folder_must_be_an_adapt_checkout(box, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "pyproject.toml").write_text('[project]\nname = "something-else"\n', encoding="utf-8")
    assert "not an ADAPT checkout" in upgrade.resolve_source(str(other), None, ["mcp"], box.install)["error"]
    assert "no such" in upgrade.resolve_source(str(tmp_path / "missing"), None, ["mcp"], box.install)["error"]
    wheel = tmp_path / "adapt_adb-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"")
    assert upgrade.resolve_source(str(wheel), None, [], box.install)["spec"] == f"adapt-adb @ {wheel.resolve().as_uri()}"


def test_a_version_installs_the_github_release_wheel_never_a_package_index_name(box):
    source = upgrade.resolve_source(None, "v0.2.0", ["mcp"], box.install)
    assert source["url"] == ("https://github.com/primary-null/ADAPT/releases/download/"
                             "v0.2.0/adapt_adb-0.2.0-py3-none-any.whl")
    wheel = box.tool_dir.resolve().parent / "adapt-releases" / "adapt_adb-0.2.0-py3-none-any.whl"
    assert source["wheel"] == str(wheel) and source["spec"] == f"adapt-adb[mcp] @ {wheel.as_uri()}"
    assert "expected a release number" in upgrade.resolve_source(None, "latest; rm", ["mcp"], box.install)["error"]
    assert "not both" in upgrade.resolve_source(str(box.checkout), "0.2.0", ["mcp"], box.install)["error"]


def test_no_option_rebuilds_from_the_install_folder_or_takes_the_newest_release(box):
    source = upgrade.resolve_source(None, None, ["mcp"], box.install)
    assert source["kind"] == "directory" and "rebuilding from the folder" in source["note"]
    box.install.source = {"kind": "url", "value": "https://example.invalid/x.whl"}
    releases = [
        {"tag_name": "v0.3.0", "draft": True, "assets": [{"name": "adapt_adb-0.3.0-py3-none-any.whl", "browser_download_url": "u3"}]},
        {"tag_name": "v0.2.1", "assets": [{"name": "adapt_adb-0.2.1-py3-none-any.whl", "browser_download_url": "u21"}]},
        {"tag_name": "v0.2.2", "assets": [{"name": "adapt_adb-0.2.2.tar.gz", "browser_download_url": "src"}]},
        {"tag_name": "v0.1.1", "assets": [{"name": "adapt_adb-0.1.1-py3-none-any.whl", "browser_download_url": "u11"}]},
    ]
    source = upgrade.resolve_source(None, None, ["mcp"], box.install, fetch=lambda url: releases)
    # The address is built here; the one in the release list is never used.
    assert source["url"] == upgrade.release_wheel_url("0.2.1") and source["value"] == "0.2.1"

    def offline(url):
        raise OSError("no network")

    assert "--from PATH or --version" in upgrade.resolve_source(None, None, ["mcp"], box.install, fetch=offline)["error"]


WHEEL = b"wheel bytes"
WHEEL_NAME = "adapt_adb-0.2.0-py3-none-any.whl"
GOOD_SUMS = f"{hashlib.sha256(WHEEL).hexdigest()}  {WHEEL_NAME}\n{'0' * 64}  adapt_adb-0.2.0.tar.gz\n"


def fake_download(sums, wheel=WHEEL):
    def download(url, limit):
        answer = sums if url.endswith("/v0.2.0/SHA256SUMS.txt") else wheel
        if isinstance(answer, Exception):
            raise answer
        return answer.encode() if isinstance(answer, str) else answer
    return download


def test_a_release_is_installed_from_the_checked_copy(box):
    uv = FakeUv(box)
    code, text, _ = invoke(box, [], uv, version="0.2.0", download=fake_download(GOOD_SUMS))
    wheel = box.tool_dir.resolve().parent / "adapt-releases" / WHEEL_NAME
    assert code == 0 and "matches its published checksum" in text
    assert wheel.read_bytes() == WHEEL and [p.name for p in wheel.parent.iterdir()] == [WHEEL_NAME]
    assert uv.installs()[0][-1] == f"adapt-adb[mcp] @ {wheel.as_uri()}"


@pytest.mark.parametrize(("sums", "wheel", "reason"), [
    (GOOD_SUMS, b"other bytes", "does not match"),
    (f"{'0' * 64}  something-else.whl\n", WHEEL, "does not list one checksum"),
    (GOOD_SUMS + f"{'0' * 64}  {WHEEL_NAME}\n", WHEEL, "does not list one checksum"),
    (OSError("HTTP Error 404: Not Found"), WHEEL, "could not read the published checksums"),
    (GOOD_SUMS, OSError("reset"), "could not download"),
])
def test_an_unverified_release_changes_nothing_and_stops_no_server(box, sums, wheel, reason):
    uv = FakeUv(box)
    code, text, killed = invoke(box, procs_with_server(box), uv, version="0.2.0", stop=True,
                                download=fake_download(sums, wheel))
    assert code == 1 and reason in text and "Nothing was changed" in text
    assert killed == [] and uv.installs() == []
    assert (box.env / "marker.txt").read_text(encoding="utf-8") == "old"
    assert not (box.tool_dir.parent / "adapt-releases").exists()


def test_a_dry_run_shows_the_check_and_downloads_nothing(box):
    def download(url, limit):
        raise AssertionError("a dry run must not download")
    code, text, _ = invoke(box, [], FakeUv(box), version="0.2.0", dry_run=True, download=download)
    assert code == 0 and "SHA256SUMS.txt" in text and upgrade.release_wheel_url("0.2.0") in text


@pytest.mark.parametrize(("url", "ok"), [
    ("https://github.com/primary-null/ADAPT/releases/download/v1/x.whl", True),
    ("https://release-assets.githubusercontent.com/x", True),
    ("http://github.com/x", False),
    ("https://github.com.example.invalid/x", False),
    ("https://evilgithubusercontent.com/x", False),
    ("https://github.com@example.invalid/x", False),
    ("https://github.com:8443/x", False),
    ("https://github.com:bad/x", False),
    ("file:///etc/passwd", False),
])
def test_downloads_stay_on_github(url, ok):
    assert upgrade._is_release_host(url) is ok


def test_rollback_from_the_same_folder_says_to_check_out_the_old_commit(box):
    source = upgrade.resolve_source(str(box.checkout), None, ["mcp"], box.install)
    hint = upgrade.rollback_hint(box.install, source)
    assert hint["adapt"].startswith("adapt upgrade --from ") and "uv tool install --force" in hint["uv"]
    assert "0123456" in hint["note"]


# --- the CLI entry -----------------------------------------------------------------------------


def test_the_cli_passes_its_options_through(monkeypatch):
    seen = {}

    def fake_run(**kwargs):
        seen.update(kwargs)
        kwargs["echo"]("planned")
        return 0

    monkeypatch.setattr(upgrade, "run", fake_run)
    result = CliRunner().invoke(app, ["--no-banner", "--no-tips", "upgrade", "--from", "PATH", "--stop-servers",
                                      "--dry-run", "--extras", ""])
    assert result.exit_code == 0 and "planned" in result.stdout
    assert seen["from_path"] == "PATH" and seen["stop"] is True and seen["dry_run"] is True and seen["extras"] == ""
    result = CliRunner().invoke(app, ["--no-banner", "--no-tips", "upgrade", "--version", "0.2.0", "--json"])
    assert seen["version"] == "0.2.0" and seen["json_output"] is True


def test_an_existing_backup_folder_is_never_deleted(box):
    backup = box.tool_dir.parent / f"{upgrade.BACKUP_PREFIX}{os.getpid()}"
    (backup / "adapt-adb").mkdir(parents=True)
    uv = FakeUv(box)
    code, out, _ = invoke(box, [], uv)
    assert code == 1 and "nothing was changed" in out
    assert (backup / "adapt-adb").is_dir() and box.env.is_dir() and not uv.installs()


@pytest.mark.parametrize("held", ["shim", "env"])
def test_a_file_that_stays_in_use_puts_everything_back(box, monkeypatch, held):
    real, target = upgrade.os.replace, Path(getattr(box, held))

    def replace(src, dst):
        if Path(src) == target:
            raise PermissionError(32, "in use")
        real(src, dst)

    monkeypatch.setattr(upgrade, "IN_USE_TIMEOUT_S", 0)
    monkeypatch.setattr(upgrade.os, "replace", replace)
    uv = FakeUv(box)
    code, out, _ = invoke(box, [], uv)
    assert code == 1 and "nothing was changed" in out and not uv.installs()
    assert box.shim.read_text() == "shim-old" and (box.env / "marker.txt").read_text() == "old"
    assert [p.name for p in box.bin_dir.iterdir()] == [box.shim.name]


def test_a_command_that_is_just_finishing_does_not_stop_the_upgrade(box, monkeypatch):
    real, busy = upgrade.os.replace, [2]

    def replace(src, dst):
        if busy[0]:
            busy[0] -= 1
            raise PermissionError(32, "in use")
        real(src, dst)

    monkeypatch.setattr(upgrade.os, "replace", replace)
    monkeypatch.setattr(upgrade.time, "sleep", lambda seconds: None)
    code, out, _ = invoke(box, [], FakeUv(box))
    assert code == 0 and "Upgraded" in out and box.shim.read_text() == "shim-new"
    assert [p.name for p in box.bin_dir.iterdir()] == [box.shim.name]


def test_nothing_can_start_adapt_while_it_is_being_replaced(box):
    class Watching(FakeUv):
        def __call__(self, argv, **kwargs):
            if argv[1:3] == ["tool", "install"]:
                assert not self.box.shim.exists() and not self.box.env.exists()
            return super().__call__(argv, **kwargs)

    code, out, _ = invoke(box, [], Watching(box))
    assert code == 0, out
