"""`adapt --version`: an eager root option, offline, with no banner, tips, progress or adb access.

A release prints `adapt VERSION`; a dev build adds its commit, dirty flag, build date and folder.
"""

from __future__ import annotations

import ast
import json
import re

import pytest
from typer.testing import CliRunner

import adapt_adb.cli as cli_mod
from adapt_adb import __version__, build_info
from adapt_adb.cli import app

runner = CliRunner()


@pytest.fixture
def no_adb(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("--version must not touch adb")

    for name in ("resolve_adb", "run_doctor_checks", "preflight_adb_server", "emit_banner", "emit_context_tip"):
        monkeypatch.setattr(cli_mod, name, boom)
    monkeypatch.setattr(cli_mod, "_privilege_warning_text", lambda: "should not be printed")


COMMIT = "abc1234def5678abc1234def5678abc1234def56"


def record(**changes):
    base = {"name": "adapt", "version": __version__, "provenance": "build", "release": True, "commit": COMMIT,
            "commit_short": COMMIT[:7], "dirty": False, "build_date": "2026-12-01T10:00:00Z", "source": None}
    return {**base, **changes}


@pytest.fixture
def release(monkeypatch):
    monkeypatch.setattr(build_info, "current", lambda: record())


def test_version_prints_name_and_version_and_exits_0(no_adb, release):
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout == f"adapt {__version__}\n"
    assert result.stderr == ""


def test_version_wins_over_a_following_command(no_adb, release):
    result = runner.invoke(app, ["--no-banner", "--version", "doctor"])
    assert result.exit_code == 0
    assert result.stdout == f"adapt {__version__}\n"


def test_version_is_listed_as_a_root_option_not_a_command():
    # CI forces a colour terminal (Typer does when GITHUB_ACTIONS is set); compare the plain text.
    help_text = re.sub(r"\x1b\[[0-9;]*m", "", runner.invoke(app, ["--help"]).stdout)
    assert "--version" in help_text
    assert "version" not in {c.name for c in app.registered_commands}


def test_a_dev_build_shows_its_commit_dirty_flag_date_and_folder(no_adb, monkeypatch):
    monkeypatch.setattr(build_info, "current", lambda: record(release=False, dirty=True, source="~/src/ADAPT"))
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout == f"adapt {__version__} (dev, commit abc1234, dirty, built 2026-12-01 from ~/src/ADAPT)\n"


@pytest.mark.parametrize("args", [["--version", "--json"], ["--json", "--version"]])
def test_version_json_carries_the_same_fields_in_either_order(no_adb, monkeypatch, args):
    monkeypatch.setattr(build_info, "current", lambda: record(release=False, dirty=True))
    result = runner.invoke(app, args)
    assert result.exit_code == 0 and result.stderr == ""
    data = json.loads(result.stdout)
    assert data["version"] == __version__ and data["commit"] == COMMIT and data["dirty"] is True
    assert data["release"] is False and data["provenance"] == "build"


def test_the_real_version_line_from_this_checkout_starts_with_the_version(no_adb):
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0 and result.stdout.startswith(f"adapt {__version__}")


# --- build provenance --------------------------------------------------------------------------


@pytest.mark.parametrize(("changes", "expected"), [
    ({}, ""),
    ({"provenance": "unknown", "release": False, "commit": None, "commit_short": None}, ""),
    ({"release": False}, " (dev, commit abc1234, built 2026-12-01)"),
    ({"release": False, "commit": None, "commit_short": None}, " (dev, commit unknown, built 2026-12-01)"),
    ({"release": False, "provenance": "source_tree", "dirty": True, "build_date": None, "source": "~/ADAPT"},
     " (dev, commit abc1234, dirty, running from source ~/ADAPT)"),
])
def test_describe(changes, expected):
    assert build_info.describe(record(**changes)) == f"adapt {__version__}{expected}"


def fake_git(monkeypatch, *, tags=(), dirty=False, top=None):
    def git(root, *args):
        if args[:1] == ("rev-parse",) and "--show-toplevel" in args:
            return str(root if top is None else top)
        if args[:1] == ("rev-parse",):
            return COMMIT
        if args[:1] == ("status",):
            return " M src/x.py" if dirty else ""
        if args[:1] == ("tag",):
            return "\n".join(tags)
        return None
    monkeypatch.setattr(build_info, "_git", git)


def test_a_clean_tagged_checkout_is_a_release_and_records_no_folder(monkeypatch, tmp_path):
    fake_git(monkeypatch, tags=["v1.2.3"])
    info = build_info.collect(tmp_path, "1.2.3", env={})
    assert info["release"] is True and info["source"] is None and info["commit"] == COMMIT


def test_the_workflow_tag_variable_marks_a_release_when_the_tag_is_not_fetched(monkeypatch, tmp_path):
    fake_git(monkeypatch)
    assert build_info.collect(tmp_path, "1.2.3", env={"ADAPT_BUILD_RELEASE_TAG": "v1.2.3", "CI": "true"})["release"] is True
    assert build_info.collect(tmp_path, "1.2.3", env={"ADAPT_BUILD_RELEASE_TAG": "v9.9.9", "CI": "true"})["release"] is False


def test_a_dirty_tagged_checkout_is_not_a_release(monkeypatch, tmp_path):
    fake_git(monkeypatch, tags=["v1.2.3"], dirty=True)
    info = build_info.collect(tmp_path, "1.2.3", env={})
    assert info["release"] is False and info["dirty"] is True and info["source"]


def test_ci_builds_never_record_the_runner_folder(monkeypatch, tmp_path):
    fake_git(monkeypatch)
    assert build_info.collect(tmp_path, "1.2.3", env={"CI": "true"})["source"] is None
    assert build_info.collect(tmp_path, "1.2.3", env={"GITHUB_ACTIONS": "true"})["source"] is None
    assert build_info.collect(tmp_path, "1.2.3", env={"ADAPT_BUILD_RECORD_SOURCE": "0"})["source"] is None


def test_an_archive_unpacked_inside_another_repository_has_no_git_provenance(monkeypatch, tmp_path):
    fake_git(monkeypatch, top=tmp_path.parent)
    assert build_info.collect(tmp_path, "1.2.3", env={}) is None


def test_the_home_folder_is_shortened(monkeypatch, tmp_path):
    monkeypatch.setattr(build_info.Path, "home", classmethod(lambda cls: tmp_path))
    assert build_info.short_path(tmp_path / "src" / "ADAPT") == "~/src/ADAPT"
    other = str(tmp_path) + "-other"
    assert build_info.short_path(other) == other.replace("\\", "/")


def test_rendered_module_holds_literal_values_only():
    text = build_info.render_module({"release": False, "commit": COMMIT, "dirty": True,
                                     "build_date": "2026-12-01T10:00:00Z", "source": "~/ADAPT"})
    values = {n.targets[0].id: ast.literal_eval(n.value) for n in ast.parse(text).body if isinstance(n, ast.Assign)}
    assert values == {"RELEASE": False, "COMMIT": COMMIT, "DIRTY": True, "BUILD_DATE": "2026-12-01T10:00:00Z",
                      "SOURCE": "~/ADAPT"}
    unknown = build_info.render_module(None)
    assert "COMMIT = None" in unknown and "RELEASE = False" in unknown
