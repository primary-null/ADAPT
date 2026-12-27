"""Android security fixes that change what a locked bootloader proves.

A short, dated list written from Google's bulletins; it is not a vulnerability scanner. A maker can
ship a fix before its phones report the newer patch level, so an entry says only that the reported
level is older than the fix, never that the phone is vulnerable.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

CHECKED_AT = "2026-12-27"
NOTICES = (
    {
        "id": "CVE-2026-43499",
        "fixed_in": "2026-11-05",
        "why": "Public tools use this kernel flaw to get root on locked phones until they restart.",
        "source": "https://source.android.com/docs/security/bulletin/2026/2026-11-01",
    },
)
ROOT_KERNELS = ("KernelSU", "APatch", "Magisk")


def kernel_root_marker(release: str | None) -> str | None:
    """A root tool named in the kernel's own version text; its absence proves nothing."""
    return next((name for name in ROOT_KERNELS if name.lower() in (release or "").lower()), None)


def check(patch_level: str | None) -> dict[str, Any]:
    """The notices whose fix is newer than the patch level the phone reports."""
    level = None
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", patch_level or ""):
        try:
            level = date.fromisoformat(patch_level or "")
        except ValueError:
            level = None
    base = {"patch_level": level.isoformat() if level else None, "list_checked_at": CHECKED_AT}
    if level is None:
        return {**base, "status": "unknown", "notices": [],
                "note": "The phone's security patch level could not be read."}
    older = [dict(item) for item in NOTICES if level < date.fromisoformat(item["fixed_in"])]
    if not older:
        return {**base, "status": "no_notice", "notices": [],
                "note": "The reported patch level includes every fix on ADAPT's short list. This is not a security scan."}
    return {**base, "status": "older_than_fix", "notices": older,
            "note": "The reported patch level is older than these fixes. The maker may have fixed them earlier, so this does not "
                    "show that the phone is affected. It does mean that a locked bootloader is no proof against temporary root."}
