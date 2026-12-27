"""`adapt desktop open`: a phone's own desktop in a window on this computer, over debugging.

On One UI 8 and newer, Samsung shows its DeX desktop on a new virtual display; Pixels on Android 17
and newer show Android's own desktop there, and on Android 16 a simpler one. scrcpy makes that display, sized for this computer's
screen, and closes it with the window. No phone setting changes. `adapt dex open` is the same for
Samsung devices only. The choice of phone is never a guess: exactly one must fit, otherwise the
command lists them.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import struct
from typing import Any

import typer

from adapt_adb import desktop, desktop_drops, mirror, shelf
from adapt_adb.android_support import MAX_VERIFIED_API
from adapt_adb.device_state import DetectionError, probe, scan
from adapt_adb.dex import DexError, dex_app
from adapt_adb.failure_report import (
    FailureContext,
    attach_failure,
    classify,
    current_command,
    emit_failure,
    tagged,
)
from adapt_adb.phone_files import Phone
from adapt_adb.progress import operation

MIN_ONE_UI = 80000  # One UI 8.0; ro.build.version.oneui is major * 10000 + minor * 100
MIN_API = 36
PIXEL_MIN_API = 36
PIXEL_FULL_API = 37  # Android 16 floats windows but gives them no title bar
PIXEL_MIN_SCRCPY = (5, 1, 0)  # older versions show a launcher whose icons do nothing
DESKTOP_FLAG_SCRCPY = (5, 2, 0)  # from here on scrcpy gives a display desktop features only when asked
FREEFORM = "android.software.freeform_window_management"
MIN_SCRCPY = (3, 1, 0)
SIZES = {"1080p": "1920x1080", "1440p": "2560x1440", "4k": "3840x2160"}
DEFAULT_SIZE = "2560x1440"
AUTO_LONG, AUTO_SHORT = 2560, 1600  # larger sizes are offered with --size
LARGE_SHORT_SIDE = 1600


def _screen_pixels() -> tuple[int, int] | None:
    """The main monitor's real resolution, unaffected by Windows display scaling."""
    if os.name != "nt":
        return None
    mode = ctypes.create_string_buffer(220)  # DEVMODEW
    struct.pack_into("<H", mode, 68, 220)  # dmSize
    try:
        if not ctypes.windll.user32.EnumDisplaySettingsW(None, -1, mode):
            return None
    except (AttributeError, OSError):
        return None
    width, height = struct.unpack_from("<II", mode, 172)  # dmPelsWidth, dmPelsHeight
    return (width, height) if width and height else None


def fit_size(screen: tuple[int, int] | None) -> str:
    """The screen's shape, no larger than 1440p class, in steps video encoders accept."""
    if screen is None or min(screen) < 720:
        return DEFAULT_SIZE if screen is None else SIZES["1080p"]
    scale = min(1.0, AUTO_LONG / max(screen), AUTO_SHORT / min(screen))
    width, height = (int(side * scale + 0.5) // 8 * 8 for side in screen)
    return f"{width}x{height}"


def resolve_size(size: str) -> str:
    value = size.strip().lower()
    return fit_size(_screen_pixels()) if value == "auto" else SIZES.get(value, value)


def default_dpi(size: str) -> int:
    match = re.fullmatch(r"([0-9]{3,4})x([0-9]{3,4})", size)
    return 240 if match and min(int(side) for side in match.groups()) > LARGE_SHORT_SIDE else 160


def _wireless(serial: str) -> bool:
    return "_adb-tls-connect" in serial or ":" in serial


def video_rate(size: str, serial: str) -> int:
    """Megabits per second. scrcpy's own 8 turns moving pictures into blocks at these sizes."""
    width, height = map(int, size.split("x"))
    large = width * height > 2560 * 1600
    if _wireless(serial):
        return 24 if large else 16
    return 40 if large else 24


def _one_ui(value: int) -> str:
    return f"One UI {value // 10000}.{value // 100 % 100}"


def _phones(serial: str | None, makers: tuple[str, ...]) -> list[dict[str, Any]]:
    """Connected Samsung and Pixel devices, once each, with what decides whether a desktop can open."""
    report = scan(transport="adb")["transports"]["adb"]
    if report["status"] != "observed":
        raise tagged(DetectionError("The connected devices could not be listed; run adapt doctor."), "detect.listing_failed"
                     if report["status"] != "missing_tool" else "adb.not_found")
    ready = [d["serial"] for d in report["devices"] if d["state"] == "device" and serial in (None, d["serial"])]
    found: dict[str, dict[str, Any]] = {}
    for target in sorted(ready, key=lambda s: (_wireless(s), s)):  # a cable comes first
        shell = [str(desktop._adb(target)), "-s", target, "shell"]

        def read(*command: str, shell: list[str] = shell) -> str:
            result = probe([*shell, *command])
            return (result["value"] or "").strip() if result["status"] == "observed" else ""

        maker = read("getprop", "ro.product.manufacturer").casefold()
        if maker not in makers:
            continue
        one_ui, api = read("getprop", "ro.build.version.oneui"), read("getprop", "ro.build.version.sdk")
        model = read("getprop", "ro.product.model")
        name = read("settings", "get", "global", "device_name")
        phone = {"serial": target, "model": model, "name": name if name and name != "null" else model,
                 "one_ui": int(one_ui) if one_ui.isdigit() else 0, "api": int(api) if api.isdigit() else 0,
                 "maker": maker, "freeform": maker == "google" and (read("cmd", "package", "has-feature", FREEFORM) == "true"
                                                   or read("settings", "get", "global", "enable_freeform_support") == "1"),
                 "locked": re.search(r"^\s*showing=true\s*$", read("dumpsys", "window", "policy"), re.MULTILINE) is not None}
        found.setdefault(read("getprop", "ro.serialno") or target, phone)
    return list(found.values())


def _supported(phone: dict[str, Any]) -> bool:
    if phone["maker"] == "google":
        return phone["freeform"] and PIXEL_MIN_API <= phone["api"] <= MAX_VERIFIED_API
    return phone["one_ui"] >= MIN_ONE_UI and MIN_API <= phone["api"] <= MAX_VERIFIED_API


def _label(phone: dict[str, Any]) -> str:
    text = phone["name"] if phone["name"] == phone["model"] else f"{phone['name']} ({phone['model']})"
    return "".join(char for char in text if char.isprintable())[:80] or "Samsung device"


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.casefold())


def choose(phones: list[dict[str, Any]], wanted: str | None, *, makers: tuple[str, ...] = ("samsung", "google"),
           command: str = "adapt desktop open") -> dict[str, Any]:
    kind = "Samsung or Pixel" if "google" in makers else "Samsung"
    if wanted is not None:
        key = _squash(wanted)
        phones = [p for p in phones if key and (key in _squash(p["name"]) or key in _squash(p["model"]))]
        if not phones:
            raise tagged(DetectionError(f"No connected {kind} device has a name or model containing {wanted!r}."), "device.not_found")
    fitting = [p for p in phones if _supported(p)]
    if len(fitting) == 1:
        return fitting[0]
    if fitting:
        names = "\n".join(f"  {_label(p)}" for p in fitting)
        raise tagged(DetectionError(f"More than one device can open a desktop:\n{names}\nAdd part of the name you want, for example: "
                                    f"{command} \"{_label(fitting[0]).split(' (')[0]}\""), "device.multiple")
    if phones:
        old = phones[0]
        if old["maker"] == "google":
            raise tagged(DetectionError(f"{_label(old)} is not ready. It needs Android 16 or newer, with freeform windows turned on "
                                        "in Developer options."), "desktop.open_unsupported")
        raise tagged(DetectionError(f"{_label(old)} has {_one_ui(old['one_ui']) if old['one_ui'] else 'an unknown One UI version'}. "
                                    "This needs One UI 8 or newer. Use wireless DeX with the ADAPT receiver instead."), "desktop.open_unsupported")
    raise tagged(DetectionError(f"No {kind} device is connected for debugging."), "device.none_ready")


@operation("Opening the desktop")
def open_desktop(phone: str | None = None, *, makers: tuple[str, ...] = ("samsung", "google"),
                 command: str = "adapt desktop open", serial: str | None = None, size: str = "auto", dpi: int | None = None,
                 sound: bool = True, fullscreen: bool = False, files: bool = True, dry_run: bool = False) -> dict[str, Any]:
    geometry = resolve_size(size)
    density = default_dpi(geometry) if dpi is None else dpi
    desktop.check_geometry(geometry, density)
    chosen = choose(_phones(serial, makers), phone, makers=makers, command=command)
    if chosen["locked"]:
        raise tagged(DetectionError(f"{_label(chosen)} is locked. Unlock it, then try again."), "desktop.device_locked")
    target = chosen["serial"]
    adb = desktop._adb(target)
    client, version = mirror._client(None)
    parsed = tuple(int(part) for part in version.split("."))
    needed = MIN_SCRCPY if chosen["maker"] == "samsung" else PIXEL_MIN_SCRCPY
    if parsed < needed:
        raise tagged(DetectionError(f"This desktop needs scrcpy {needed[0]}.{needed[1]} or newer."), "desktop.scrcpy_unverified")
    argv = [str(client), "-s", target, f"--new-display={geometry}/{density}", "--no-vd-destroy-content", desktop.MOUSE_BINDING,
            "--video-codec=h265", f"--video-bit-rate={video_rate(geometry, target)}M",
            "--window-title", f"{'ADAPT DeX' if chosen['maker'] == 'samsung' else 'ADAPT Desktop'} - {_label(chosen).split(' (')[0]}"]
    if parsed >= DESKTOP_FLAG_SCRCPY:
        argv.append("--vd-desktop-mode")
    if not sound:
        argv.append("--no-audio")
    if fullscreen:
        argv.append("--fullscreen")
    report = {"schema_version": 1, "serial": target, "device": _label(chosen), "system": _one_ui(chosen["one_ui"]) if chosen["maker"] == "samsung" else f"Android API {chosen['api']}",
              "size": geometry, "dpi": density, "sound": sound, "scrcpy_version": version, "argv": argv}
    basic = chosen["maker"] == "google" and chosen["api"] < PIXEL_FULL_API
    report["desktop"] = "basic" if basic else "full"
    if dry_run:
        return {**report, "status": "preview", "note": "Nothing was opened."}
    device = Phone(target)
    drops = desktop_drops.prepare(device)
    argv.append(f"--push-target={drops or desktop_drops.NOWHERE}/")  # scrcpy's own folder would let a drop replace a file
    try:
        pid = mirror.launch(argv, adb)
    except DetectionError:
        if drops:
            device.shell("rmdir", drops)
        raise
    if drops:
        desktop_drops.start(target, pid, drops)
    beside = files and shelf.start(target, pid)
    windows = "On Android 16, open apps as windows with adapt desktop app, for example: adapt desktop app chrome --place left. " if basic else ""
    dropping = "other files go to its Download folder" if drops else "other files are refused, because its Download folder could not be used"
    shelf_note = "The shelf beside it holds the phone's newest files, ready to drag to your computer. " if beside else ""
    return {**report, "status": "open", "pid": pid, "shelf": beside, "picture": "not_verified",
            "note": windows + shelf_note + "Close the window to end the desktop. Dropping an APK file on the window installs it on the phone; "
                    + dropping + ". Copied text is shared: Ctrl+C and Ctrl+V work both ways."}


def _run(command: str, makers: tuple[str, ...], json_output: bool, dry_run: bool, **options: Any) -> None:
    context = FailureContext.from_runtime(command=current_command())
    try:
        report = open_desktop(makers=makers, command=command, dry_run=dry_run, **options)
    except (DetectionError, DexError) as exc:
        failure_id = classify(exc, area="dex")
        if json_output:
            typer.echo(json.dumps(attach_failure({"status": "refused", "error": str(exc)}, failure_id, context)))
        else:
            typer.echo(f"Error: {exc}", err=True)
            emit_failure(failure_id, context)
        raise typer.Exit(2) from exc
    if json_output:
        typer.echo(json.dumps(report, indent=2))
        return
    typer.echo(f"ADAPT / DESKTOP\nStatus: {report['status']}\nDevice: {report['device']}, {report['system']}\n"
               f"Desktop: {report['size']}, sound {'on your computer' if report['sound'] else 'on the phone'}")
    if dry_run:
        typer.echo("Process arguments: " + json.dumps(report["argv"]))
    typer.echo(report["note"])


_PHONE = typer.Argument(None, help="Part of the phone's name or model. Needed only when several fit.")
_SERIAL = typer.Option(None, "--serial", "-s", help="Exact ADB target from adapt devices.")
_SIZE = typer.Option("auto", "--size", help="auto (fits your screen), 1080p, 1440p, 4k or WIDTHxHEIGHT.")
_DPI = typer.Option(None, "--dpi", help="Text and icon size: higher is bigger. Default 160, or 240 at 4k.")
_SOUND = typer.Option(True, "--sound/--no-sound", help="Play the phone's sound on your computer.")
_FULLSCREEN = typer.Option(False, "--fullscreen", help="Fill the screen. Alt+F leaves full screen.")
_FILES = typer.Option(True, "--shelf/--no-shelf", help="Show the phone's newest files beside the desktop (Windows).")
_DRY_RUN = typer.Option(False, "--dry-run", help="Show what would open; open nothing.")
_JSON = typer.Option(False, "--json", help="Emit one JSON report.")


@desktop.desktop_app.command("open")
def desktop_open_command(phone: str | None = _PHONE, serial: str | None = _SERIAL, size: str = _SIZE, dpi: int | None = _DPI,
                         sound: bool = _SOUND, fullscreen: bool = _FULLSCREEN, files: bool = _FILES, dry_run: bool = _DRY_RUN,
                         json_output: bool = _JSON) -> None:
    """Open a Samsung or Pixel device's own desktop in a window, with sound, mouse and keyboard."""
    _run("adapt desktop open", ("samsung", "google"), json_output, dry_run, phone=phone, serial=serial, size=size, dpi=dpi,
         sound=sound, fullscreen=fullscreen, files=files)


@dex_app.command("open")
def dex_open_command(phone: str | None = _PHONE, serial: str | None = _SERIAL, size: str = _SIZE, dpi: int | None = _DPI,
                     sound: bool = _SOUND, fullscreen: bool = _FULLSCREEN, files: bool = _FILES, dry_run: bool = _DRY_RUN,
                     json_output: bool = _JSON) -> None:
    """Open a Samsung phone's or tablet's DeX desktop in a window, with sound, mouse and keyboard."""
    _run("adapt dex open", ("samsung",), json_output, dry_run, phone=phone, serial=serial, size=size, dpi=dpi,
         sound=sound, fullscreen=fullscreen, files=files)
