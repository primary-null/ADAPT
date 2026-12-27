"""Capture and scale device screenshots via `adb exec-out screencap -p`."""

from __future__ import annotations

import base64
import io
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# The longest side of a `region` image. A region that fits keeps every pixel.
MAX_REGION_SIDE = 1568
MIN_REGION_SIDE = 16
MAX_BURST = 8
MAX_BURST_INTERVAL_MS = 2000
MAX_BURST_BYTES = 96 * 1024 * 1024
_BURST_CANCEL_POLL_S = 0.05
# Two pictures are compared as small grey copies this wide, without the status bar's part of the
# height: its clock and network speed change on a screen that stands still.
_GREY_WIDTH = 108
_STATUS_BAR_PART = 0.04
# A cell counts as changed from this difference (of 255); a blinking text cursor changes a few cells.
_CELL_DIFFERENCE = 12
_CELLS_ALLOWED = 8


class RegionError(ValueError):
    """The region is not inside the picture."""

    failure_id = "mcp.invalid_params"


class BurstError(ValueError):
    """The burst count or interval is outside the allowed range."""

    failure_id = "mcp.invalid_params"


class BurstCancelled(Exception):
    """The burst stopped because the caller cancelled it. The result is never sent, so this guide is only a fallback."""

    failure_id = "internal.unclassified"


@dataclass(frozen=True)
class Shot:
    b64: str
    meta: dict[str, Any]
    grey: tuple[tuple[int, int], bytes]


def same_picture(first: Shot, second: Shot) -> bool:
    """Whether two screenshots show the same, apart from the status bar and a blinking cursor."""
    if first.grey[0] != second.grey[0]:
        return False
    changed = sum(1 for a, b in zip(first.grey[1], second.grey[1]) if abs(a - b) > _CELL_DIFFERENCE)
    return changed <= _CELLS_ALLOWED


def _grey(image: Any) -> tuple[tuple[int, int], bytes]:
    from PIL import Image

    width, height = image.size
    size = (_GREY_WIDTH, max(1, round(height * _GREY_WIDTH / width)))
    small = image.convert("L").resize(size, getattr(Image, "Resampling", Image).BOX)
    return size, small.tobytes()[round(size[1] * _STATUS_BAR_PART) * size[0]:]


def crop_png_to_jpeg(png_bytes: bytes, region: list[int], quality: int = 80) -> tuple[bytes, dict[str, Any]]:
    """The part `[x1, y1, x2, y2]` of a picture at full resolution, or scaled to `MAX_REGION_SIDE`."""
    from PIL import Image

    with Image.open(io.BytesIO(png_bytes)) as img:
        x1, y1, x2, y2 = region
        width, height = img.size
        if not (0 <= x1 and 0 <= y1 and x2 <= width and y2 <= height and x2 - x1 >= MIN_REGION_SIDE and y2 - y1 >= MIN_REGION_SIDE):
            raise RegionError(f"`region` must be [x1, y1, x2, y2] inside the {width} x {height} pixel screen and at least "
                              f"{MIN_REGION_SIDE} pixels wide and high.")
        part = img.convert("RGB").crop((x1, y1, x2, y2))
        scale = min(1.0, MAX_REGION_SIDE / max(part.size))
        if scale < 1:
            part = part.resize((max(1, round(part.width * scale)), max(1, round(part.height * scale))),
                               getattr(Image, "Resampling", Image).LANCZOS)
        out = io.BytesIO()
        # Without colour subsampling, so thin coloured text stays readable.
        part.save(out, format="JPEG", quality=max(40, min(int(quality), 90)), subsampling=0)
        return out.getvalue(), {"width": part.width, "height": part.height, "region": list(region),
                                "scale": round(scale, 4), "screen": [width, height]}


def scale_png_to_jpeg(
    png_bytes: bytes,
    max_dimension: int = 1024,
    quality: int = 80,
) -> tuple[bytes, int, int, int]:
    """Decode raw PNG bytes, scale longest side to <= max_dimension, and encode as JPEG.

    Returns (jpeg_bytes, width, height, clamped_max_dimension).
    """
    # Only the `mcp` extra installs Pillow, and other commands load this module too.
    from PIL import Image

    clamped_max = max(256, min(int(max_dimension), 1280))
    clamped_quality = max(40, min(int(quality), 90))

    with Image.open(io.BytesIO(png_bytes)) as img:
        rgb = img.convert("RGB")
        width, height = rgb.size
        longest = max(width, height)
        if longest > clamped_max:
            scale = clamped_max / float(longest)
            new_width = max(1, round(width * scale))
            new_height = max(1, round(height * scale))
            resample = getattr(Image, "Resampling", Image).LANCZOS
            rgb = rgb.resize((new_width, new_height), resample)
        else:
            new_width, new_height = width, height

        out = io.BytesIO()
        rgb.save(out, format="JPEG", quality=clamped_quality)
        return out.getvalue(), new_width, new_height, clamped_max


def _encode_png(
    raw_out: bytes,
    max_dimension: int,
    quality: int,
    region: list[int] | None,
) -> tuple[str, dict[str, Any]]:
    if region is not None:
        jpeg, region_meta = crop_png_to_jpeg(raw_out, region, quality)
        return base64.b64encode(jpeg).decode("ascii"), region_meta
    return _scaled(raw_out, max_dimension, quality)


def capture_screenshot_jpeg(
    adb_path: Path,
    serial: str,
    max_dimension: int = 1024,
    quality: int = 80,
    runner: Any = subprocess.run,
    region: list[int] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Run `adb -s <serial> exec-out screencap -p` in binary mode and scale to JPEG.

    Returns (base64_jpeg_string, metadata_dict). With `region`, only that part of the screen.
    """
    raw_out = _capture_png(adb_path, serial, runner)
    return _encode_png(raw_out, max_dimension, quality, region)


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _wait_until(
    target: float,
    clock: Callable[[], float],
    wait: Callable[[float], Any],
    cancelled: Callable[[], bool] | None,
) -> None:
    remaining = target - float(clock())
    if remaining <= 1e-9:
        return
    if cancelled is None:
        wait(remaining)
        return
    while remaining > 1e-9:
        if cancelled():
            raise BurstCancelled("Burst capture cancelled.")
        step = min(remaining, _BURST_CANCEL_POLL_S)
        before = float(clock())
        wait(step)
        after = float(clock())
        if after > before:
            remaining = target - after
        else:
            remaining -= step
    if cancelled():
        raise BurstCancelled("Burst capture cancelled.")


def capture_burst(
    adb_path: Path,
    serial: str,
    count: int,
    interval_ms: int = 0,
    max_dimension: int = 1024,
    quality: int = 80,
    runner: Any = subprocess.run,
    region: list[int] | None = None,
    clock: Callable[[], float] = time.monotonic,
    wait: Callable[[float], Any] = time.sleep,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Capture 2..MAX_BURST PNGs in a tight loop, then decode, crop and scale them to JPEG.

    `interval_ms` is the target time between capture starts; slow captures continue immediately.
    """
    if not _is_plain_int(count) or not (2 <= count <= MAX_BURST):
        raise BurstError(f"`count` must be an integer from 2 to {MAX_BURST}.")
    if not _is_plain_int(interval_ms) or not (0 <= interval_ms <= MAX_BURST_INTERVAL_MS):
        raise BurstError(f"`interval_ms` must be an integer from 0 to {MAX_BURST_INTERVAL_MS}.")

    captured: list[tuple[bytes, int, int]] = []
    total_bytes = 0
    first_start: float | None = None
    stopped: str | None = None
    interval_s = interval_ms / 1000.0

    for idx in range(count):
        if cancelled is not None and cancelled():
            raise BurstCancelled("Burst capture cancelled.")

        start = float(clock())
        if first_start is None:
            first_start = start

        try:
            raw_out = _capture_png(adb_path, serial, runner)
        except Exception as exc:
            if (cancelled is not None and cancelled()) or type(exc).__name__ == "CallCancelled":
                raise BurstCancelled("Burst capture cancelled.") from exc
            if any(cls.__name__ in {"SafetyError", "UnsafeAdbServerError"} for cls in type(exc).__mro__):
                raise
            if not captured:
                raise
            stopped = "capture_failed"
            break

        end = float(clock())
        if total_bytes + len(raw_out) > MAX_BURST_BYTES:
            stopped = "size_limit"
            break

        total_bytes += len(raw_out)
        at_ms = max(0, round((start - first_start) * 1000))
        took_ms = max(0, round((end - start) * 1000))
        captured.append((raw_out, at_ms, took_ms))

        if idx + 1 < count and interval_s > 0:
            _wait_until(start + interval_s, clock, wait, cancelled)

    images: list[str] = []
    shots_meta: list[dict[str, Any]] = []
    for raw_out, at_ms, took_ms in captured:
        b64, shot_meta = _encode_png(raw_out, max_dimension, quality, region)
        images.append(b64)
        shots_meta.append({"at_ms": at_ms, "took_ms": took_ms, **shot_meta})

    meta: dict[str, Any] = {
        "count": len(images),
        "shots": shots_meta,
        "requested_interval_ms": interval_ms,
    }
    if stopped is not None:
        meta["stopped"] = stopped
    return images, meta


def capture_shot(adb_path: Path, serial: str, max_dimension: int = 1024, quality: int = 80, runner: Any = subprocess.run) -> Shot:
    """A screenshot together with the small grey copy `same_picture` compares."""
    from PIL import Image

    raw_out = _capture_png(adb_path, serial, runner)
    with Image.open(io.BytesIO(raw_out)) as img:
        grey = _grey(img)
    return Shot(*_scaled(raw_out, max_dimension, quality), grey)


def _capture_png(adb_path: Path, serial: str, runner: Any) -> bytes:
    if not serial:
        raise ValueError("Target device serial is required for screenshot.")

    proc = runner(
        [str(adb_path), "-s", serial, "exec-out", "screencap", "-p"],
        capture_output=True,
        text=False,
        check=False,
        timeout=25,
    )
    raw_out = proc.stdout if isinstance(proc.stdout, bytes) else (proc.stdout or "").encode("latin1")
    if proc.returncode != 0 or not raw_out:
        err_bytes = proc.stderr if isinstance(proc.stderr, bytes) else (proc.stderr or "").encode("utf-8", errors="replace")
        err_msg = err_bytes.decode("utf-8", errors="replace").strip() or "screencap failed"
        raise RuntimeError(err_msg)
    return raw_out


def _scaled(raw_out: bytes, max_dimension: int, quality: int) -> tuple[str, dict[str, Any]]:
    jpeg_bytes, width, height, clamped_max = scale_png_to_jpeg(
        raw_out,
        max_dimension=max_dimension,
        quality=quality,
    )
    b64_data = base64.b64encode(jpeg_bytes).decode("ascii")
    meta = {
        "width": width,
        "height": height,
        "max_dimension": clamped_max,
    }
    return b64_data, meta
