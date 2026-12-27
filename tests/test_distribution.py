"""The release gate must reject corrupt, incomplete or misidentified packages."""
import importlib.util
from pathlib import Path
import io
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("distribution_check", ROOT / "scripts/check_distribution.py")
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)


COMMIT = "0123456789abcdef0123456789abcdef01234567"
RELEASE_INFO = {"RELEASE": True, "COMMIT": COMMIT, "DIRTY": False, "BUILD_DATE": "2026-01-01T00:00:00Z", "SOURCE": None}


def info_text(**changes):
    values = {**RELEASE_INFO, **changes}
    return "".join(f"{key} = {value!r}\n" for key, value in values.items())


def packages(folder, *, extra=None, name="adapt-adb", missing_bridge=False, cli_version=None, missing_rules=False,
             build_info=None, source_build_info=None, missing_build_info=False):
    version = CHECK.version()
    build_info = info_text() if build_info is None else build_info
    info = f"adapt_adb-{version}.dist-info"
    members = {
        info + "/METADATA": f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\nRequires-Python: >=3.11\n",
        info + "/entry_points.txt": "[console_scripts]\nadapt = adapt_adb.cli:app\n",
        info + "/licenses/LICENSE": "MIT",
        info + "/licenses/THIRD-PARTY-NOTICES.md": "Notices",
        "adapt_adb/__main__.py": "",
        "adapt_adb/__init__.py": "__version__ = " + repr(cli_version or version),
        "adapt_adb/resources/dex_bridge/build.json": "{}",
        "adapt_adb/resources/ui_bridge/adapt-ui-bridge.jar": "synthetic ui helper fixture",
        "adapt_adb/resources/ui_bridge/build.json": "{}",
        "adapt_adb/resources/attest/adapt-attest.jar": "synthetic attestation helper fixture",
        "adapt_adb/resources/attest/build.json": "{}",
        "adapt_adb/resources/touch/adapt-touch.jar": "synthetic touch helper fixture",
        "adapt_adb/resources/touch/build.json": "{}",
        "adapt_adb/resources/type/adapt-type.jar": "synthetic typing helper fixture",
        "adapt_adb/resources/type/build.json": "{}",
    }
    if not missing_build_info:
        members["adapt_adb/_build_info.py"] = build_info
    if not missing_bridge:
        members["adapt_adb/resources/dex_bridge/adapt-dex-bridge.jar"] = "synthetic bridge fixture"
    if not missing_rules:
        members["adapt_adb/data/51-android.rules"] = "synthetic rules fixture"
        members["adapt_adb/data/skill/adapt/SKILL.md"] = "synthetic skill fixture"
        members["adapt_adb/data/skill/adapt/references/failures.md"] = "synthetic reference fixture"
        members["adapt_adb/data/dev-options-catalog.json"] = "{}"
    if extra:
        members[extra] = "synthetic blocked content"
    with zipfile.ZipFile(folder / f"adapt_adb-{version}-py3-none-any.whl", "w") as archive:
        for path, data in members.items():
            archive.writestr(path, data)
    with tarfile.open(folder / f"adapt_adb-{version}.tar.gz", "w:gz") as archive:
        files = {"pyproject.toml": "[project]",
                 "src/adapt_adb/_build_info.py": build_info if source_build_info is None else source_build_info}
        for path, text in files.items():
            member = tarfile.TarInfo(f"adapt_adb-{version}/{path}")
            content = text.encode();member.size = len(content)
            archive.addfile(member, io.BytesIO(content))


def test_correct_packages_have_hashed_records(tmp_path):
    packages(tmp_path)
    result = CHECK.check_dist(tmp_path, "v" + CHECK.version())
    assert len(result) == 2
    assert all(len(row["sha256"]) == 64 and row["bytes"] > 0 for row in result)


def test_mismatched_tag_cannot_publish(tmp_path):
    packages(tmp_path)
    with pytest.raises(ValueError, match="Tag must"):
        CHECK.check_dist(tmp_path, "v999.0.0")


@pytest.mark.parametrize("path", ["../outside.txt", "adapt_adb/.local/config.json", "adapt_adb/signing.p12"])
def test_private_or_unsafe_files_cannot_ship(tmp_path, path):
    packages(tmp_path, extra=path)
    with pytest.raises(ValueError):
        CHECK.check_dist(tmp_path)


def test_missing_bundled_bridge_is_not_a_complete_cli_package(tmp_path):
    packages(tmp_path, missing_bridge=True)
    with pytest.raises(ValueError, match="Required wheel content missing"):
        CHECK.check_dist(tmp_path)


def test_missing_udev_rules_is_not_a_complete_cli_package(tmp_path):
    packages(tmp_path, missing_rules=True)
    with pytest.raises(ValueError, match="Required wheel content missing: adapt_adb/data/51-android.rules"):
        CHECK.check_dist(tmp_path)


def test_stray_package_data_cannot_ship(tmp_path):
    packages(tmp_path, extra="adapt_adb/data/notes.txt")
    with pytest.raises(ValueError, match="Unexpected package data file"):
        CHECK.check_dist(tmp_path)


def test_wrong_package_identity_cannot_ship(tmp_path):
    packages(tmp_path, name="another-tool")
    with pytest.raises(ValueError, match="metadata"):
        CHECK.check_dist(tmp_path)


def test_wrong_installed_cli_version_cannot_ship(tmp_path):
    packages(tmp_path, cli_version="999.0.0")
    with pytest.raises(ValueError, match="Installed CLI version"):
        CHECK.check_dist(tmp_path)


def test_missing_build_provenance_is_not_a_complete_package(tmp_path):
    packages(tmp_path, missing_build_info=True)
    with pytest.raises(ValueError, match="_build_info.py"):
        CHECK.check_dist(tmp_path)


def test_a_dev_build_passes_without_a_tag_but_cannot_publish(tmp_path):
    packages(tmp_path, build_info=info_text(RELEASE=False, DIRTY=True, SOURCE="~/src/ADAPT"))
    assert len(CHECK.check_dist(tmp_path)) == 2
    with pytest.raises(ValueError, match="release build"):
        CHECK.check_dist(tmp_path, "v" + CHECK.version())


def test_a_release_build_must_not_record_its_build_folder(tmp_path):
    packages(tmp_path, build_info=info_text(SOURCE="/home/runner/work/ADAPT/ADAPT"))
    with pytest.raises(ValueError, match="build folder"):
        CHECK.check_dist(tmp_path, "v" + CHECK.version())


def test_wheel_and_source_archive_must_record_the_same_build(tmp_path):
    packages(tmp_path, source_build_info=info_text(COMMIT="f" * 40))
    with pytest.raises(ValueError, match="different builds"):
        CHECK.check_dist(tmp_path)


def test_malformed_build_provenance_is_rejected(tmp_path):
    packages(tmp_path, build_info=info_text(COMMIT="not-a-commit"))
    with pytest.raises(ValueError, match="commit"):
        CHECK.check_dist(tmp_path)


def test_a_source_archive_from_a_clean_tagged_checkout_is_a_release(tmp_path):
    """setuptools builds the archive's folder inside the checkout, which must not count as a change."""
    pytest.importorskip("setuptools", minversion="77.0.0")  # what pyproject.toml builds with
    root = tmp_path / "checkout"
    (root / "src/adapt_adb").mkdir(parents=True)
    for name in ("setup.py", "src/adapt_adb/build_info.py", ".gitignore"):
        shutil.copy2(ROOT / name, root / name)
    (root / "pyproject.toml").write_text('[project]\nname = "adapt-adb"\nversion = "9.9.9"\n'
                                         '[tool.setuptools.packages.find]\nwhere = ["src"]\n', encoding="utf-8")
    (root / "src/adapt_adb/__init__.py").write_text("", encoding="utf-8")
    env = {**os.environ, **{f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
                            for key, value in (("NAME", "t"), ("EMAIL", "t@example.invalid"))}}
    env.pop("ADAPT_BUILD_RELEASE_TAG", None)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "x"], ["tag", "v9.9.9"]):
        subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)
    subprocess.run([sys.executable, "setup.py", "-q", "sdist"], cwd=root, env=env, check=True, capture_output=True)
    with tarfile.open(root / "dist/adapt_adb-9.9.9.tar.gz") as archive:
        text = archive.extractfile("adapt_adb-9.9.9/src/adapt_adb/_build_info.py").read().decode()
    assert "RELEASE = True" in text and "DIRTY = False" in text
