"""Tests for `desktop_shots`: SurfaceFlinger ID lookup, cropped captures, blank check and overview sheets."""
from __future__ import annotations

import builtins
import io
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw, ImageFont

from adapt_adb import desktop_shots as shots
from adapt_adb.device_state import DetectionError
from adapt_adb.failure_report import classify, explicit_id

SERIAL = "SERIAL"
ADB = Path("adb")
UNIQUE_17 = "virtual:com.android.shell,2000,scrcpy,17"
UNIQUE_18 = "virtual:com.android.shell,2000,scrcpy,18"
SF_17 = "9876543210987654321"
SF_18 = "11529215049282872775"

DUMPSYS_DISPLAY = f"""  Display 0:
    mDisplayId=0
    mPrimaryDisplayDevice=Built-in Screen(local:1234567890123456789)
    mBaseDisplayInfo=DisplayInfo{{"Built-in Screen", displayId 0, displayGroupId 0, real 1080 x 2400}}
    mOverrideDisplayInfo=DisplayInfo{{"Built-in Screen", displayId 0, displayGroupId 0, real 1080 x 2400}}
  Display 19:
    mDisplayId=19
    mPrimaryDisplayDevice=scrcpy({UNIQUE_17})
    mBaseDisplayInfo=DisplayInfo{{"scrcpy", displayId 19, displayGroupId 0, real 1920 x 1080}}
    mOverrideDisplayInfo=DisplayInfo{{"scrcpy", displayId 19, displayGroupId 0, real 1920 x 1080}}
  Display 20:
    mDisplayId=20
    mPrimaryDisplayDevice=scrcpy({UNIQUE_18})
    mBaseDisplayInfo=DisplayInfo{{"scrcpy", displayId 20, displayGroupId 0, real 1280 x 720}}
  mDisplayId=0
  mDisplayId=19
"""

SF_DISPLAYS = f"""Display 1234567890123456789 (HWC display 0): port=0 pnpId=GGL screenPartStatus=ORIGINAL displayName="Example panel"
Display {SF_17} (Virtual display): displayName="scrcpy" uniqueId="{UNIQUE_17}"
Display {SF_18} (Virtual display): displayName="scrcpy" uniqueId="{UNIQUE_18}"
"""


def png_bytes(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def fake_shell(display_out: object = DUMPSYS_DISPLAY, sf_out: object = SF_DISPLAYS):
    sent: list[str] = []

    def shell(command: str) -> dict[str, object]:
        sent.append(command)
        answer = display_out if command.startswith("dumpsys display") else sf_out
        return answer if isinstance(answer, dict) else {"status": "observed", "value": answer}

    return shell, sent


def make_runner(payload: bytes, *, returncode: int = 0, stderr: bytes = b""):
    calls: list[list[str]] = []

    def runner(argv, **kwargs):
        calls.append(list(argv))
        assert kwargs["text"] is False and kwargs["timeout"] == shots.CAPTURE_TIMEOUT_SECONDS
        return SimpleNamespace(returncode=returncode, stdout=payload, stderr=stderr)

    return runner, calls


# --- surface_id -----------------------------------------------------------------------------------

def test_surface_id_matches_exact_virtual_display_and_sends_only_reads():
    shell, sent = fake_shell()
    assert shots.surface_id(shell, 19) == SF_17
    assert shots.surface_id(shell, 20) == SF_18
    assert sent[0] == shots.DISPLAY_QUERY
    assert sent[1] == shots.SURFACE_QUERY


def test_surface_id_handles_headerless_orderings_and_edid_less_hwc_display():
    headerless_primary_first = (
        f'mPrimaryDisplayDevice=Built-in Screen(local:1)\nDisplayInfo{{"Built-in Screen", displayId 0}}\n'
        f'mPrimaryDisplayDevice=scrcpy({UNIQUE_17})\nDisplayInfo{{"scrcpy", displayId 19}}\n'
    )
    headerless_info_first = (
        f'DisplayInfo{{"Built-in Screen", displayId 0}}\nmPrimaryDisplayDevice=Built-in Screen(local:1)\n'
        f'DisplayInfo{{"scrcpy", displayId 19}}\nmPrimaryDisplayDevice=scrcpy({UNIQUE_17})\n'
    )
    sf_no_edid = (
        "Display 1234567890123456789 (HWC display 0): no identification data\n"
        f'Display {SF_17} (Virtual display): displayName="scrcpy" uniqueId="{UNIQUE_17}"\n'
    )
    assert shots.surface_id(fake_shell(headerless_primary_first, sf_no_edid)[0], 19) == SF_17
    assert shots.surface_id(fake_shell(headerless_info_first, sf_no_edid)[0], 19) == SF_17


SAMSUNG_SF = f'Display 1 (HWC display 0): port=1 displayName=""\nDisplay {SF_17} (Virtual display): displayName="scrcpy"\n'
ONE_SCRCPY = DUMPSYS_DISPLAY.split("  Display 20:")[0]


def test_samsung_without_unique_ids_matches_the_only_display_of_that_name():
    assert shots.surface_id(fake_shell(ONE_SCRCPY, SAMSUNG_SF)[0], 19) == SF_17


@pytest.mark.parametrize("display_out, sf_out", [
    (DUMPSYS_DISPLAY, SAMSUNG_SF),  # two logical displays share the name
    (ONE_SCRCPY, SAMSUNG_SF + 'Display 9 (Virtual display): displayName="scrcpy"\n'),
    (ONE_SCRCPY, SAMSUNG_SF.replace("Virtual display", "HWC display 1")),
    (ONE_SCRCPY, SAMSUNG_SF + 'Display 9 (Virtual display): displayName="other" uniqueId="virtual:other"\n'),
])
def test_a_name_is_never_enough_when_anything_is_ambiguous(display_out, sf_out):
    with pytest.raises(DetectionError):
        shots.surface_id(fake_shell(display_out, sf_out)[0], 19)


@pytest.mark.parametrize("bad_display", [0, -1, True, "19"])
def test_surface_id_refuses_display_zero_or_invalid_id_without_contacting_phone(bad_display):
    shell, sent = fake_shell()
    with pytest.raises(DetectionError) as exc_info:
        shots.surface_id(shell, bad_display)  # type: ignore[arg-type]
    assert explicit_id(exc_info.value) == "desktop.picture_failed"
    assert sent == []


@pytest.mark.parametrize("display_out, sf_out", [
    # Logical display missing.
    ('Display 0:\n  mPrimaryDisplayDevice=Built-in Screen(local:1)\n  DisplayInfo{"Built-in Screen", displayId 0}\n', SF_DISPLAYS),
    # Primary device missing or null.
    ('Display 19:\n  mPrimaryDisplayDevice=null\n  DisplayInfo{"scrcpy", displayId 19}\n', SF_DISPLAYS),
    ('Display 19:\n  DisplayInfo{"scrcpy", displayId 19}\n', SF_DISPLAYS),
    # Missing DisplayInfo line.
    (f"Display 19:\n  mPrimaryDisplayDevice=scrcpy({UNIQUE_17})\n", SF_DISPLAYS),
    # Contradictory header vs DisplayInfo.
    (f'Display 0:\n  mPrimaryDisplayDevice=scrcpy({UNIQUE_17})\n  DisplayInfo{{"scrcpy", displayId 19}}\n', SF_DISPLAYS),
    # Duplicate logical display blocks for display 19.
    (
        (
            f'Display 19:\n  mPrimaryDisplayDevice=scrcpy({UNIQUE_17})\n  DisplayInfo{{"scrcpy", displayId 19}}\n'
            f'Display 19:\n  mPrimaryDisplayDevice=scrcpy({UNIQUE_17})\n  DisplayInfo{{"scrcpy", displayId 19}}\n'
        ),
        SF_DISPLAYS,
    ),
    # No matching uniqueId in SurfaceFlinger (and substring match must not count).
    (DUMPSYS_DISPLAY, f'Display {SF_17} (Virtual display): displayName="scrcpy" uniqueId="{UNIQUE_17}0"\n'),
    # More than one matching line in SurfaceFlinger.
    (
        DUMPSYS_DISPLAY,
        (
            f'Display {SF_17} (Virtual display): displayName="scrcpy" uniqueId="{UNIQUE_17}"\n'
            f'Display {SF_18} (Virtual display): displayName="scrcpy" uniqueId="{UNIQUE_17}"\n'
        ),
    ),
    # SurfaceFlinger lines in an unexpected form.
    (DUMPSYS_DISPLAY, "unexpected header line\n" + SF_DISPLAYS),
    (DUMPSYS_DISPLAY, f'Display {SF_17} (Virtual display): displayName="scrcpy" uniqueId={UNIQUE_17}\n'),
    (DUMPSYS_DISPLAY, f'Display {SF_17} (Virtual display): displayName="unterminated uniqueId="{UNIQUE_17}"\n'),
    (DUMPSYS_DISPLAY, f'Display {SF_17} (Virtual display): uniqueId="{UNIQUE_17}" uniqueId="{UNIQUE_17}"\n'),
    # Spoofed uniqueId inside displayName quotes must not match.
    (DUMPSYS_DISPLAY, f'Display 999 (HWC display 0): displayName="fake uniqueId={UNIQUE_17}"\n'),
    # Empty SurfaceFlinger output.
    (DUMPSYS_DISPLAY, "   \n"),
])
def test_surface_id_never_guesses_on_missing_duplicate_or_unexpected_output(display_out, sf_out):
    shell, _ = fake_shell(display_out, sf_out)
    with pytest.raises(DetectionError) as exc_info:
        shots.surface_id(shell, 19)
    assert explicit_id(exc_info.value) == "desktop.picture_failed"


@pytest.mark.parametrize("status, expected_id", [
    ("timeout", "device.unanswered"),
    ("unavailable", "device.unanswered"),
    ("failed", "device.unanswered"),
    ("denied", "device.command_denied"),
    ("missing", "desktop.picture_failed"),
    ("malformed", "desktop.picture_failed"),
])
def test_surface_id_maps_shell_query_failures(status, expected_id):
    shell, _ = fake_shell(display_out={"status": status, "value": None})
    with pytest.raises(DetectionError) as exc_info:
        shots.surface_id(shell, 19)
    assert explicit_id(exc_info.value) == expected_id
    if expected_id != "desktop.picture_failed":
        assert classify(exc_info.value) == expected_id


# --- save & crop ----------------------------------------------------------------------------------

def test_save_crops_strictly_to_window_bounds_excluding_wallpaper(tmp_path):
    # Bright red wallpaper outside the window; dark app window with bright content inside (40, 20, 240, 180).
    screen = Image.new("RGB", (320, 220), (220, 20, 20))
    draw = ImageDraw.Draw(screen)
    draw.rectangle((40, 20, 239, 179), fill=(18, 18, 22))
    draw.text((70, 90), "Hello desktop", fill=(240, 240, 240), font=ImageFont.load_default())
    runner, calls = make_runner(png_bytes(screen))

    target = tmp_path / "shots" / "left.png"
    result = shots.save(ADB, SERIAL, SF_17, (40, 20, 240, 180), target, runner=runner)

    assert calls == [[str(ADB), "-s", SERIAL, "exec-out", "screencap", "-p", "-d", SF_17]]
    assert result == {"path": str(target), "width": 200, "height": 160, "blank": False}
    with Image.open(target) as saved:
        assert saved.format == "PNG" and saved.size == (200, 160)
        # No wallpaper red pixel survived the crop.
        assert saved.getpixel((0, 0)) == (18, 18, 22)
        assert saved.getpixel((199, 159)) == (18, 18, 22)


def test_save_clips_partially_overlapping_bounds_to_image(tmp_path):
    screen = Image.new("RGB", (240, 180), (20, 20, 20))
    runner, _ = make_runner(png_bytes(screen))
    target = tmp_path / "clipped.png"
    result = shots.save(ADB, SERIAL, SF_17, (-10, 10, 210, 185), target, runner=runner)
    assert result == {"path": str(target), "width": 210, "height": 170, "blank": True}


def test_save_never_overwrites_an_existing_file(tmp_path):
    target = tmp_path / "existing.png"
    target.write_bytes(b"keep-me")
    runner, calls = make_runner(png_bytes(Image.new("RGB", (200, 200), (0, 0, 0))))

    with pytest.raises(DetectionError) as exc_info:
        shots.save(ADB, SERIAL, SF_17, (0, 0, 100, 100), target, runner=runner)
    assert explicit_id(exc_info.value) == "desktop.picture_failed"
    assert calls == [] and target.read_bytes() == b"keep-me"


@pytest.mark.parametrize("bounds", [
    (0, 0, 250, 100),   # wider than 200x160 image
    (0, 0, 100, 200),   # taller than 200x160 image
    (50, 20, 50, 100),  # zero width
    (60, 20, 50, 100),  # inverted width
    (220, 0, 260, 50),  # outside image -> empty after clipping
])
def test_save_refuses_image_smaller_than_bounds_or_empty_box(tmp_path, bounds):
    screen = Image.new("RGB", (200, 160), (0, 0, 0))
    runner, _ = make_runner(png_bytes(screen))
    target = tmp_path / "bad.png"
    with pytest.raises(DetectionError) as exc_info:
        shots.save(ADB, SERIAL, SF_17, bounds, target, runner=runner)
    assert explicit_id(exc_info.value) == "desktop.picture_failed"
    assert not target.exists()


def test_save_refuses_non_png_corrupt_png_and_oversized_capture(tmp_path, monkeypatch):
    target = tmp_path / "out.png"
    for bad_payload in (b"not a png at all", shots.PNG_SIGNATURE + b"truncated"):
        runner, _ = make_runner(bad_payload)
        with pytest.raises(DetectionError) as exc_info:
            shots.save(ADB, SERIAL, SF_17, (0, 0, 50, 50), target, runner=runner)
        assert explicit_id(exc_info.value) == "desktop.picture_failed"
        assert not target.exists()

    # Byte bound check.
    big_png = png_bytes(Image.new("RGB", (100, 100), (10, 20, 30)))
    monkeypatch.setattr(shots, "MAX_CAPTURE_BYTES", len(big_png) - 1)
    runner, _ = make_runner(big_png)
    with pytest.raises(DetectionError) as exc_info:
        shots.save(ADB, SERIAL, SF_17, (0, 0, 50, 50), target, runner=runner)
    assert explicit_id(exc_info.value) == "desktop.picture_failed"


def test_save_refuses_oversized_image_dimensions(tmp_path, monkeypatch):
    png = png_bytes(Image.new("RGB", (120, 120), (10, 20, 30)))
    monkeypatch.setattr(shots, "MAX_IMAGE_SIDE", 100)
    runner, _ = make_runner(png)
    with pytest.raises(DetectionError) as exc_info:
        shots.save(ADB, SERIAL, SF_17, (0, 0, 50, 50), tmp_path / "out.png", runner=runner)
    assert explicit_id(exc_info.value) == "desktop.picture_failed"


def test_save_bounded_popen_stops_oversized_stream(tmp_path, monkeypatch):
    # Exercise the real bounded reader path without touching adb.
    monkeypatch.setattr(shots, "MAX_CAPTURE_BYTES", 1024)
    killed = []

    class FakeProc:
        def __init__(self):
            self.stdout = io.BytesIO(b"x" * 10_000)
            self.stderr = io.BytesIO(b"")
            self.returncode = -9

        def kill(self):
            killed.append(True)

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(shots.subprocess, "Popen", lambda *a, **k: FakeProc())
    with pytest.raises(DetectionError) as exc_info:
        shots.save(ADB, SERIAL, SF_17, (0, 0, 50, 50), tmp_path / "out.png")
    assert explicit_id(exc_info.value) == "desktop.picture_failed"
    assert killed == [True]


def test_save_refuses_bad_serial_surface_and_timeout(tmp_path):
    target = tmp_path / "out.png"
    runner, calls = make_runner(b"")
    with pytest.raises(DetectionError) as bad_serial:
        shots.save(ADB, "-bad", SF_17, (0, 0, 50, 50), target, runner=runner)
    assert classify(bad_serial.value) == "input.serial_invalid" and calls == []

    with pytest.raises(DetectionError) as bad_surface:
        shots.save(ADB, SERIAL, "123;rm", (0, 0, 50, 50), target, runner=runner)
    assert explicit_id(bad_surface.value) == "desktop.picture_failed" and calls == []

    def timeout_runner(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    with pytest.raises(DetectionError) as timed_out:
        shots.save(ADB, SERIAL, SF_17, (0, 0, 50, 50), target, runner=timeout_runner)
    assert classify(timed_out.value) == "device.unanswered"


# --- blank detection ------------------------------------------------------------------------------

def test_blank_skips_title_bar_and_edges_and_accepts_minor_noise():
    # Colorful 48 px title bar and 8 px borders around a solid dark interior -> still blank.
    window = Image.new("RGB", (300, 220), (18, 18, 20))
    draw = ImageDraw.Draw(window)
    draw.rectangle((0, 0, 299, shots.TITLE_BAR_PX - 1), fill=(40, 120, 220))
    draw.rectangle((0, 0, shots.EDGE_PX - 1, 219), fill=(250, 250, 0))
    draw.rectangle((299 - shots.EDGE_PX + 1, 0, 299, 219), fill=(250, 250, 0))
    draw.rectangle((0, 219 - shots.EDGE_PX + 1, 299, 219), fill=(250, 250, 0))
    # Subtle +/-3 noise inside the window must stay blank.
    for x in range(20, 200, 4):
        window.putpixel((x, 100), (21, 18, 17))
    assert shots.is_blank(window) is True


def test_blank_is_false_for_dark_background_with_little_text():
    # Dark screen with only one short line of grey text must NOT be called blank.
    window = Image.new("RGB", (600, 400), (18, 18, 18))
    draw = ImageDraw.Draw(window)
    draw.text((40, 80), "No items yet", fill=(180, 180, 180), font=ImageFont.load_default())
    assert shots.is_blank(window) is False


def test_blank_handles_tiny_window_without_content_area():
    assert shots.is_blank(Image.new("RGB", (40, 40), (255, 0, 0))) is True


# --- sheet ----------------------------------------------------------------------------------------

def test_sheet_places_all_sizes_side_by_side_under_900px_high_with_labels(tmp_path):
    specs = [("left", (300, 1200), (30, 80, 160)), ("right", (300, 1200), (160, 80, 30)),
             ("center", (400, 900), (40, 140, 60)), ("full", (600, 1200), (120, 40, 140))]
    inputs: list[tuple[str, Path]] = []
    for label, size, color in specs:
        p = tmp_path / f"{label}.png"
        Image.new("RGB", size, color).save(p, format="PNG")
        inputs.append((label, p))

    out = tmp_path / "overview.png"
    returned = shots.sheet(inputs, out)
    assert returned == out and out.is_file()
    with Image.open(out) as overview:
        assert overview.format == "PNG"
        assert overview.height <= shots.SHEET_MAX_HEIGHT
        assert overview.width > overview.height
        # Header band above the images contains drawn label pixels (not solid background).
        header = overview.crop((0, 0, overview.width, 32))
        assert len(set(header.tobytes())) > 3


def test_sheet_does_not_upscale_small_shots_and_refuses_overwrite_or_empty(tmp_path):
    p = tmp_path / "small.png"
    Image.new("RGB", (120, 100), (50, 90, 130)).save(p, format="PNG")
    out = tmp_path / "sheet.png"
    shots.sheet([("\x1b[31mcenter\n", p)], out)
    with Image.open(out) as overview:
        assert overview.height < 200 and overview.width < 200

    with pytest.raises(DetectionError) as exists_exc:
        shots.sheet([("center", p)], out)
    assert explicit_id(exists_exc.value) == "desktop.picture_failed"

    with pytest.raises(DetectionError) as empty_exc:
        shots.sheet([], tmp_path / "empty.png")
    assert explicit_id(empty_exc.value) == "desktop.picture_failed"


# --- Pillow lazy import ---------------------------------------------------------------------------

def test_module_imports_without_pillow_and_fails_cleanly_when_missing(tmp_path, monkeypatch):
    # Importing desktop_shots in a clean interpreter must not load PIL.
    probe = subprocess.run(
        [sys.executable, "-c", "import sys, adapt_adb.desktop_shots; assert 'PIL' not in sys.modules"],
        capture_output=True, text=True, check=False, timeout=15,
    )
    assert probe.returncode == 0, probe.stderr

    real_import = builtins.__import__

    def block_pil(name, *args, **kwargs):
        if name == "PIL" or name.startswith("PIL."):
            raise ImportError("No module named 'PIL'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_pil)
    runner, calls = make_runner(b"")
    with pytest.raises(DetectionError) as exc_info:
        shots.save(ADB, SERIAL, SF_17, (0, 0, 50, 50), tmp_path / "no_pil.png", runner=runner)
    assert explicit_id(exc_info.value) == "desktop.picture_failed"
    assert "adapt-adb[mcp]" in str(exc_info.value) and calls == []
