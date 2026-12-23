"""Build hook: write adapt_adb/_build_info.py so `adapt --version` can name the commit of a dev build.

All project metadata lives in pyproject.toml. This file only adds two setuptools command hooks:

- build_py writes `_build_info.py` into the build folder (never into src/) from Git. With no Git
  checkout (a wheel built from the source archive), it keeps the file the archive carries.
- sdist writes the same file into the source archive, so a wheel built from it keeps the commit.

The logic is in src/adapt_adb/build_info.py, loaded by path so the build needs nothing installed.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import tomllib

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist

ROOT = Path(__file__).resolve().parent
TARGET = ("adapt_adb", "_build_info.py")


def _helpers():
    spec = importlib.util.spec_from_file_location("_adapt_build_info", ROOT / "src" / "adapt_adb" / "build_info.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def _module_text(existing: Path | None) -> str | None:
    """Fresh text from Git; else the archive's own file (None: keep it); else an unknown-commit record."""
    helpers = _helpers()
    info = helpers.collect(ROOT, _version())
    if info is None and existing is not None and existing.is_file():
        return None
    return helpers.render_module(info)


class BuildPyWithInfo(build_py):
    def run(self):
        super().run()
        if getattr(self, "editable_mode", False):
            return  # an editable install reads Git at run time instead
        target = Path(self.build_lib).joinpath(*TARGET)
        text = _module_text(ROOT / "src" / Path(*TARGET))
        if text is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")


class SdistWithInfo(sdist):
    def make_release_tree(self, base_dir, files):
        # Ask Git first: the release tree is created inside the checkout and would make it look dirty.
        text = _module_text(ROOT / "src" / Path(*TARGET))
        super().make_release_tree(base_dir, files)
        target = Path(base_dir, "src").joinpath(*TARGET)
        if text is not None:
            if target.exists():
                target.unlink()  # may be a hard link to the source tree's file; never write through it
            target.write_text(text, encoding="utf-8", newline="\n")


setup(cmdclass={"build_py": BuildPyWithInfo, "sdist": SdistWithInfo})
