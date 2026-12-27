"""`adapt upgrade`: install a new ADAPT build into uv's tool folder without leaving it broken.

Why it works this way (Windows, found by testing a scratch `uv tool install`):

- A running `adapt` keeps three files open: the `adapt.exe` shim in uv's bin folder (the base
  Python reads it as a zip, so it can be neither renamed nor replaced), the tool environment's
  `Scripts\\python.exe` launcher, and the environment folder itself (it cannot be renamed).
- `uv tool install --force` deletes the environment first and then fails on those files ("failed
  to remove directory ...\\Scripts: Access is denied"), leaving a shim with no package behind.
- `adapt upgrade` is itself one of those processes when started through the shim.

So the upgrade refuses while other ADAPT processes run (or stops exactly those with
`--stop-servers`), and when it runs from the install it replaces, it hands the work to a helper:
a copy of this file run by the base Python (outside the tool folder) with `-I`, which imports only
the standard library. The helper waits until this command has exited, then moves the shim aside
first, so no other program can start ADAPT halfway through, and then the whole environment (an
atomic rename). Commands that are just finishing get a few seconds; if a file is still held after
that, everything goes back and nothing has changed. It then runs `uv tool install`, checks the new
install and either deletes the old one or moves it back.

On Linux and macOS open files do not block a rename or delete, so the same steps run in the
foreground. Running servers are still refused by default: they would keep running old code.

This module must import only the standard library at module level: the helper runs a copy of it.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

PACKAGE = "adapt-adb"
DIST = "adapt_adb"
COMMAND = "adapt"
DEFAULT_REPOSITORY = "https://github.com/primary-null/ADAPT"
UV_INSTALL_DOCS = "https://docs.astral.sh/uv/getting-started/installation/"
BACKUP_PREFIX = ".adapt-upgrade-backup-"
RELEASES_DIR = "adapt-releases"
CHECKSUMS_FILE = "SHA256SUMS.txt"
MAX_CHECKSUMS_BYTES = 64 * 1024
MAX_WHEEL_BYTES = 100 * 1024 * 1024
DOWNLOAD_TIMEOUT_S = 60

UV_QUERY_TIMEOUT_S = 20
PROCESS_LIST_TIMEOUT_S = 30
INSTALL_TIMEOUT_S = 900
VERIFY_TIMEOUT_S = 60
OWN_EXIT_TIMEOUT_S = 60
STOP_TIMEOUT_S = 15
KILL_TIMEOUT_S = 5
IN_USE_TIMEOUT_S = 20  # other sessions' short commands finish within this time
PARKED_SUFFIX = ".adapt-old"

EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2
_VERSION_RE = re.compile(r"^\d+(\.\d+){1,3}((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?$")
_PYTHON_NAME_RE = re.compile(r"^pythonw?(\d+(\.\d+)*)?(\.exe)?$", re.IGNORECASE)

Runner = Callable[..., subprocess.CompletedProcess]
Emit = Callable[[str], None]


# --- data -----------------------------------------------------------------------------------


@dataclass
class Proc:
    pid: int
    ppid: int
    name: str
    exe: str | None
    argv: list[str]


@dataclass
class Server:
    """One running ADAPT process tree started by some other program."""
    pid: int
    pids: list[int]
    command: str
    started_by: list[str] = field(default_factory=list)


@dataclass
class Install:
    tool_dir: str
    bin_dir: str
    env_dir: str
    exists: bool
    shims: list[str]
    python: str
    version: str | None = None
    build: dict[str, Any] | None = None
    requirement: dict[str, Any] | None = None
    spec: str | None = None
    source: dict[str, Any] | None = None


# --- small helpers --------------------------------------------------------------------------


def _norm(path: str | os.PathLike[str] | None) -> str:
    if not path:
        return ""
    text = os.path.normpath(str(path))
    return os.path.normcase(text)


def _under(path: str, folder: str) -> bool:
    path, folder = _norm(path), _norm(folder)
    return bool(path and folder) and (path == folder or path.startswith(folder.rstrip("\\/") + os.sep))


def _quote(arg: str) -> str:
    return f'"{arg}"' if (not arg or any(c in arg for c in ' \t"&|<>^;')) else arg


def render_command(argv: list[str]) -> str:
    return " ".join(_quote(a) for a in argv)


def split_command_line(text: str) -> list[str]:
    """Split a Windows command line well enough to read its program and first arguments."""
    return [m.group(1) if m.group(1) is not None else m.group(2) for m in re.finditer(r'"([^"]*)"|(\S+)', text or "")]


def _uv_env(tool_dir: str, bin_dir: str) -> dict[str, str]:
    env = dict(os.environ)
    env["UV_TOOL_DIR"], env["UV_TOOL_BIN_DIR"] = tool_dir, bin_dir
    return env


# --- finding uv and the install -------------------------------------------------------------


def find_uv(which: Callable[[str], str | None] = shutil.which) -> str | None:
    return which("uv")


def uv_tool_dirs(uv: str, run: Runner = subprocess.run) -> tuple[str, str] | None:
    """uv's own answer (it applies UV_TOOL_DIR, UV_TOOL_BIN_DIR, XDG and config files)."""
    found = []
    for extra in ([], ["--bin"]):
        try:
            proc = run([uv, "tool", "dir", *extra], capture_output=True, text=True, timeout=UV_QUERY_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        found.append(proc.stdout.strip().splitlines()[-1].strip())
    return found[0], found[1]


def _read_toml(path: Path) -> dict[str, Any] | None:
    try:
        import tomllib
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _site_packages(env_dir: Path) -> list[Path]:
    return [p for p in [env_dir / "Lib" / "site-packages", *sorted(env_dir.glob("lib/python*/site-packages"))] if p.is_dir()]


def _literal_assignments(text: str) -> dict[str, Any]:
    values: dict[str, Any] = {}
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return values
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                values[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                continue
    return values


def requirement_spec(req: dict[str, Any], extras: list[str] | None = None) -> str | None:
    """A uv requirement string for a receipt entry (`directory`, `path`, `url`, `git` or `specifier`)."""
    extras = list(req.get("extras") or []) if extras is None else extras
    name = PACKAGE + (f"[{','.join(extras)}]" if extras else "")
    for key in ("directory", "path", "editable"):
        if req.get(key):
            try:
                return f"{name} @ {Path(str(req[key])).as_uri()}"
            except ValueError:  # a relative path: uv accepts it as written
                return f"{name} @ {req[key]}"
    if req.get("url"):
        return f"{name} @ {req['url']}"
    if req.get("git"):
        git = str(req["git"])
        return f"{name} @ {git if git.startswith('git+') else 'git+' + git}"
    return name + str(req.get("specifier") or "")


def describe_source(req: dict[str, Any] | None, direct_url: dict[str, Any] | None) -> dict[str, Any] | None:
    """Where the installed package came from, from uv's receipt and PEP 610 `direct_url.json`."""
    if req:
        for key, kind in (("directory", "directory"), ("editable", "directory"), ("path", "file"),
                          ("url", "url"), ("git", "git")):
            if req.get(key):
                return {"kind": kind, "value": str(req[key])}
        if req.get("specifier"):
            return {"kind": "index", "value": PACKAGE + str(req["specifier"])}
    if direct_url and direct_url.get("url"):
        url = str(direct_url["url"])
        if url.startswith("file:"):
            path = unquote(urlparse(url).path)
            if re.match(r"^/[A-Za-z]:", path):
                path = path[1:]
            return {"kind": "directory" if "dir_info" in direct_url else "file", "value": path}
        return {"kind": "git" if "vcs_info" in direct_url else "url", "value": url}
    return {"kind": "index", "value": PACKAGE} if req is not None else None


def read_install(tool_dir: str, bin_dir: str) -> Install:
    env_dir = Path(tool_dir) / PACKAGE
    windows = os.name == "nt"
    python = env_dir / ("Scripts/python.exe" if windows else "bin/python")
    receipt = _read_toml(env_dir / "uv-receipt.toml") or {}
    tool = receipt.get("tool") or {}
    shims = [str(e["install-path"]) for e in tool.get("entrypoints") or [] if isinstance(e, dict) and e.get("install-path")]
    if not shims:
        shims = [str(Path(bin_dir) / (COMMAND + (".exe" if windows else "")))]
    req = next((r for r in tool.get("requirements") or [] if isinstance(r, dict) and r.get("name") == PACKAGE), None)
    install = Install(tool_dir=tool_dir, bin_dir=bin_dir, env_dir=str(env_dir), exists=env_dir.is_dir(),
                      shims=shims, python=str(python), requirement=req)
    direct_url = None
    for site in _site_packages(env_dir):
        for info in sorted(site.glob(f"{DIST}-*.dist-info")):
            for line in (info / "METADATA").read_text(encoding="utf-8", errors="replace").splitlines() if (info / "METADATA").is_file() else []:
                if line.startswith("Version:"):
                    install.version = line.split(":", 1)[1].strip()
                    break
            try:
                direct_url = json.loads((info / "direct_url.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                direct_url = None
        build_file = site / DIST / "_build_info.py"
        if build_file.is_file():
            values = _literal_assignments(build_file.read_text(encoding="utf-8", errors="replace"))
            install.build = {k.lower(): values.get(k) for k in ("RELEASE", "COMMIT", "DIRTY", "BUILD_DATE", "SOURCE")}
    install.source = describe_source(req, direct_url)
    if req is not None:
        install.spec = requirement_spec(req)
    return install


def describe_installed(install: Install) -> str:
    if not install.exists:
        return "not installed"
    text = f"adapt {install.version or 'unknown version'}"
    build = install.build or {}
    if build and not build.get("release"):
        bits = ["dev", f"commit {str(build['commit'])[:7]}" if build.get("commit") else "commit unknown"]
        if build.get("dirty"):
            bits.append("dirty")
        text += f" ({', '.join(bits)})"
    if install.source:
        text += f", from {install.source['kind']} {install.source['value']}"
    return text


# --- processes ------------------------------------------------------------------------------


def _list_windows(run: Runner) -> list[Proc] | None:
    script = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; Get-CimInstance Win32_Process -ErrorAction Stop | "
              "Select-Object ProcessId,ParentProcessId,Name,ExecutablePath,CommandLine | ConvertTo-Json -Compress")
    try:
        proc = run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                   capture_output=True, text=True, encoding="utf-8", errors="replace",
                   timeout=PROCESS_LIST_TIMEOUT_S, check=False)
        data = json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return None
    procs = []
    for row in data:
        try:
            procs.append(Proc(int(row["ProcessId"]), int(row.get("ParentProcessId") or 0), str(row.get("Name") or ""),
                              row.get("ExecutablePath") or None, split_command_line(row.get("CommandLine") or "")))
        except (KeyError, TypeError, ValueError):
            continue
    return procs


def _list_proc_fs(root: Path = Path("/proc")) -> list[Proc] | None:
    procs = []
    try:
        entries = [p for p in root.iterdir() if p.name.isdigit()]
    except OSError:
        return None
    for entry in entries:
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            name = stat[stat.index("(") + 1:stat.rindex(")")]
            ppid = int(stat[stat.rindex(")") + 2:].split()[1])
            argv = [a for a in (entry / "cmdline").read_bytes().decode("utf-8", "replace").split("\0") if a]
        except (OSError, ValueError, IndexError):
            continue
        try:
            exe = os.readlink(entry / "exe")
        except OSError:
            exe = None
        procs.append(Proc(int(entry.name), ppid, name, exe, argv))
    return procs


def _list_ps(run: Runner) -> list[Proc] | None:
    import shlex
    try:
        proc = run(["ps", "-axo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=PROCESS_LIST_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    procs = []
    for line in proc.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            argv = shlex.split(parts[2]) if len(parts) > 2 else []
        except ValueError:
            argv = parts[2].split() if len(parts) > 2 else []
        try:
            procs.append(Proc(int(parts[0]), int(parts[1]), Path(argv[0]).name if argv else "", None, argv))
        except ValueError:
            continue
    return procs


def list_processes(run: Runner = subprocess.run) -> list[Proc] | None:
    """Every process with its parent, program and arguments, or None if they cannot be read."""
    if os.name == "nt":
        return _list_windows(run)
    if Path("/proc/self/stat").exists():
        return _list_proc_fs()
    return _list_ps(run)


def _script_arg(argv: list[str]) -> str | None:
    """The script a Python command line runs: the first argument that is not an interpreter option."""
    skip_next = False
    for arg in argv[1:4]:
        if skip_next:
            skip_next = False
            continue
        if arg in {"-X", "-W"}:
            skip_next = True
            continue
        if arg.startswith("-"):
            if arg in {"-m", "-c"}:
                return None
            continue
        return arg
    return None


def is_adapt_process(proc: Proc, install: Install) -> bool:
    """True only for a process running this install: its shim, a program inside its environment, or
    a Python whose script is the shim or a script in that environment. Other programs that merely
    mention the folder (an editor, a shell, `uv`) never match."""
    shims = {_norm(s) for s in install.shims}
    for program in (proc.exe, proc.argv[0] if proc.argv else None):
        if program and (_norm(program) in shims or _under(program, install.env_dir)):
            return True
    if _PYTHON_NAME_RE.match(proc.name or "") or (proc.argv and _PYTHON_NAME_RE.match(Path(proc.argv[0]).name)):
        script = _script_arg(proc.argv)
        if script and (_norm(script) in shims or _under(script, install.env_dir)):
            return True
    return False


def own_chain(procs: list[Proc], pid: int | None = None) -> list[int]:
    """This process and its ancestors (to the first missing parent), nearest first."""
    by_pid = {p.pid: p for p in procs}
    chain, seen, current = [], set(), os.getpid() if pid is None else pid
    while current and current not in seen:
        seen.add(current)
        chain.append(current)
        parent = by_pid.get(current)
        if parent is None:
            break
        current = parent.ppid
    return chain


def _descendants(procs: list[Proc], pid: int) -> set[int]:
    children: dict[int, list[int]] = {}
    for p in procs:
        children.setdefault(p.ppid, []).append(p.pid)
    found, stack = set(), [pid]
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in found:
                found.add(child)
                stack.append(child)
    return found


def _command_text(proc: Proc, install: Install) -> str:
    argv = proc.argv
    shims = {_norm(s) for s in install.shims}
    if argv and (_norm(argv[0]) in shims or _under(argv[0], install.env_dir)) and not _PYTHON_NAME_RE.match(Path(argv[0]).name):
        return " ".join([COMMAND, *argv[1:]])
    script = _script_arg(argv)
    if script and script in argv:
        return " ".join([COMMAND, *argv[argv.index(script) + 1:]])
    return " ".join(argv) or proc.name


def find_servers(procs: list[Proc], install: Install, self_pid: int | None = None) -> tuple[list[Server], list[int]]:
    """(servers to report, matching pids in this command's own chain).

    A server is a tree of matching processes whose top process was started by something else (an AI
    client, a terminal). This process, its ancestors and its children are never servers.
    """
    me = os.getpid() if self_pid is None else self_pid
    chain = own_chain(procs, me)
    excluded = set(chain) | _descendants(procs, me)
    by_pid = {p.pid: p for p in procs}
    matched = {p.pid for p in procs if p.pid not in excluded and is_adapt_process(p, install)}
    own = [pid for pid in chain if pid in by_pid and is_adapt_process(by_pid[pid], install)]
    if me not in own and _under(sys.prefix, install.env_dir):
        own.insert(0, me)
    groups: dict[int, list[int]] = {}
    for pid in matched:
        root = pid
        while by_pid[root].ppid in matched and by_pid[root].ppid != root:
            root = by_pid[root].ppid
        groups.setdefault(root, []).append(pid)
    servers = []
    for root, pids in sorted(groups.items()):
        ancestors, current = [], by_pid[root].ppid
        while current in by_pid and len(ancestors) < 2:
            parent = by_pid[current]
            ancestors.append(f"{parent.name or 'unknown'} (pid {parent.pid})")
            current = parent.ppid
        depth = {pid: _depth(by_pid, pid, root) for pid in pids}
        servers.append(Server(pid=root, pids=sorted(pids, key=lambda p: -depth[p]),
                              command=_command_text(by_pid[root], install),
                              started_by=ancestors or [f"process {by_pid[root].ppid} (exited)"]))
    return servers, own


def _depth(by_pid: dict[int, Proc], pid: int, root: int) -> int:
    depth = 0
    while pid != root and pid in by_pid and depth < 64:
        pid, depth = by_pid[pid].ppid, depth + 1
    return depth


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000 | 0x00100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_for_exit(pids: list[int], timeout: float, alive: Callable[[int], bool] = pid_alive,
                  sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> list[int]:
    """Wait until every pid has exited; return those still running at the deadline."""
    deadline = clock() + timeout
    remaining = [p for p in pids if alive(p)]
    while remaining and clock() < deadline:
        sleep(0.25)
        remaining = [p for p in remaining if alive(p)]
    return remaining


def stop_servers(servers: list[Server], install: Install, *, list_procs: Callable[[], list[Proc] | None],
                 kill: Callable[[int, int], None] = os.kill, alive: Callable[[int], bool] = pid_alive,
                 emit: Emit = print, timeout: float | None = None, self_pid: int | None = None) -> list[int]:
    """Stop exactly the listed ADAPT pids, children before parents. Each pid is checked again right
    before it is stopped, so a pid reused by another program is left alone. Returns pids still running."""
    fresh = list_procs()
    if fresh is None:
        emit("Could not list processes again to confirm them; nothing was stopped.")
        return [pid for s in servers for pid in s.pids]
    confirmed = {pid for s in find_servers(fresh, install, self_pid)[0] for pid in s.pids}
    targets = [pid for s in servers for pid in s.pids if pid in confirmed]
    for pid in [pid for s in servers for pid in s.pids if pid not in confirmed]:
        emit(f"pid {pid} is no longer an ADAPT process; left alone.")
    for pid in targets:
        try:
            kill(pid, signal.SIGTERM)
            emit(f"Stopped pid {pid}.")
        except ProcessLookupError:
            continue
        except OSError as exc:
            if alive(pid):
                emit(f"Could not stop pid {pid}: {exc}")
    left = wait_for_exit(targets, STOP_TIMEOUT_S if timeout is None else timeout, alive)
    if left and os.name != "nt" and hasattr(signal, "SIGKILL"):
        for pid in left:
            try:
                kill(pid, signal.SIGKILL)
            except OSError:
                continue
        left = wait_for_exit(left, KILL_TIMEOUT_S, alive)
    return left


# --- the source to install ------------------------------------------------------------------


def _repository() -> str:
    try:
        from importlib.metadata import metadata
        for entry in metadata(PACKAGE).get_all("Project-URL") or []:
            label, _, url = entry.partition(",")
            if label.strip().lower() == "repository" and url.strip().startswith("https://github.com/"):
                return url.strip().rstrip("/")
    except Exception:  # noqa: BLE001 - metadata is optional; fall back to the project's home
        pass
    return DEFAULT_REPOSITORY


def release_wheel_url(version: str, repository: str | None = None) -> str:
    repo = repository or _repository()
    return f"{repo}/releases/download/v{version}/{DIST}-{version}-py3-none-any.whl"


def _is_release_host(url: str) -> bool:
    """https on GitHub itself, or on the file hosts GitHub redirects release downloads to."""
    try:
        parts = urlparse(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and port in (None, 443) and parts.username is None
            and (host == "github.com" or host.endswith(".githubusercontent.com")))


def _download(url: str, limit: int) -> bytes:
    """Read a release file of at most `limit` bytes, refusing any redirect that leaves GitHub."""
    from urllib.request import HTTPRedirectHandler, Request, build_opener

    class StayOnGitHub(HTTPRedirectHandler):
        def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
            if not _is_release_host(newurl):
                raise OSError("the download was redirected away from GitHub")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    if not _is_release_host(url):
        raise OSError("the download address is not on GitHub")
    request = Request(url, headers={"User-Agent": "adapt-upgrade"})
    with build_opener(StayOnGitHub()).open(request, timeout=DOWNLOAD_TIMEOUT_S) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"the file is larger than {limit} bytes")
    return data


def published_sha256(listing: str, name: str) -> str | None:
    """The SHA-256 of `name` in a SHA256SUMS.txt listing, or None if it is absent or listed twice."""
    found = re.findall(rf"^([0-9a-fA-F]{{64}}) [ *]{re.escape(name)}[ \t]*\r?$", listing, re.MULTILINE)
    return found[0].lower() if len(found) == 1 else None


def fetch_release_wheel(source: dict[str, Any], download: Callable[[str, int], bytes] = _download) -> str | None:
    """Download the release wheel to `source["value"]`'s file and check it. An error message, or None.

    uv ignores a wrong `#sha256=` on a `uv tool install` address, so ADAPT checks the file itself and
    gives uv the checked copy.
    """
    wheel, url = Path(source["wheel"]), source["url"]
    sums_url = url.rsplit("/", 1)[0] + "/" + CHECKSUMS_FILE
    try:
        expected = published_sha256(download(sums_url, MAX_CHECKSUMS_BYTES).decode("utf-8"), wheel.name)
    except Exception as exc:  # noqa: BLE001 - any network or parse failure becomes a message
        return f"could not read the published checksums at {sums_url}: {exc}"
    if expected is None:
        return f"{sums_url} does not list one checksum for {wheel.name}"
    try:
        data = download(url, MAX_WHEEL_BYTES)
    except Exception as exc:  # noqa: BLE001
        return f"could not download {url}: {exc}"
    if hashlib.sha256(data).hexdigest() != expected:
        return f"the downloaded {wheel.name} does not match its published SHA-256 checksum"
    partial = wheel.with_name(f"{wheel.name}.{os.getpid()}.part")
    try:
        wheel.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(data)
        os.replace(partial, wheel)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        return f"could not save {wheel}: {exc}"
    return None


def _fetch_json(url: str) -> Any:
    from urllib.request import Request, urlopen
    request = Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "adapt-upgrade"})
    with urlopen(request, timeout=15) as response:  # noqa: S310 - fixed https GitHub API URL
        return json.loads(response.read().decode("utf-8"))


def latest_release(fetch: Callable[[str], Any] = _fetch_json, repository: str | None = None) -> tuple[str | None, str]:
    """(version, "") of the newest GitHub release with a wheel, or (None, error message).

    ADAPT is published as GitHub release assets, not on PyPI, so a bare `adapt-adb` from PyPI could be
    someone else's package: upgrades never install by name from an index.
    """
    from packaging.version import InvalidVersion, Version
    repo = repository or _repository()
    api = repo.replace("https://github.com/", "https://api.github.com/repos/") + "/releases?per_page=30"
    try:
        releases = fetch(api)
    except Exception as exc:  # noqa: BLE001 - any network or parse failure becomes a message
        return None, f"could not read the release list at {api}: {exc}"
    best: Any = None
    for release in releases if isinstance(releases, list) else []:
        if not isinstance(release, dict) or release.get("draft"):
            continue
        tag = str(release.get("tag_name") or "")
        try:
            version = Version(tag.removeprefix("v"))
        except InvalidVersion:
            continue
        wheel = f"{DIST}-{version}-py3-none-any.whl"
        has_wheel = any(isinstance(a, dict) and a.get("name") == wheel for a in release.get("assets") or [])
        if has_wheel and (best is None or version > best):
            best = version
    if best is None:
        return None, f"no release with a {DIST} wheel was found at {api}"
    return str(best), ""


def _release_source(name: str, version: str, install: Install) -> dict[str, Any]:
    # Kept beside uv's tool folder, not in a temporary one: uv's receipt and the way back name this file.
    url = release_wheel_url(version)
    wheel = Path(install.tool_dir).resolve().parent / RELEASES_DIR / url.rsplit("/", 1)[1]
    return {"spec": f"{name} @ {wheel.as_uri()}", "kind": "release", "value": version, "reinstall": True,
            "url": url, "wheel": str(wheel)}


def resolve_source(from_path: str | None, version: str | None, extras: list[str], install: Install,
                   fetch: Callable[[str], Any] = _fetch_json) -> dict[str, Any]:
    """{"spec", "kind", "value", "reinstall"} or {"error"}; a release also has its "url" and local "wheel"."""
    name = PACKAGE + (f"[{','.join(extras)}]" if extras else "")
    if from_path and version:
        return {"error": "Use --from or --version, not both."}
    if from_path:
        path = Path(from_path).expanduser()
        try:
            path = path.resolve(strict=True)
        except OSError:
            return {"error": f"--from {from_path}: no such file or folder."}
        if path.is_dir():
            project = _read_toml(path / "pyproject.toml") or {}
            if (project.get("project") or {}).get("name") != PACKAGE:
                return {"error": f"--from {path}: not an ADAPT checkout (its pyproject.toml does not name {PACKAGE})."}
            return {"spec": f"{name} @ {path.as_uri()}", "kind": "directory", "value": str(path), "reinstall": True}
        if path.suffix == ".whl" and path.name.startswith(DIST + "-"):
            return {"spec": f"{name} @ {path.as_uri()}", "kind": "file", "value": str(path), "reinstall": True}
        return {"error": f"--from {path}: give an ADAPT checkout folder or an {DIST}-*.whl file."}
    if version:
        version = version.removeprefix("v")
        if not _VERSION_RE.match(version):
            return {"error": f"--version {version}: expected a release number such as 0.1.1."}
        return _release_source(name, version, install)
    source = install.source or {}
    if source.get("kind") == "directory" and Path(source["value"]).is_dir():
        path = Path(source["value"]).resolve()
        return {"spec": f"{name} @ {path.as_uri()}", "kind": "directory", "value": str(path), "reinstall": True,
                "note": "No --from or --version: rebuilding from the folder the current install came from."}
    newest, problem = latest_release(fetch)
    if newest is None:
        return {"error": f"Could not find the latest release: {problem}. Pass --from PATH or --version X.Y.Z."}
    return {**_release_source(name, newest, install),
            "note": f"No --from or --version: installing the newest release, {newest}."}


# --- the plan -------------------------------------------------------------------------------


def install_command(uv: str, source: dict[str, Any]) -> list[str]:
    command = [uv, "tool", "install", "--force"]
    if source.get("reinstall"):
        command += ["--reinstall-package", PACKAGE]  # a folder's cached build could otherwise be reused
    return [*command, source["spec"]]


def rollback_hint(install: Install, source: dict[str, Any]) -> dict[str, Any] | None:
    """How to get the previous install back later, or None for a fresh install."""
    if not install.exists or not install.spec:
        return None
    previous = install.source or {}
    if previous.get("kind") in {"directory", "file"}:
        command = f"adapt upgrade --from {_quote(previous['value'])}"
    elif previous.get("kind") == "url" and re.search(r"/releases/download/v([^/]+)/", previous.get("value", "")):
        command = "adapt upgrade --version " + re.search(r"/releases/download/v([^/]+)/", previous["value"]).group(1)
    else:
        command = None
    hint: dict[str, Any] = {"adapt": command, "uv": f"uv tool install --force --reinstall-package {PACKAGE} {_quote(install.spec)}"}
    commit = (install.build or {}).get("commit")
    if previous.get("kind") == "directory" and source.get("kind") == "directory" and _norm(previous["value"]) == _norm(source["value"]):
        hint["note"] = ("The previous build came from the same folder; rolling back rebuilds what is there now"
                        + (f". Check out commit {str(commit)[:7]} there first." if commit else "."))
    return hint


def build_plan(*, uv: str, install: Install, source: dict[str, Any], extras: list[str], servers: list[Server],
               own_pids: list[int], handoff: bool, backup_dir: str) -> dict[str, Any]:
    verify = [[install.shims[0], "--version"],
              [install.python, "-c", "import adapt_adb, adapt_adb.cli" + (", mcp" if "mcp" in extras else "")]]
    rollback = rollback_hint(install, source)
    recovery = (rollback or {}).get("uv") or render_command(install_command(uv, source))
    return {
        "schema_version": "1",
        "package": PACKAGE,
        "uv": uv,
        "tool_dir": install.tool_dir,
        "bin_dir": install.bin_dir,
        "env_dir": install.env_dir,
        "shims": install.shims,
        "installed": {"exists": install.exists, "version": install.version, "build": install.build,
                      "source": install.source, "spec": install.spec, "summary": describe_installed(install)},
        "source": source,
        "servers": [asdict(s) for s in servers],
        "mode": "handoff" if handoff else "foreground",
        "wait_pids": own_pids if handoff else [],
        "backup_dir": backup_dir,
        "install_command": install_command(uv, source),
        "verify_commands": verify,
        "rollback": rollback,
        "recovery_command": recovery,
    }


def render_plan(plan: dict[str, Any]) -> list[str]:
    lines = ["ADAPT upgrade plan",
             f"  Installed now:  {plan['installed']['summary']}",
             f"  Tool folder:    {plan['env_dir']}",
             f"  Command:        {', '.join(plan['shims'])}",
             f"  New source:     {plan['source']['spec']}"]
    if plan["source"].get("note"):
        lines.append(f"                  ({plan['source']['note']})")
    lines.append("  Running ADAPT:  " + ("none besides this command" if not plan["servers"] else f"{len(plan['servers'])} other"))
    lines += [f"    pid {s['pid']}  {s['command']}  started by {', under '.join(s['started_by'])}" for s in plan["servers"]]
    steps = []
    if plan["source"].get("url"):
        steps.append(f"Download {plan['source']['url']} and check it against the release's {CHECKSUMS_FILE}.")
    if plan["mode"] == "handoff":
        steps.append("A helper outside the tool folder waits for this command to exit (it holds the shim open).")
    if plan["installed"]["exists"]:
        steps.append(f"Move the current install aside to {plan['backup_dir']} (changes nothing if a file stays in use).")
    steps.append(render_command(plan["install_command"]))
    steps += ["Check: " + render_command(c) for c in plan["verify_commands"]]
    if plan["installed"]["exists"]:
        steps.append("If the install or a check fails, put the previous install back; otherwise delete it.")
    lines.append("  Steps:")
    lines += [f"    {i}. {step}" for i, step in enumerate(steps, 1)]
    if plan.get("rollback") and plan["rollback"].get("adapt"):
        lines.append(f"  To go back later: {plan['rollback']['adapt']}")
    if plan.get("rollback") and plan["rollback"].get("note"):
        lines.append(f"    ({plan['rollback']['note']})")
    return lines


# --- doing it (stdlib only: the helper runs this) --------------------------------------------


def _run_quiet(argv: list[str], env: dict[str, str] | None, timeout: float, run: Runner) -> tuple[int, str]:
    try:
        proc = run(argv, capture_output=True, text=True, timeout=timeout, check=False, env=env,
                   stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f} s"
    except OSError as exc:
        return 127, str(exc)
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def _tail(text: str, lines: int = 12) -> list[str]:
    return ["    " + line for line in text.splitlines()[-lines:]]


def verify_install(plan: dict[str, Any], run: Runner) -> tuple[bool, str, list[str]]:
    env = _uv_env(plan["tool_dir"], plan["bin_dir"])
    version_line, problems = "", []
    for argv in plan["verify_commands"]:
        code, out = _run_quiet(argv, env, VERIFY_TIMEOUT_S, run)
        if code != 0:
            problems.append(f"{render_command(argv)} exited {code}")
            problems += _tail(out, 6)
        elif argv[-1] == "--version":
            version_line = out.splitlines()[-1] if out else ""
    return not problems, version_line, problems


def _when_free(action: Callable[[], Any]) -> None:
    """Run a file operation, retrying while another program briefly holds the file."""
    deadline = time.monotonic() + IN_USE_TIMEOUT_S
    while True:
        try:
            action()
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def _parked(shim: str) -> Path:
    return Path(shim + PARKED_SUFFIX)


def _park_shims(plan: dict[str, Any]) -> None:
    """Move the command aside, so nothing can start ADAPT until the upgrade is over."""
    for shim in plan["shims"]:
        if Path(shim).is_file():
            _when_free(lambda shim=shim: os.replace(shim, _parked(shim)))


def _unpark_shims(plan: dict[str, Any]) -> None:
    for shim in plan["shims"]:
        if _parked(shim).is_file():
            _when_free(lambda shim=shim: os.replace(_parked(shim), shim))


def _drop_parked(plan: dict[str, Any]) -> None:
    for shim in plan["shims"]:
        try:
            _parked(shim).unlink(missing_ok=True)
        except OSError:
            pass  # a program still has it open; the next upgrade replaces it


def _restore(plan: dict[str, Any], backup_env: Path, emit: Emit, run: Runner) -> bool:
    env_dir = Path(plan["env_dir"])
    try:
        # The new command goes first, so nothing starts the failed install while it is removed.
        for shim in plan["shims"]:
            _when_free(lambda shim=shim: Path(shim).unlink(missing_ok=True))
        if env_dir.exists():
            _when_free(lambda: shutil.rmtree(env_dir))
        _when_free(lambda: os.replace(backup_env, env_dir))
        _unpark_shims(plan)
    except OSError as exc:
        emit(f"Could not put the previous install back: {exc}")
        return False
    ok, line, problems = verify_install({**plan, "verify_commands": plan["verify_commands"][:1]}, run)
    if ok:
        emit(f"The previous install is back and works: {line}")
    else:
        emit("The previous install is back but its check failed:")
        for problem in problems:
            emit(problem)
    return ok


def execute_plan(plan: dict[str, Any], *, emit: Emit, run: Runner = subprocess.run,
                 alive: Callable[[int], bool] = pid_alive) -> dict[str, Any]:
    """Wait (handoff), move the old install aside, install, check, then clean up or restore."""
    result: dict[str, Any] = {"status": "failed", "changed": False, "previous": plan["installed"]["summary"]}
    recovery = plan["recovery_command"]
    if plan.get("wait_pids"):
        emit("Waiting for the adapt command that started this helper to exit...")
        left = wait_for_exit(plan["wait_pids"], OWN_EXIT_TIMEOUT_S, alive)
        if left:
            emit(f"Processes {left} did not exit in {OWN_EXIT_TIMEOUT_S} s. Nothing was changed.")
            result["reason"] = "own_process_still_running"
            return result
    env_dir = Path(plan["env_dir"])
    backup = Path(plan["backup_dir"])
    backup_env = backup / PACKAGE
    had_install = env_dir.is_dir()
    if had_install:
        try:
            backup.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            # Never delete it: an existing folder may hold the last working install.
            emit(f"Could not create the backup folder {backup}, so nothing was changed ({exc}).")
            result["reason"] = "backup_unavailable"
            return result
        try:
            _park_shims(plan)
            _when_free(lambda: os.replace(env_dir, backup_env))
        except OSError as exc:
            try:
                _unpark_shims(plan)
            except OSError as shim_exc:
                emit(f"Could not put the adapt command back ({shim_exc}). Rename {_parked(plan['shims'][0])} to {plan['shims'][0]}.")
            shutil.rmtree(backup, ignore_errors=True)
            emit(f"The current install is still in use, so nothing was changed ({exc}).")
            emit("Close the apps that run ADAPT (or use --stop-servers) and run adapt upgrade again.")
            result["reason"] = "install_in_use"
            return result
        emit(f"Moved the current install aside to {backup}.")
    result["changed"] = True
    emit("Running: " + render_command(plan["install_command"]))
    code, out = _run_quiet(plan["install_command"], _uv_env(plan["tool_dir"], plan["bin_dir"]), INSTALL_TIMEOUT_S, run)
    result["uv_exit_code"] = code
    ok, line, problems = (False, "", [f"uv exited {code}", *_tail(out)]) if code != 0 else verify_install(plan, run)
    if ok:
        shutil.rmtree(backup, ignore_errors=True)
        _drop_parked(plan)
        emit(f"Upgraded: {line}  (was {plan['installed']['summary']})")
        rollback = plan.get("rollback") or {}
        if rollback.get("adapt") or rollback.get("uv"):
            emit(f"To go back: {rollback.get('adapt') or rollback.get('uv')}")
            if rollback.get("note"):
                emit(f"  ({rollback['note']})")
        emit("Apps that use ADAPT's MCP server start the new version the next time they start it.")
        result.update(status="upgraded", version=line)
        return result
    emit("The new install did not pass its checks:")
    for problem in problems:
        emit(problem)
    result["problems"] = problems
    if not had_install:
        emit(f"There was no previous install to put back. To retry: {render_command(plan['install_command'])}")
        return result
    if _restore(plan, backup_env, emit, run):
        shutil.rmtree(backup, ignore_errors=True)
        result.update(status="restored")
        emit("Nothing changed in the end. Fix the problem above and run adapt upgrade again.")
        return result
    emit(f"ADAPT may not work now. The previous install is kept at {backup_env}.")
    emit(f"Recover by closing apps that run ADAPT, then running: {recovery}")
    result.update(status="broken", backup=str(backup_env))
    return result


# --- running it -----------------------------------------------------------------------------


def _running_from(install: Install) -> bool:
    return _under(sys.prefix, install.env_dir) or any(_norm(sys.argv[0]) == _norm(s) for s in install.shims)


def _base_python() -> str | None:
    base = getattr(sys, "_base_executable", None) or sys.executable
    return base if base and Path(base).is_file() else None


def spawn_helper(plan: dict[str, Any], *, popen: Callable[..., Any] = subprocess.Popen) -> tuple[int | None, str, str]:
    """Start a copy of this file under the base Python, outside the tool folder. (pid, log, error)."""
    python = _base_python()
    if python is None or _under(python, plan["env_dir"]):
        return None, "", "no Python outside the tool folder was found to run the upgrade helper"
    folder = Path(tempfile.mkdtemp(prefix="adapt-upgrade-"))
    helper, plan_file, log = folder / "adapt_upgrade_helper.py", folder / "plan.json", folder / "upgrade.log"
    shutil.copy2(Path(__file__), helper)
    plan = {**plan, "log": str(log), "result": str(folder / "result.json")}
    plan_file.write_text(json.dumps(plan, indent=2), encoding="utf-8")
    argv = [python, "-I", "-X", "utf8", str(helper), "--helper", str(plan_file)]
    base_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    for flags in (base_flags | 0x01000000, base_flags):  # CREATE_BREAKAWAY_FROM_JOB, if the job allows it
        try:
            child = popen(argv, cwd=str(folder), stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
            return child.pid, str(log), ""
        except OSError as exc:
            error = str(exc)
    return None, str(log), error


def run(*, from_path: str | None, version: str | None, extras: str, stop: bool, dry_run: bool, json_output: bool,
        echo: Callable[..., None], which: Callable[[str], str | None] = shutil.which, runner: Runner = subprocess.run,
        list_procs: Callable[[], list[Proc] | None] | None = None, kill: Callable[[int, int], None] = os.kill,
        alive: Callable[[int], bool] = pid_alive, fetch: Callable[[str], Any] = _fetch_json,
        download: Callable[[str, int], bytes] = _download, popen: Callable[..., Any] = subprocess.Popen, handoff: bool | None = None, self_pid: int | None = None) -> int:
    """`adapt upgrade`. Returns the exit code: 0 done/planned/handed off, 1 failed, 2 refused."""
    list_procs = list_procs or (lambda: list_processes(runner))
    out: list[str] = []

    def say(line: str = "") -> None:
        if json_output:
            out.append(line)
        else:
            echo(line)

    def finish(code: int, payload: dict[str, Any]) -> int:
        if json_output:
            echo(json.dumps({**payload, "messages": out}, indent=2, default=str))
        return code

    uv = find_uv(which)
    if uv is None:
        say(f"uv was not found on PATH. ADAPT upgrades itself only through uv, the tool that installs it: {UV_INSTALL_DOCS}")
        say("Install uv, open a new terminal, and run adapt upgrade again. Do not pip-install into uv's tool folder.")
        return finish(EXIT_REFUSED, {"status": "refused", "reason": "uv_missing"})
    dirs = uv_tool_dirs(uv, runner)
    if dirs is None:
        say(f"`{uv} tool dir` did not answer, so the install location is unknown. Nothing was changed.")
        return finish(EXIT_REFUSED, {"status": "refused", "reason": "uv_tool_dir_failed"})
    install = read_install(*dirs)
    wanted = [e.strip() for e in extras.split(",") if e.strip()]
    source = resolve_source(from_path, version, wanted, install, fetch)
    if "error" in source:
        say(source["error"])
        return finish(EXIT_REFUSED, {"status": "refused", "reason": "bad_source", "error": source["error"]})
    procs = list_procs()
    if procs is None:
        servers, own = [], []
        say("Could not list running processes. If ADAPT is still running, the upgrade stops before changing anything.")
    else:
        servers, own = find_servers(procs, install, self_pid)
    mine = _running_from(install)
    use_handoff = (os.name == "nt" and mine) if handoff is None else handoff
    if use_handoff and os.getpid() not in own:
        own = [os.getpid(), *([os.getppid()] if procs is None else []), *own]
    backup_dir = str(Path(install.tool_dir).parent / f"{BACKUP_PREFIX}{os.getpid()}")
    plan = build_plan(uv=uv, install=install, source=source, extras=wanted, servers=servers, own_pids=own,
                      handoff=use_handoff, backup_dir=backup_dir)
    if dry_run:
        for line in render_plan(plan):
            say(line)
        if servers:
            say("Without --stop-servers this upgrade would refuse while those processes run.")
        say("Dry run: nothing was changed.")
        return finish(EXIT_OK, {"status": "planned", "plan": plan})
    if servers and not stop:
        say(f"adapt upgrade refused: {len(servers)} ADAPT process{'es are' if len(servers) > 1 else ' is'} running from this install:")
        for s in servers:
            say(f"  pid {s.pid}  {s.command}  (started by {', under '.join(s.started_by)})")
        say("Upgrading under them fails half-way on Windows and leaves ADAPT broken. Either:")
        say("  - close those apps (or turn off their ADAPT MCP server) and run this again, or")
        say("  - run it again with --stop-servers, which stops only the processes listed above.")
        say("    Their apps show ADAPT as disconnected until they restart it, and then they get the new version.")
        return finish(EXIT_REFUSED, {"status": "refused", "reason": "servers_running", "plan": plan})
    if source.get("url"):
        # Before anything is stopped or moved, so a bad download leaves everything as it was.
        problem = fetch_release_wheel(source, download)
        if problem:
            say(f"The release was not installed: {problem}. Nothing was changed.")
            return finish(EXIT_FAILED, {"status": "failed", "reason": "release_not_verified", "error": problem, "plan": plan})
        say(f"Downloaded {Path(source['wheel']).name}; it matches its published checksum.")
    if servers:
        say("Stopping the ADAPT processes listed below, and nothing else:")
        for s in servers:
            say(f"  pid {s.pid}  {s.command}  (started by {', under '.join(s.started_by)}); pids {s.pids}")
        left = stop_servers(servers, install, list_procs=list_procs, kill=kill, alive=alive, emit=say, self_pid=self_pid)
        if left:
            say(f"These did not stop: {left}. Nothing else was changed; close their apps and run this again.")
            return finish(EXIT_FAILED, {"status": "failed", "reason": "servers_did_not_stop", "pids": left, "plan": plan})
        plan = {**build_plan(uv=uv, install=install, source=source, extras=wanted, servers=[], own_pids=own,
                             handoff=use_handoff, backup_dir=backup_dir), "stopped": plan["servers"]}
    for line in render_plan(plan):
        say(line)
    if use_handoff:
        pid, log, error = spawn_helper({**plan, "quiet": json_output}, popen=popen)
        if pid is None:
            say(f"Could not start the upgrade helper ({error}). Nothing was changed.")
            say(f"Close every app that runs ADAPT, then run: {render_command(plan['install_command'])}")
            return finish(EXIT_FAILED, {"status": "failed", "reason": "helper_failed", "plan": plan})
        say(f"The upgrade continues in helper pid {pid} once this command exits; it prints its result here")
        say(f"and to {log}. Then check with: adapt --version")
        return finish(EXIT_OK, {"status": "handed_off", "helper_pid": pid, "log": log, "plan": plan})
    result = execute_plan(plan, emit=say, run=runner, alive=alive)
    code = EXIT_OK if result["status"] == "upgraded" else EXIT_FAILED
    return finish(code, {**result, "plan": plan})


def _helper_main(plan_file: str) -> int:
    plan = json.loads(Path(plan_file).read_text(encoding="utf-8"))
    log = Path(plan.get("log") or Path(plan_file).with_name("upgrade.log"))

    def emit(line: str) -> None:
        if not plan.get("quiet"):
            try:
                print(f"adapt upgrade: {line}", flush=True)
            except OSError:
                pass  # the terminal is gone; the log still has it
        with log.open("a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + line + "\n")

    result = execute_plan(plan, emit=emit)
    if plan.get("result"):
        Path(plan["result"]).write_text(json.dumps(result, indent=2), encoding="utf-8")
    return EXIT_OK if result["status"] == "upgraded" else EXIT_FAILED


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--helper":
        sys.exit(_helper_main(sys.argv[2]))
    print("This file is ADAPT's upgrade helper; run `adapt upgrade` instead.", file=sys.stderr)
    sys.exit(EXIT_REFUSED)
