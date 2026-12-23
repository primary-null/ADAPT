"""Build provenance for `adapt --version`: release, or dev with its commit and dirty flag.

`setup.py` writes `adapt_adb/_build_info.py` into the build (and into the source archive) by
calling `collect()` and `render_module()` from this file. The module is stdlib-only and imports
nothing from ADAPT, so the build can load it by path. Release builds (a clean tree at tag
`vVERSION`, or `ADAPT_BUILD_RELEASE_TAG` naming that tag) print plain `adapt VERSION`. A build
never records a folder when it runs in CI or for a release; a local dev build records its source
folder with the home folder shortened to `~`.

When no `_build_info.py` exists (an editable install or running from a checkout), the commit is
read from Git at `--version` time instead.
"""
from __future__ import annotations

import datetime as _dt
import os
import subprocess
from pathlib import Path
from typing import Any

GIT_TIMEOUT_S = 5
FIELDS = ("release", "commit", "dirty", "build_date", "source")


def _git(root: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                              timeout=GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _same_path(a: str, b: Path) -> bool:
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return False


def short_path(path: Path | str) -> str:
    """Forward slashes, and the home folder as `~`, so a dev build does not record the user name."""
    text = str(path).replace("\\", "/")
    home = str(Path.home()).replace("\\", "/")
    if home and os.path.normcase(text).startswith(os.path.normcase(home)):
        rest = text[len(home):]
        if not rest or rest.startswith("/"):
            return "~" + rest
    return text


def git_info(root: Path) -> dict[str, Any] | None:
    """Commit, dirty flag and tags at HEAD, only if `root` is itself the top of a Git checkout."""
    top = _git(root, "rev-parse", "--show-toplevel")
    if not top or not _same_path(top, root):
        return None  # not a checkout, or a source archive unpacked inside someone else's repository
    commit = _git(root, "rev-parse", "HEAD")
    if not commit:
        return None
    status = _git(root, "status", "--porcelain")
    tags = (_git(root, "tag", "--points-at", "HEAD") or "").split()
    return {"commit": commit, "dirty": bool(status) if status is not None else None, "tags": tags}


def _build_date() -> str:
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    moment = (_dt.datetime.fromtimestamp(int(epoch), _dt.timezone.utc) if epoch.isdigit()
              else _dt.datetime.now(_dt.timezone.utc))
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def collect(root: Path, version: str, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Provenance for a build from `root`, or None when `root` is not a Git checkout."""
    env = os.environ if env is None else env
    info = git_info(root)
    if info is None:
        return None
    tag = "v" + version
    release = info["dirty"] is False and (tag in info["tags"] or env.get("ADAPT_BUILD_RELEASE_TAG") == tag)
    in_ci = bool(env.get("CI")) or bool(env.get("GITHUB_ACTIONS"))
    source = None if (release or in_ci or env.get("ADAPT_BUILD_RECORD_SOURCE") == "0") else short_path(root)
    return {"release": release, "commit": info["commit"], "dirty": info["dirty"],
            "build_date": _build_date(), "source": source}


def render_module(info: dict[str, Any] | None) -> str:
    """Text of `_build_info.py`. `None` (no Git) records an unknown commit, never a release."""
    info = info or {"release": False, "commit": None, "dirty": None, "build_date": _build_date(), "source": None}
    lines = ['"""Written at build time by setup.py; not kept in Git."""', ""]
    lines += [f"{name.upper()} = {info.get(name)!r}" for name in FIELDS]
    return "\n".join(lines) + "\n"


def _installed_info() -> dict[str, Any] | None:
    try:
        from adapt_adb import _build_info  # type: ignore[attr-defined]
    except ImportError:
        return None
    return {name: getattr(_build_info, name.upper(), None) for name in FIELDS}


def _source_tree_root() -> Path | None:
    root = Path(__file__).resolve().parent.parent.parent  # src/adapt_adb/build_info.py -> checkout
    if (root / "pyproject.toml").is_file() and (root / ".git").exists():
        return root
    return None


def current() -> dict[str, Any]:
    """This install's provenance, as `adapt --version --json` prints it."""
    from adapt_adb import __version__

    info = _installed_info()
    kind = "build"
    if info is None:
        root = _source_tree_root()
        found = git_info(root) if root is not None else None
        if found is not None:
            kind = "source_tree"
            info = {"release": False, "commit": found["commit"], "dirty": found["dirty"],
                    "build_date": None, "source": short_path(root)}
        else:
            kind = "unknown"
            info = {"release": False, "commit": None, "dirty": None, "build_date": None, "source": None}
    commit = info.get("commit")
    return {"name": "adapt", "version": __version__, "provenance": kind, "release": bool(info.get("release")),
            "commit": commit, "commit_short": commit[:7] if isinstance(commit, str) else None,
            "dirty": info.get("dirty"), "build_date": info.get("build_date"), "source": info.get("source")}


def describe(record: dict[str, Any]) -> str:
    """One line: `adapt 0.1.1` for a release, else `adapt 0.1.1 (dev, commit abc1234, dirty, ...)`.

    `provenance` is `build` (from `_build_info.py`), `source_tree` (no build file; read from Git) or
    `unknown` (neither, such as a package built before provenance existed): that prints plainly.
    """
    head = f"adapt {record['version']}"
    if record.get("release") or record.get("provenance") == "unknown":
        return head  # a release, or a package built before build provenance existed (0.1.1)
    parts = ["dev", f"commit {record['commit_short']}" if record.get("commit_short") else "commit unknown"]
    if record.get("dirty"):
        parts.append("dirty")
    if record.get("provenance") == "source_tree":
        parts.append(f"running from source {record['source']}")
    else:
        built = "built"
        if record.get("build_date"):
            built += " " + str(record["build_date"])[:10]
        if record.get("source"):
            built += f" from {record['source']}"
        parts.append(built)
    return f"{head} ({', '.join(parts)})"
