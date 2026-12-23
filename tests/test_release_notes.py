"""Release notes come from the changelog, and the public install links match the package version."""
import importlib.util
from pathlib import Path
import re

import pytest

from adapt_adb import __version__

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("release_notes", ROOT / "scripts/release_notes.py")
NOTES = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(NOTES)


def test_the_current_version_has_release_notes():
    text = NOTES.notes((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), __version__)
    assert f"/v{__version__}/adapt_adb-{__version__}-py3-none-any.whl" in text


def test_a_section_stops_at_the_next_version():
    assert NOTES.section("# Log\r\n\r\n## 2.0\r\n\r\nnew\r\n\r\n### Added\r\n\r\nx\r\n\r\n## 1.0\r\n\r\nold\r\n", "2.0") == "new\n\n### Added\n\nx"


@pytest.mark.parametrize("log", ["## 1.0\n\nold\n", "## 2.0\n\n## 1.0\n\nold\n", "## 2.0\n\na\n\n## 2.0\n\nb\n"])
def test_missing_empty_or_duplicate_sections_stop_the_release(log):
    with pytest.raises(ValueError, match="2.0"):
        NOTES.section(log, "2.0")


@pytest.mark.parametrize("page", ["README.md", "docs/clients.md", "docs/mcp-access.md", "examples/README.md"])
def test_install_links_name_the_current_version(page):
    links = re.findall(r"releases/download/v([^/]+)/adapt_adb-(.+?)-py3", (ROOT / page).read_text(encoding="utf-8"))
    assert links and set(links) == {(__version__, __version__)}
