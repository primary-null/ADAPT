"""Offline Journey parsing and draft generation with synthetic test files."""

import json
from xml.sax.saxutils import escape

import pytest
from typer.testing import CliRunner

from adapt_adb import cli, journey
from adapt_adb.flow import MAX_STEPS, bind_flow, load_flow_file

PKG = "com.example.app"


@pytest.fixture(autouse=True)
def refuse_phone_contact(monkeypatch):
    def session(*args, **kwargs):
        pytest.fail("Reading or drafting a Journey must not open a phone session.")

    monkeypatch.setattr(journey.dev, "Session", session)


def _journey(*actions):
    rows = "".join(f"<action>{escape(action)}</action>" for action in actions)
    return f'<journey name="Example"><actions>{rows}</actions></journey>'


def _invoke(tmp_path, contents, *options, json_output=True):
    source = tmp_path / "example.journey.xml"
    source.write_bytes(contents.encode("utf-8") if isinstance(contents, str) else contents)
    args = ["flow", "journey", str(source), *options]
    if json_output:
        args.append("--json")
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code in {0, 2}, (result.output, result.exception)
    return result.exit_code, json.loads(result.stdout) if json_output else result.output


def test_read_preserves_order_classifies_checks_and_reports_unknown_xml(tmp_path):
    source = """<journey name="My Journey" version="1">
        <description> Show   the example app. </description>
        <actions optional="true">
            <action>Tap the "Home" icon</action>
            <experimental><action>Go back</action></experimental>
            <action extra="true">VeRiFy   that the app
                is on its Home screen</action>
            <action>Checkout</action>
        </actions>
        <metadata author="example"/>
    </journey>"""
    code, report = _invoke(tmp_path, source)
    assert code == 0 and report["status"] == "parsed" and report["schema_version"] == 1
    assert report["name"] == "My Journey" and report["description"] == "Show the example app."
    assert report["actions"] == [
        {"index": 1, "text": 'Tap the "Home" icon', "kind": "action"},
        {"index": 2, "text": "VeRiFy that the app is on its Home screen", "kind": "check"},
        {"index": 3, "text": "Checkout", "kind": "action"},
    ]
    assert set(report["ignored"]) == {
        "Attribute version on journey", "Attribute optional on actions", "Element experimental",
        "Element action", "Attribute extra on action", "Element metadata", "Attribute author on metadata",
    }
    assert report["mutations"] == [] and report["draft"] is None
    instructions = " ".join(report["how_to_run"])
    assert all(tool in instructions for tool in ("log_mark", "ui_summary", "ui_tap_text", "app_state"))
    assert "Do not scroll" in instructions and "no permission" in instructions


def test_draft_converts_only_whole_sentences_and_passes_real_flow_validation(tmp_path):
    source = _journey(
        'CLICK on the “Home” tab',
        'Verify that "Welcome" is displayed on the screen',
        "Then press back",
        "gO bAcK",
        'Enter "Hello  world"',
        'Tap "Go" and then press back',
        'Check "Sign in" is shown',
        'Click “Home"',
    )
    draft = tmp_path / "example.flow.json"
    code, report = _invoke(tmp_path, source, "--package", PKG, "--draft", str(draft))
    assert code == 0 and report["draft"] == str(draft)
    assert report["actions"][4]["text"] == 'Enter "Hello world"'
    assert report["needs_you"] == [
        {"index": 3, "text": "Then press back"},
        {"index": 6, "text": 'Tap "Go" and then press back'},
        {"index": 8, "text": 'Click “Home"'},
    ]
    flow = load_flow_file(draft)
    assert flow.name == "Example" and flow.package == PKG
    assert flow.description == "Draft with 5 of 8 Journey actions."
    assert bind_flow(flow) == [
        {"tool": "ui_tap_text", "args": {"text": "Home", "match": "exact"}},
        {"tool": "ui_wait", "args": {"text": "Welcome", "match": "exact"}},
        {"tool": "key", "args": {"key": "BACK"}},
        {"tool": "type", "args": {"text": "Hello  world"}},
        {"tool": "ui_wait", "args": {"text": "Sign in", "match": "exact"}},
    ]


def test_draft_respects_flow_step_limit(tmp_path):
    draft = tmp_path / "example.flow.json"
    source = _journey(*("Press back" for _ in range(MAX_STEPS + 2)))
    code, report = _invoke(tmp_path, source, "--package", PKG, "--draft", str(draft))
    assert code == 0
    assert len(load_flow_file(draft).steps) == MAX_STEPS
    assert [row["index"] for row in report["needs_you"]] == [MAX_STEPS + 1, MAX_STEPS + 2]


def test_no_draft_for_actions_the_flow_cannot_represent(tmp_path):
    draft = tmp_path / "example.flow.json"
    source = _journey('Type "${SECRET}"', f'Tap "{"x" * 201}"', "Swipe left")
    source = source.replace("<action>Swipe left</action>", '<action>Tap <modifier>twice</modifier>"Home"</action>')
    code, report = _invoke(tmp_path, source, "--package", PKG, "--draft", str(draft))
    assert code == 0 and not draft.exists()
    assert report["draft"] is None and "No draft file was written." in report["summary"]
    assert report["needs_you"] == [{"index": row["index"], "text": row["text"]} for row in report["actions"]]
    assert "Element modifier" in report["ignored"]


def test_draft_requires_a_valid_package_and_never_overwrites(tmp_path):
    draft = tmp_path / "example.flow.json"
    source = _journey("Go back")
    for flags in [(), ("--package", f"{PKG}/.Activity")]:
        code, report = _invoke(tmp_path, source, "--draft", str(draft), *flags)
        assert code == 2 and report["failure"]["id"] == "app.package_invalid"
        assert not draft.exists()
    draft.write_bytes(b"Keep this file.")
    code, report = _invoke(tmp_path, source, "--package", PKG, "--draft", str(draft))
    assert code == 2 and "already exists" in report["summary"]
    assert draft.read_bytes() == b"Keep this file."


@pytest.mark.parametrize(("source", "problem"), [
    (b"\xff", "UTF-8"),
    (_journey("Go back").encode("utf-16-le"), "UTF-8"),
    ('<?xml version="1.0" encoding="ISO-8859-1"?>' + _journey("Go back"), "UTF-8"),
    ("<!DOCTYPE journey>" + _journey("Go back"), "DOCTYPE or ENTITY"),
    ('<!ENTITY example "Go back">' + _journey("Go back"), "DOCTYPE or ENTITY"),
    ("<journey>", "invalid XML"),
    ("<actions/>", "root element"),
    (_journey(), "1 to 200 actions"),
    (_journey(*(["Go back"] * 201)), "1 to 200 actions"),
    (_journey("x" * 2001), "action 1 exceeds 2000"),
    (_journey(" \n\t "), "action 1 must contain text"),
    (_journey("Go back") + " " * (256 * 1024), "256 KiB"),
])
def test_invalid_journey_is_refused_before_writing(tmp_path, source, problem):
    draft = tmp_path / "example.flow.json"
    code, report = _invoke(tmp_path, source, "--package", PKG, "--draft", str(draft))
    assert code == 2 and report["status"] == "refused"
    assert problem in report["summary"] and report["failure"]["id"] == "app.journey_invalid"
    assert report["mutations"] == [] and not draft.exists()


def test_boundaries_and_text_output(tmp_path):
    source = _journey("x" * 2000, *(["Go back"] * 199))
    source += " " * (journey.MAX_JOURNEY_BYTES - len(source))
    code, report = _invoke(tmp_path, source)
    assert code == 0 and len(report["actions"]) == 200
    assert len(report["actions"][0]["text"]) == 2000
    code, output = _invoke(tmp_path, _journey('Check "Home" is visible'), json_output=False)
    assert code == 0 and '1. [check] Check "Home" is visible' in output
