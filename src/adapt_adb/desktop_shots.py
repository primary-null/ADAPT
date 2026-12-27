"""Capture, crop, check and lay out pictures of an app window on a virtual desktop.

Android's `screencap -p -d ID` takes SurfaceFlinger's display ID, not the logical display ID from
`dumpsys display`. This module matches the two by the virtual display's exact unique ID, crops each
picture to the app window so wallpaper and notifications are excluded, checks whether the window's
inside is blank, and arranges the pictures side by side into one overview sheet.

SurfaceFlinger display IDs: https://source.android.com/docs/core/graphics/surfaceflinger-windowmanager
`dumpsys` and `screencap`: https://developer.android.com/tools/dumpsys
"""
from __future__ import annotations

import io
import re
import subprocess
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from adapt_adb.app_evidence import clean_device_text
from adapt_adb.desktop_windows import Rect, Shell
from adapt_adb.device_state import DetectionError, validate_target
from adapt_adb.failure_report import query_failure_id, tagged
from adapt_adb.safety import validate_adb_args

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_CAPTURE_BYTES = 64 * 1024 * 1024  # 64 MiB
MAX_IMAGE_SIDE = 8192
MAX_IMAGE_PIXELS = 34_000_000
CAPTURE_TIMEOUT_SECONDS = 25

TITLE_BAR_PX = 48
EDGE_PX = 8
# Under 0.05% of inside pixels differing by >8/255 from the dominant color means blank; avoids flagging minimal dark UIs.
BLANK_COLOR_TOLERANCE = 8
BLANK_MAX_DIFF_SHARE = 0.0005

SHEET_MAX_HEIGHT = 900
SHEET_MAX_WIDTH = 16384
MAX_SHEET_SHOTS = 16
_SHEET_PAD = 16
_SHEET_BG = (24, 24, 28)
_SHEET_BORDER = (72, 72, 80)
_SHEET_LABEL = (240, 240, 240)

DISPLAY_QUERY = "dumpsys display | grep -E '^ *Display [0-9]+:|mDisplayId=|mPrimaryDisplayDevice=|DisplayInfo[{]'"
SURFACE_QUERY = "dumpsys SurfaceFlinger --display-id"

_DISPLAY_HEADER = re.compile(r"^ *Display (\d+):\s*$")
_DISPLAY_ID_FIELD = re.compile(r"^ *mDisplayId=(\d+)\s*$")
_PRIMARY_DEVICE = re.compile(r"^ *mPrimaryDisplayDevice=(.+?)\s*$")
_PRIMARY_UNIQUE = re.compile(r"^.+\(([^()\"\r\n\t]+)\)$")
_DISPLAY_INFO_ID = re.compile(r"\bDisplayInfo\{.*?\bdisplayId (\d+)\b")
_SURFACE_LINE = re.compile(r"^Display\s+([0-9]{1,32})\s+\(([^()]+)\):\s+(.+)$")
_SURFACE_PART = re.compile(r'([A-Za-z][A-Za-z0-9_]*)="([^"]*)"|([A-Za-z][A-Za-z0-9_]*)=([^\s"]+)|"[^"]*"|\S+')
_SURFACE_ID_RE = re.compile(r"[0-9]{1,32}")


def _pil() -> tuple[Any, Any, Any, Any]:
    """Import Pillow only when pictures are processed so a plain install starts without it."""
    try:
        from PIL import Image, ImageChops, ImageDraw, ImageFont
    except ImportError as exc:
        raise tagged(
            DetectionError("Desktop pictures need Pillow on your computer. Install it with 'adapt-adb[mcp]'."),
            "desktop.picture_failed",
        ) from exc
    return Image, ImageChops, ImageDraw, ImageFont


def _fail(message: str, failure_id: str = "desktop.picture_failed") -> DetectionError:
    return tagged(DetectionError(message), failure_id)


def parse_display_unique_id(text: str, display: int) -> str:
    """The unique ID of logical display `display` from `dumpsys display`; refuses any ambiguity."""
    if type(display) is not int or display <= 0:
        raise _fail("Choose a positive virtual display ID, never the phone's own screen.")
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    def start(header_id: int | None) -> dict[str, Any]:
        block: dict[str, Any] = {"header_id": header_id, "primary": [], "info_ids": set()}
        blocks.append(block)
        return block

    for line in text.splitlines():
        if match := _DISPLAY_HEADER.fullmatch(line):
            current = start(int(match[1]))
        elif match := _DISPLAY_ID_FIELD.fullmatch(line):
            did = int(match[1])
            if not (current and current["header_id"] == did and not current["primary"] and not current["info_ids"]):
                current = start(did)
        elif match := _PRIMARY_DEVICE.fullmatch(line):
            if current is None or (current["header_id"] is None and current["primary"] and current["info_ids"]):
                current = start(None)
            uid_match = _PRIMARY_UNIQUE.fullmatch(match[1])
            uid = uid_match[1] if uid_match and uid_match[1] == uid_match[1].strip() else ""
            if uid and any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in uid):
                uid = ""
            current["primary"].append(uid)
        elif match := _DISPLAY_INFO_ID.search(line):
            did = int(match[1])
            if current is None or (current["header_id"] is None and current["info_ids"] and did not in current["info_ids"]):
                current = start(None)
            current["info_ids"].add(did)

    found: list[str] = []
    for block in blocks:
        if not block["primary"] and not block["info_ids"]:
            continue
        ids = set(block["info_ids"])
        if block["header_id"] is not None:
            ids.add(block["header_id"])
        if display not in ids:
            continue
        if len(ids) != 1 or display not in block["info_ids"] or len(block["primary"]) != 1 or not block["primary"][0]:
            raise _fail(f"The phone's display dump did not give one clear unique ID for display {display}.")
        found.append(block["primary"][0])

    if len(found) != 1:
        raise _fail(f"ADAPT could not match display {display} to a single virtual display unique ID.")
    return found[0]


def parse_surface_id(text: str, unique_id: str, only_name: str | None = None) -> str:
    """The SurfaceFlinger display ID whose `uniqueId` matches `unique_id` exactly.

    Samsung prints no unique IDs at all. Then `only_name`, a name just one of the phone's displays has,
    must fit exactly one virtual display.
    """
    if not unique_id or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in unique_id):
        raise _fail("The virtual display unique ID was empty or malformed.")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        raise _fail("SurfaceFlinger returned no display IDs.")
    matches: list[str] = []
    named: list[str] = []
    any_uid = False
    for line in lines:
        parsed = _SURFACE_LINE.fullmatch(line)
        if not parsed or parsed[3].count('"') % 2 != 0:
            raise _fail("SurfaceFlinger printed its display list in a form ADAPT does not recognize.")
        sf_id, tail = parsed[1], parsed[3]
        seen_uids: list[str] = []
        names: list[str] = []
        for token in _SURFACE_PART.finditer(tail):
            if token[1] == "uniqueId":
                seen_uids.append(token[2])
            elif token[1] == "displayName":
                names.append(token[2])
            elif token[3] == "uniqueId":
                raise _fail("SurfaceFlinger printed a uniqueId in a form ADAPT does not recognize.")
        if len(seen_uids) > 1:
            raise _fail("SurfaceFlinger listed more than one uniqueId on a display line.")
        any_uid = any_uid or bool(seen_uids)
        if seen_uids and seen_uids[0] == unique_id:
            matches.append(sf_id)
        if only_name and parsed[2] == "Virtual display" and names == [only_name]:
            named.append(sf_id)
    if not any_uid:
        matches = named
    if len(matches) != 1:
        raise _fail("ADAPT could not match the virtual display to a single SurfaceFlinger display ID.")
    return matches[0]


def surface_id(shell: Shell, display: int) -> str:
    """Resolve a logical virtual display ID to its exact SurfaceFlinger display ID."""
    if type(display) is not int or display <= 0:
        raise _fail("Choose a positive virtual display ID, never the phone's own screen.")
    displays = shell(DISPLAY_QUERY)
    if displays.get("status") != "observed" or not displays.get("value"):
        raise _fail(
            "The phone did not report its logical displays.",
            query_failure_id(displays.get("status"), "desktop.picture_failed"),
        )
    unique_id = parse_display_unique_id(displays["value"], display)
    surfaces = shell(SURFACE_QUERY)
    if surfaces.get("status") != "observed" or not surfaces.get("value"):
        raise _fail(
            "The phone did not report its SurfaceFlinger display IDs.",
            query_failure_id(surfaces.get("status"), "desktop.picture_failed"),
        )
    devices = re.findall(r"(?m)^ *mPrimaryDisplayDevice=(.+)\(([^()\r\n]+)\)\s*$", displays["value"])
    name = next((name for name, uid in devices if uid == unique_id), None)
    return parse_surface_id(surfaces["value"], unique_id, name if [n for n, _ in devices].count(name) == 1 else None)


def _check_bounds(bounds: Rect) -> Rect:
    if not isinstance(bounds, (tuple, list)) or len(bounds) != 4 or any(type(v) is not int for v in bounds):
        raise _fail("Window bounds must be four integer pixel coordinates.")
    left, top, right, bottom = bounds
    if right <= left or bottom <= top:
        raise _fail("Window bounds must have positive width and height.")
    return left, top, right, bottom


def _check_new_target(target: Path) -> Path:
    path = Path(target)
    if path.exists() or path.is_symlink():
        raise _fail(f"{path.name} already exists, so ADAPT did not overwrite it.")
    return path


def _write_exclusive(target: Path, data: bytes) -> Path:
    path = _check_new_target(target)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as handle:
            handle.write(data)
    except FileExistsError as exc:
        raise _fail(f"{path.name} already exists, so ADAPT did not overwrite it.") from exc
    except OSError as exc:
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass
        raise _fail(f"ADAPT could not write {path.name} on your computer.") from exc
    return path


def _read_stream(stream: Any, limit: int, box: list[Any], on_overflow: Callable[[], None] | None = None) -> None:
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = stream.read(min(65536, limit + 1 - total))
            if not chunk:
                box.extend((b"".join(chunks), False))
                return
            total += len(chunk)
            if total > limit:
                box.extend((b"", True))
                if on_overflow is not None:
                    on_overflow()
                return
            chunks.append(chunk)
    except OSError:
        box.extend((b"", False))


def _capture_png(adb: Path, serial: str, surface: str, runner: Any) -> bytes:
    argv = [str(adb), "-s", serial, "exec-out", "screencap", "-p", "-d", surface]
    validate_adb_args(argv[1:])
    if runner is not None:
        try:
            proc = runner(argv, capture_output=True, text=False, check=False, timeout=CAPTURE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired as exc:
            raise _fail("Taking the desktop picture timed out.", "device.unanswered") from exc
        except OSError as exc:
            raise _fail("ADAPT could not run adb to take the desktop picture.", "device.unanswered") from exc
        raw = proc.stdout if isinstance(proc.stdout, bytes) else (proc.stdout or "").encode("latin1")
        if len(raw) > MAX_CAPTURE_BYTES:
            raise _fail("The desktop picture was larger than ADAPT's 64 MiB limit.")
        if proc.returncode != 0 or not raw:
            raise _fail("The phone did not return a picture of the desktop display.")
        return raw

    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise _fail("ADAPT could not run adb to take the desktop picture.", "device.unanswered") from exc
    out_box: list[Any] = []
    err_box: list[Any] = []
    out_thread = threading.Thread(target=_read_stream, args=(proc.stdout, MAX_CAPTURE_BYTES, out_box, proc.kill), daemon=True)
    err_thread = threading.Thread(target=_read_stream, args=(proc.stderr, 65536, err_box), daemon=True)
    out_thread.start()
    err_thread.start()
    try:
        proc.wait(timeout=CAPTURE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.wait(timeout=5)
        raise _fail("Taking the desktop picture timed out.", "device.unanswered") from exc
    finally:
        out_thread.join(timeout=5)
        err_thread.join(timeout=2)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
    raw, overflowed = out_box if len(out_box) == 2 else (b"", False)
    if overflowed:
        raise _fail("The desktop picture was larger than ADAPT's 64 MiB limit.")
    if proc.returncode != 0 or not raw:
        raise _fail("The phone did not return a picture of the desktop display.")
    return raw


def is_blank(image: Any) -> bool:
    """True when the window's inside (below the title bar and inside the edges) is practically one color."""
    Image, ImageChops, _, _ = _pil()
    rgb = image.convert("RGB")
    width, height = rgb.size
    if width <= 2 * EDGE_PX or height <= TITLE_BAR_PX + EDGE_PX:
        return True
    inside = rgb.crop((EDGE_PX, TITLE_BAR_PX, width - EDGE_PX, height - EDGE_PX))
    resample = getattr(Image, "Resampling", Image).NEAREST
    sample = inside.resize((min(inside.width, 128), min(inside.height, 128)), resample)
    data = sample.tobytes()
    dominant = Counter(zip(data[0::3], data[1::3], data[2::3])).most_common(1)[0][0]
    diff = ImageChops.difference(inside, Image.new("RGB", inside.size, dominant))
    red, green, blue = diff.split()
    peak = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    differing = sum(peak.histogram()[BLANK_COLOR_TOLERANCE + 1:])
    return (differing / (inside.width * inside.height)) <= BLANK_MAX_DIFF_SHARE


def _open_checked_image(data: bytes, Image: Any, *, require_png: bool = True) -> Any:
    if len(data) > MAX_CAPTURE_BYTES:
        raise _fail("The picture was larger than ADAPT's 64 MiB limit.")
    if require_png and not data.startswith(PNG_SIGNATURE):
        raise _fail("The phone's picture was not a PNG file.")
    try:
        with Image.open(io.BytesIO(data)) as img:
            if require_png and img.format != "PNG":
                raise _fail("The phone's picture was not a PNG file.")
            width, height = img.size
            if width <= 0 or height <= 0 or width > MAX_IMAGE_SIDE or height > MAX_IMAGE_SIDE or width * height > MAX_IMAGE_PIXELS:
                raise _fail("The picture's dimensions are outside ADAPT's safe limits.")
            return img.convert("RGB")
    except DetectionError:
        raise
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise _fail("The picture could not be decoded as a valid image.") from exc


def save(
    adb: Path,
    serial: str,
    surface: str,
    bounds: Rect,
    target: Path,
    *,
    runner: Any = None,
) -> dict[str, Any]:
    """Capture one virtual display, crop to `bounds`, write a new PNG to `target`, and report its size and blankness."""
    validate_target(serial)
    if not isinstance(surface, str) or not _SURFACE_ID_RE.fullmatch(surface):
        raise _fail("SurfaceFlinger display ID must be digits only.")
    left, top, right, bottom = _check_bounds(bounds)
    path = _check_new_target(target)
    Image, _, _, _ = _pil()

    raw = _capture_png(Path(adb), serial, surface, runner)
    image = _open_checked_image(raw, Image, require_png=True)
    if image.width < right - left or image.height < bottom - top:
        raise _fail("The captured picture is smaller than the app window.")
    box = (max(0, left), max(0, top), min(image.width, right), min(image.height, bottom))
    if box[2] <= box[0] or box[3] <= box[1]:
        raise _fail("The app window bounds do not overlap the captured picture.")

    cropped = image.crop(box)
    blank = is_blank(cropped)
    out = io.BytesIO()
    cropped.save(out, format="PNG")
    _write_exclusive(path, out.getvalue())
    return {"path": str(path), "width": cropped.width, "height": cropped.height, "blank": blank}


def sheet(shots: Sequence[tuple[str, Path]], target: Path) -> Path:
    """Combine labelled window pictures side by side into one PNG at most 900 px high."""
    if not shots:
        raise _fail("At least one picture is needed to build an overview sheet.")
    if len(shots) > MAX_SHEET_SHOTS:
        raise _fail(f"An overview sheet accepts at most {MAX_SHEET_SHOTS} pictures.")
    path = _check_new_target(target)
    Image, _, ImageDraw, ImageFont = _pil()

    loaded: list[tuple[str, Any]] = []
    for raw_label, shot_path in shots:
        source = Path(shot_path)
        try:
            size = source.stat().st_size
            if not source.is_file() or size > MAX_CAPTURE_BYTES:
                raise _fail(f"{source.name} could not be read as a picture.")
            data = source.read_bytes()
        except DetectionError:
            raise
        except OSError as exc:
            raise _fail(f"{source.name} could not be read from your computer.") from exc
        loaded.append((clean_device_text(raw_label, limit=80) or "window", _open_checked_image(data, Image, require_png=False)))

    font = ImageFont.load_default()
    probe_draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    label_boxes = [probe_draw.textbbox((0, 0), label, font=font) for label, _ in loaded]
    sample_box = probe_draw.textbbox((0, 0), "Ag", font=font)
    label_height = max([max(1, sample_box[3] - sample_box[1]), *(max(1, box[3] - box[1]) for box in label_boxes)])
    header_height = label_height + 12
    avail_height = SHEET_MAX_HEIGHT - 2 * _SHEET_PAD - header_height

    max_height = max(img.height for _, img in loaded)
    scale = min(1.0, avail_height / max_height)
    label_widths = [max(1, box[2] - box[0]) for box in label_boxes]
    # Keep total sheet width bounded as well as total height.
    fixed_gaps = _SHEET_PAD * (len(loaded) + 1)
    scaled_widths = [max(1, int(img.width * scale)) for _, img in loaded]
    total_img_width = sum(max(w, lw) for w, lw in zip(scaled_widths, label_widths))
    if fixed_gaps + total_img_width > SHEET_MAX_WIDTH:
        avail_width = max(len(loaded), SHEET_MAX_WIDTH - fixed_gaps)
        width_scale = avail_width / max(1, sum(img.width for _, img in loaded))
        scale = min(scale, width_scale)

    resample = getattr(Image, "Resampling", Image).LANCZOS
    tiles: list[tuple[str, Any, int]] = []
    for (label, img), label_w in zip(loaded, label_widths):
        if scale < 1.0:
            new_w = max(1, int(img.width * scale))
            new_h = min(avail_height, max(1, int(img.height * scale)))
            scaled = img.resize((new_w, new_h), resample)
        else:
            scaled = img
        tiles.append((label, scaled, max(scaled.width, label_w)))

    canvas_w = _SHEET_PAD * (len(tiles) + 1) + sum(col_w for _, _, col_w in tiles)
    canvas_h = 2 * _SHEET_PAD + header_height + max(img.height for _, img, _ in tiles)
    canvas = Image.new("RGB", (canvas_w, canvas_h), _SHEET_BG)
    draw = ImageDraw.Draw(canvas)

    x = _SHEET_PAD
    img_y = _SHEET_PAD + header_height
    for label, img, col_w in tiles:
        draw.text((x, _SHEET_PAD), label, fill=_SHEET_LABEL, font=font)
        canvas.paste(img, (x, img_y))
        draw.rectangle((x - 1, img_y - 1, x + img.width, img_y + img.height), outline=_SHEET_BORDER)
        x += col_w + _SHEET_PAD

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return _write_exclusive(path, out.getvalue())
