"""`adapt app uninstall` previews by default and removes only the approved app, version and phone."""
import json
import subprocess

import pytest
from typer.testing import CliRunner

from adapt_adb import app_uninstall as un
from adapt_adb import development as dev
from adapt_adb.cli import app
from adapt_adb.mcp.server import get_mcp_tools
from adapt_adb.safety import ForbiddenArgv, validate_adb_args

PACKAGE = "com.example.app"
DUMP = """Packages:
  Package [com.example.app] (abc):
    versionCode=42 minSdk=29 targetSdk=37
    versionName=1.2.3
    flags=[ HAS_CODE ]
    User 0: ceDataInode=1 installed=true hidden=false
    User 10: ceDataInode=0 installed=true hidden=false
    User 11: ceDataInode=0 installed=false hidden=false
  Package [com.example.other] (def):
    User 12: installed=true
"""


class Phone:
    adb = "adb"

    def __init__(self):
        self.serial, self.installed, self.third_party, self.removable, self.lost = "SERIAL", True, True, True, None
        self.uninstalls = []
        self.work_profile_after = False
        self.version_at_uninstall = 42

    def query(self, args, **kwargs):
        if self.lost and self.uninstalls and self.lost in args:
            return {"status": "timeout", "text": None}
        if "get-current-user" in args:
            text = "0"
        elif "-3" in args:
            text = f"package:{PACKAGE}" if self.third_party else f"package:{PACKAGE}.other"
        elif "packages" in args:
            user = args[args.index("--user") + 1]
            installed = self.installed or (user == "10" and self.work_profile_after)
            text = f"package:{PACKAGE} uid:10123" if installed else ""
        elif "dumpsys" in args:
            text = DUMP
        else:
            text = "package:/data/app/example/base.apk"
        return {"status": "observed", "text": text}

    def run(self, argv, **kwargs):
        self.uninstalls.append(argv)
        assert argv[3:5] == ["uninstall", "--versionCode"]
        if int(argv[5]) != self.version_at_uninstall:
            return subprocess.CompletedProcess(argv, 1, "Failure [DELETE_FAILED_INTERNAL_ERROR]\n", "")
        if self.removable:
            self.installed = False
            return subprocess.CompletedProcess(argv, 0, "Success\n", "")
        return subprocess.CompletedProcess(argv, 1, "Failure [DELETE_FAILED_DEVICE_POLICY_MANAGER]\n", "")


@pytest.fixture
def phone(monkeypatch):
    fake = Phone()
    monkeypatch.setattr(dev, "Session", lambda serial: fake)
    monkeypatch.setattr(un.subprocess, "run", fake.run)
    return fake


def invoke(*extra, package=PACKAGE):
    result = CliRunner().invoke(app, ["app", "uninstall", "-s", "SERIAL", "--package", package, "--json", *extra])
    return result.exit_code, json.loads(result.stdout)


def test_default_is_a_preview_that_names_the_app_version_users_and_loss(phone):
    code, report = invoke()
    assert code == 0 and report["status"] == "preview" and report["mutations"] == []
    assert (report["version_code"], report["version_name"], report["android_users"]) == (42, "1.2.3", [0, 10])
    assert "erases" in report["erases"] and report["to_approve"].endswith("--expect-version-code 42 --yes")
    assert phone.uninstalls == []


def test_approved_version_is_removed_with_one_exact_command_and_checked(phone):
    code, report = invoke("--expect-version-code", "42", "--yes")
    assert code == 0 and report["status"] == "uninstalled" and report["installation_after"] == "not_installed"
    assert report["installation_by_user"] == {"0": "not_installed", "10": "not_installed"}
    assert phone.uninstalls == [["adb", "-s", "SERIAL", "uninstall", "--versionCode", "42", PACKAGE]]


@pytest.mark.parametrize("extra", [("--yes",), ("--yes", "--expect-version-code", "41")])
def test_approval_without_the_installed_version_removes_nothing(phone, extra):
    code, report = invoke(*extra)
    assert code == 2 and report["status"] == "refused" and report["failure"]["id"] == "app.uninstall_refused"
    assert phone.uninstalls == []


@pytest.mark.parametrize("field", ["installed", "third_party"])
def test_missing_and_system_apps_are_refused_even_with_approval(phone, field):
    setattr(phone, field, False)
    code, report = invoke("--expect-version-code", "42", "--yes")
    assert code == 2 and report["status"] == "refused" and phone.uninstalls == []


@pytest.mark.parametrize("package", ["com.example.*", "com.example.app/.Main", "com.example.app;reboot"])
def test_only_an_exact_package_reaches_the_phone(phone, package):
    assert invoke("--expect-version-code", "42", "--yes", package=package)[0] == 2
    assert phone.uninstalls == []


def test_a_blocked_uninstall_is_reported_with_androids_reason(phone):
    phone.removable = False
    code, report = invoke("--expect-version-code", "42", "--yes")
    assert code == 1 and report["status"] == "uninstall_failed" and report["mutations"] == []
    assert report["adb_outcome"] == "DELETE_FAILED_DEVICE_POLICY_MANAGER"
    assert report["failure"]["id"] == "app.uninstall_failed"


@pytest.mark.parametrize("lost", ["packages", "10"])
def test_success_is_not_claimed_when_the_phone_stops_answering(phone, lost):
    phone.lost = lost
    code, report = invoke("--expect-version-code", "42", "--yes")
    assert code == 2 and report["status"] == "uninstall_unverified" and report["mutations"]


def test_passthrough_and_mcp_still_have_no_uninstall():
    with pytest.raises(ForbiddenArgv):
        validate_adb_args(["-s", "SERIAL", "uninstall", PACKAGE])
    assert not [tool.name for tool in get_mcp_tools() if "uninstall" in tool.name]


def test_android_rejects_a_version_changed_after_the_host_check(phone):
    phone.version_at_uninstall = 43
    code, report = invoke("--expect-version-code", "42", "--yes")
    assert code == 1 and report["adb_outcome"] == "DELETE_FAILED_INTERNAL_ERROR"
    assert report["installation_after"] == "installed"


def test_success_is_not_claimed_if_a_work_profile_still_has_the_app(phone):
    phone.work_profile_after = True
    code, report = invoke("--expect-version-code", "42", "--yes")
    assert code == 1 and report["status"] == "uninstall_failed"
    assert report["installation_by_user"] == {"0": "not_installed", "10": "installed"}
    assert report["mutations"]
