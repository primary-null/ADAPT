"""`adapt compare`: find what changed between two pictures, or between two folders of pictures.

Works on files on your computer only. Two folders from `adapt desktop test` compare size by size.
"""
from __future__ import annotations

import io
import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import typer

from adapt_adb import desktop_shots
from adapt_adb.app_evidence import clean_device_text
from adapt_adb.device_state import DetectionError
from adapt_adb.failure_report import FailureContext, attach_failure, emit_failure

SIGNATURES = (desktop_shots.PNG_SIGNATURE, b"\xff\xd8\xff")
MAX_PICTURES = 64
MAX_REGIONS = 20
MAX_IGNORED = 32
TOLERANCE = 24  # Of 255. Smaller differences come from smoothing and compression.
CELL = 8  # Changes are grouped in cells of this many pixels.
REACH = 3  # Cells this close to each other belong to one change.
EXIT_CODES = {"same": 0, "different": 1, "refused": 2}
Box = tuple[int, int, int, int]


class CompareError(ValueError):
    failure_id = "files.compare_failed"


def parse_box(text: str) -> Box:
    """`X1,Y1,X2,Y2` in pixels, the right and bottom edges not included."""
    if not re.fullmatch(r"\d{1,5}(,\d{1,5}){3}", text):
        raise CompareError("Write each area to ignore as X1,Y1,X2,Y2 in pixels, for example 0,0,1080,90.")
    left, top, right, bottom = (int(part) for part in text.split(","))
    if left >= right or top >= bottom:
        raise CompareError("An area to ignore must end to the right of and below where it starts.")
    return left, top, right, bottom


def _name(path: Path) -> str:
    return clean_device_text(path.name, 120) or "picture"


def _load(path: Path) -> Any:
    Image, _, _, _ = _pil()
    try:
        if path.stat().st_size > desktop_shots.MAX_CAPTURE_BYTES:
            raise CompareError(f"{_name(path)} is larger than ADAPT's 64 MiB limit.")
        data = path.read_bytes()
    except OSError as exc:
        raise CompareError(f"ADAPT could not read {_name(path)}.") from exc
    if not data.startswith(SIGNATURES):
        raise CompareError(f"{_name(path)} is not a PNG or JPEG picture.")
    try:
        return desktop_shots._open_checked_image(data, Image, require_png=False)
    except DetectionError as exc:
        raise CompareError(f"{_name(path)} is damaged or too large to compare.") from exc


def _pil() -> tuple[Any, Any, Any, Any]:
    try:
        return desktop_shots._pil()
    except DetectionError as exc:
        raise CompareError("Comparing pictures needs Pillow on your computer. Install it with 'adapt-adb[mcp]'.") from exc


def _groups(cells: bytes, width: int, height: int) -> list[Box]:
    """Boxes, in cells, around changed cells that lie within REACH of each other."""
    left = {i for i, value in enumerate(cells) if value}
    near = [(dx, dy) for dy in range(-REACH, REACH + 1) for dx in range(-REACH, REACH + 1) if dx or dy]
    boxes = []
    while left:
        stack = [left.pop()]
        x1 = x2 = stack[0] % width
        y1 = y2 = stack[0] // width
        while stack:
            y, x = divmod(stack.pop(), width)
            x1, x2, y1, y2 = min(x1, x), max(x2, x), min(y1, y), max(y2, y)
            for dx, dy in near:
                spot = (y + dy) * width + x + dx
                if 0 <= x + dx < width and 0 <= y + dy < height and spot in left:
                    left.remove(spot)
                    stack.append(spot)
        boxes.append((x1, y1, x2 + 1, y2 + 1))
    return boxes


def difference(before: Any, after: Any, ignore: Sequence[Box] = ()) -> dict[str, Any]:
    """The changed share and areas of two pictures of the same size, the largest areas first."""
    _, ImageChops, _, _ = _pil()
    red, green, blue = ImageChops.difference(before, after).split()
    peak = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    mask = peak.point([0] * (TOLERANCE + 1) + [255] * (255 - TOLERANCE))
    for left, top, right, bottom in ignore:
        box = (left, top, min(right, mask.width), min(bottom, mask.height))
        if box[0] < box[2] and box[1] < box[3]:
            mask.paste(0, box)
    changed = mask.histogram()[255]
    cells = mask.reduce(CELL)
    areas = []
    for x1, y1, x2, y2 in _groups(cells.tobytes(), cells.width, cells.height):
        outer = (x1 * CELL, y1 * CELL, min(x2 * CELL, mask.width), min(y2 * CELL, mask.height))
        inner = mask.crop(outer).getbbox()
        areas.append((outer[0] + inner[0], outer[1] + inner[1], outer[0] + inner[2], outer[1] + inner[3]))
    areas.sort(key=lambda box: ((box[0] - box[2]) * (box[3] - box[1]), box[1], box[0]))
    return {"changed_percent": round(100 * changed / (mask.width * mask.height), 3),
            "areas": [list(box) for box in areas[:MAX_REGIONS]], "areas_total": len(areas)}


def _picture(before: Any, after: Any, areas: list[list[int]], target: Path) -> None:
    """Before and after beside each other, with every reported change outlined in both."""
    Image, _, ImageDraw, _ = _pil()
    gap = 24
    canvas = Image.new("RGB", (before.width + gap + after.width, max(before.height, after.height)), (24, 24, 28))
    canvas.paste(before, (0, 0))
    canvas.paste(after, (before.width + gap, 0))
    draw = ImageDraw.Draw(canvas)
    for left, top, right, bottom in areas:
        for shift, end in ((0, before.width), (before.width + gap, before.width + gap + after.width)):
            box = (max(shift, left + shift - 5), max(0, top - 5), min(end - 1, right + shift + 4), min(canvas.height - 1, bottom + 4))
            draw.rectangle(box, outline=(255, 48, 48), width=3)
    out = io.BytesIO()
    canvas.save(out, format="PNG")
    try:
        with target.open("xb") as stream:
            stream.write(out.getvalue())
    except OSError as exc:
        raise CompareError(f"ADAPT could not save {_name(target)}. Check the space and permissions there.") from exc


def _in_folder(folder: Path) -> dict[str, Path]:
    try:
        found = {item.name: item for item in folder.iterdir()
                 if item.suffix.lower() in {".png", ".jpg", ".jpeg"} and item.name != "overview.png" and item.is_file()}
    except OSError as exc:
        raise CompareError(f"ADAPT could not read the folder {_name(folder)}.") from exc
    if not found:
        raise CompareError(f"The folder {_name(folder)} holds no PNG or JPEG pictures.")
    if len(found) > MAX_PICTURES:
        raise CompareError(f"The folder {_name(folder)} holds more than {MAX_PICTURES} pictures.")
    return found


def _pairs(before: Path, after: Path) -> list[tuple[str, Path | None, Path | None]]:
    for path in (before, after):
        if not path.exists():
            raise CompareError(f"{_name(path)} does not exist.")
    if before.is_dir() != after.is_dir():
        raise CompareError("Give two pictures or two folders, not one of each.")
    if not before.is_dir():
        return [(after.name, before, after)]
    old, new = _in_folder(before), _in_folder(after)
    if not old.keys() & new.keys():
        raise CompareError("The two folders have no picture with the same name.")
    return [(name, old.get(name), new.get(name)) for name in sorted(old.keys() | new.keys())]


def compare(before: Path, after: Path, output: Path | None = None, ignore: Sequence[str] = ()) -> dict[str, Any]:
    """Compare two pictures, or the pictures with the same name in two folders."""
    report: dict[str, Any] = {"schema_version": 1, "device_access": False, "before": str(before), "after": str(after),
                              "output": str(output) if output else None, "pictures": []}
    try:
        if len(ignore) > MAX_IGNORED:
            raise CompareError(f"ADAPT can ignore at most {MAX_IGNORED} areas.")
        boxes = [parse_box(text) for text in ignore]
        if output is not None and os.path.lexists(output):
            raise CompareError("Choose a new output folder. That path already exists.")
        pairs = _pairs(before, after)
        _pil()
        if output is not None:
            try:
                output.mkdir(parents=True)
            except OSError as exc:
                raise CompareError("ADAPT could not create the output folder.") from exc
        for name, old, new in pairs:
            row: dict[str, Any] = {"name": clean_device_text(name, 120), "picture": None}
            report["pictures"].append(row)
            if old is None or new is None:
                row["status"] = "only_after" if old is None else "only_before"
                continue
            first, second = _load(old), _load(new)
            if first.size != second.size:
                row.update(status="size_changed", size_before=list(first.size), size_after=list(second.size))
                areas = []
            else:
                row.update(difference(first, second, boxes))
                areas = row["areas"]
                row["status"] = "different" if areas else "same"
            if output is not None and row["status"] != "same":
                target = output / f"{Path(name).stem}-changes.png"
                if target.exists():  # left.png and left.jpg in one folder
                    target = output / f"{name}-changes.png"
                _picture(first, second, areas, target)
                row["picture"] = str(target)
    except CompareError as exc:
        reason = clean_device_text(exc, 300)
        return attach_failure({**report, "status": "refused", "exit_code": 2, "summary": reason, "error": reason},
                              CompareError.failure_id, FailureContext.from_runtime(command="compare"))
    changed = sum(row["status"] != "same" for row in report["pictures"])
    status = "different" if changed else "same"
    total = len(report["pictures"])
    summary = f"{changed} of {total} pictures changed." if total > 1 else ("The picture changed." if changed else "")
    return {**report, "status": status, "exit_code": EXIT_CODES[status], "summary": summary or "Nothing visible changed."}


def _render(report: dict[str, Any]) -> str:
    lines = []
    for row in report["pictures"]:
        if row["status"] == "same":
            text = "no change"
        elif row["status"] == "different":
            count = row["areas_total"]
            text = f"{row['changed_percent']:g}% changed, in {count} {'place' if count == 1 else 'places'}"
        elif row["status"] == "size_changed":
            old, new = row["size_before"], row["size_after"]
            text = f"the size changed from {old[0]} x {old[1]} to {new[0]} x {new[1]}, so the contents were not compared"
        else:
            text = "only in the first folder" if row["status"] == "only_before" else "only in the second folder"
        lines.append(f"{row['name']}: {text}")
        lines += [f"  {box[2] - box[0]} x {box[3] - box[1]} at {box[0]}, {box[1]}" for box in row.get("areas", [])[:5]]
        if row.get("areas_total", 0) > 5:
            lines.append(f"  and {row['areas_total'] - 5} more")
    lines.append(report["summary"])
    if any(row["picture"] for row in report["pictures"]):
        lines.append(f"Pictures: {clean_device_text(report['output'], 500)}")
    return "\n".join(lines)


_BEFORE = typer.Argument(..., help="The older picture, or a folder of pictures.")
_AFTER = typer.Argument(..., help="The newer picture, or a folder of pictures.")
_OUTPUT = typer.Option(None, "--output", help="New folder for before and after pictures with the changes outlined.")
_IGNORE = typer.Option(None, "--ignore", help="Area to leave out, as X1,Y1,X2,Y2 in pixels, such as a clock. Repeatable.")


def compare_command(
    before: Path = _BEFORE,
    after: Path = _AFTER,
    output: Path | None = _OUTPUT,
    ignore: list[str] | None = _IGNORE,
    json_output: bool = typer.Option(False, "--json", help="Emit one JSON report."),
) -> None:
    """Show what changed between two pictures, or between two folders of pictures."""
    report = compare(before, after, output, ignore or [])
    if json_output:
        typer.echo(json.dumps(report, indent=2))
    elif report["status"] == "refused":
        typer.echo(report["summary"])
        emit_failure(CompareError.failure_id, FailureContext.from_runtime(command="compare"))
    else:
        typer.echo(_render(report))
    if report["exit_code"]:
        raise typer.Exit(report["exit_code"])
