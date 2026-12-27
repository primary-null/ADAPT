"""`adapt compare` on small made-up pictures. No phone is involved."""
from __future__ import annotations

import json

import pytest
from PIL import Image, ImageDraw
from typer.testing import CliRunner

from adapt_adb import picture_compare as pc
from adapt_adb.cli import app


def make(path, *boxes, size=(400, 300), color=(200, 30, 30)):
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", size, (20, 20, 20))
    for box in boxes:
        ImageDraw.Draw(image).rectangle((box[0], box[1], box[2] - 1, box[3] - 1), fill=color)
    image.save(path)
    return path


def test_equal_pictures_are_the_same(tmp_path):
    report = pc.compare(make(tmp_path / "a.png"), make(tmp_path / "b.png"), tmp_path / "out")
    assert (report["status"], report["exit_code"], report["summary"]) == ("same", 0, "Nothing visible changed.")
    assert report["pictures"][0]["picture"] is None and report["device_access"] is False


def test_separate_changes_are_exact_and_the_largest_comes_first(tmp_path):
    small, large = (10, 12, 15, 17), (203, 101, 300, 190)
    report = pc.compare(make(tmp_path / "a.png"), make(tmp_path / "b.png", small, large))
    row = report["pictures"][0]
    assert report["exit_code"] == 1 and row["areas"] == [list(large), list(small)] and row["areas_total"] == 2
    assert row["changed_percent"] == round(100 * (25 + 97 * 89) / 120000, 3)


def test_one_changed_pixel_in_the_last_corner_is_found(tmp_path):
    corner = (398, 298, 399, 299)
    row = pc.compare(make(tmp_path / "a.png", size=(399, 299)), make(tmp_path / "b.png", corner, size=(399, 299)))["pictures"][0]
    assert row["areas"] == [list(corner)]


def test_close_changes_are_one_place_and_faint_ones_do_not_count(tmp_path):
    plain = make(tmp_path / "a.png")
    word = make(tmp_path / "b.png", (40, 40, 50, 52), (56, 40, 66, 52))
    assert pc.compare(plain, word)["pictures"][0]["areas"] == [[40, 40, 66, 52]]
    level = 20 + pc.TOLERANCE
    assert pc.compare(plain, make(tmp_path / "c.png", (0, 0, 50, 50), color=(level,) * 3))["status"] == "same"
    assert pc.compare(plain, make(tmp_path / "d.png", (0, 0, 50, 50), color=(20, 20, level + 1)))["status"] == "different"


def test_ignored_area_hides_only_what_is_inside_it(tmp_path):
    before, after = make(tmp_path / "a.png"), make(tmp_path / "b.png", (0, 0, 60, 20))
    assert pc.compare(before, after, ignore=["0,0,60,20"])["status"] == "same"
    assert pc.compare(before, after, ignore=["0,0,50,9000"])["pictures"][0]["areas"] == [[50, 0, 60, 20]]
    assert pc.compare(before, after, ignore=["5000,5000,6000,6000"])["status"] == "different"


def test_folders_match_by_name_and_skip_the_overview(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    for folder in (old, new):
        make(folder / "left.png")
        (folder / "report.json").write_text("{}")
    make(old / "overview.png")
    make(new / "overview.png", (0, 0, 90, 90))
    make(old / "full.png")
    make(new / "full.png", size=(500, 300))
    make(old / "right.png")
    make(new / "center.png")
    report = pc.compare(old, new, tmp_path / "out")
    assert {row["name"]: row["status"] for row in report["pictures"]} == {
        "left.png": "same", "full.png": "size_changed", "right.png": "only_before", "center.png": "only_after"}
    assert report["summary"] == "3 of 4 pictures changed."
    assert [item.name for item in (tmp_path / "out").iterdir()] == ["full-changes.png"]


def test_equal_names_with_other_endings_both_get_a_picture(tmp_path):
    for name in ("left.jpg", "left.png"):
        make(tmp_path / "old" / name)
        make(tmp_path / "new" / name, (0, 0, 90, 90))
    pc.compare(tmp_path / "old", tmp_path / "new", tmp_path / "out")
    assert {item.name for item in (tmp_path / "out").iterdir()} == {"left-changes.png", "left.png-changes.png"}


def test_the_change_picture_outlines_both_sides_and_keeps_the_originals(tmp_path):
    before, after = make(tmp_path / "a.png"), make(tmp_path / "b.png", (100, 100, 140, 140))
    kept = before.read_bytes(), after.read_bytes()
    target = pc.compare(before, after, tmp_path / "out")["pictures"][0]["picture"]
    with Image.open(target) as image:
        assert image.size == (824, 300)
        assert image.getpixel((96, 120)) == image.getpixel((96 + 424, 120)) == (255, 48, 48)
        assert image.getpixel((120, 120)) == (20, 20, 20) and image.getpixel((544, 120)) == (200, 30, 30)
    assert (before.read_bytes(), after.read_bytes()) == kept


@pytest.mark.parametrize("problem", ["missing", "mixed", "text", "damaged", "empty", "no_match", "exists", "ignore", "backwards"])
def test_refusals_explain_themselves_and_write_nothing(tmp_path, problem):
    before, after, out, ignore = make(tmp_path / "a" / "x.png"), make(tmp_path / "b" / "x.png"), tmp_path / "out", []
    if problem == "missing":
        after = tmp_path / "gone.png"
    elif problem == "mixed":
        after = after.parent
    elif problem == "text":
        after.write_text("not a picture")
    elif problem == "damaged":
        after.write_bytes(after.read_bytes()[:60])
    elif problem == "empty":
        (tmp_path / "e").mkdir()
        before, after = before.parent, tmp_path / "e"
    elif problem == "no_match":
        before, after = before.parent, make(tmp_path / "c" / "y.png").parent
    elif problem == "exists":
        out.mkdir()
    else:
        ignore = ["1,2,3"] if problem == "ignore" else ["9,9,3,3"]
    report = pc.compare(before, after, out, ignore)
    assert report["status"] == "refused" and report["exit_code"] == 2 and report["summary"]
    assert report["failure"]["id"] == "files.compare_failed"
    assert not out.exists() or not list(out.iterdir())


def test_command_prints_the_places_and_one_json_document(tmp_path):
    before, after = make(tmp_path / "a.png"), make(tmp_path / "b.png", (8, 8, 48, 28))
    run = CliRunner().invoke(app, ["--no-tips", "compare", str(before), str(after)])
    assert run.exit_code == 1 and "in 1 place" in run.output and "40 x 20 at 8, 8" in run.output
    run = CliRunner().invoke(app, ["--no-tips", "compare", str(before), str(before), "--json"])
    assert run.exit_code == 0 and json.loads(run.stdout)["status"] == "same"
