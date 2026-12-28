"""Bounded gestures `input` cannot make (pinch, two-finger swipe, double tap) on the default display."""

from pathlib import Path

from adapt_adb import helper_jar
from adapt_adb.safety import match_agent_shell_shape

MAX_DURATION_MS = 5000
MIN_DISTANCE = 20
MAX_DISTANCE = 5000
MAX_HOLD_MS = 15000  # a long press is `input swipe` that stays in place, so it needs no helper
MAX_TAPS = 2
SWIPE_GAP = 240  # pixels between the fingers of a two-finger swipe
RESOURCE = Path(__file__).resolve().parent / "resources" / "touch"
ENTRY = "org.adaptadb.touch.AdaptTouch"


class TouchArgumentsError(ValueError):
    failure_id = "input.gesture_failed"


def pinch_points(x: int, y: int, start_distance: int, end_distance: int) -> tuple[int, ...]:
    """Horizontal paths centered at (x, y), with the distances measured between fingers."""
    left_start = x - start_distance // 2
    left_end = x - end_distance // 2
    return left_start, y, left_end, y, left_start + start_distance, y, left_end + end_distance, y


def swipe_points(x1: int, y1: int, x2: int, y2: int) -> tuple[int, ...]:
    """Two parallel paths around the line: side by side for a vertical swipe, stacked for a horizontal one."""
    half = SWIPE_GAP // 2
    dx, dy = (half, 0) if abs(y2 - y1) >= abs(x2 - x1) else (0, half)
    return x1 - dx, y1 - dy, x2 - dx, y2 - dy, x1 + dx, y1 + dy, x2 + dx, y2 + dy


def _argv(bundle: helper_jar.HelperBundle, shape: str, *words: object) -> list[str]:
    args = ["shell", "-T", "app_process", f"-Djava.class.path={bundle.remote_path}", "/", ENTRY, *map(str, words)]
    if match_agent_shell_shape(args) != shape:
        raise TouchArgumentsError("Gesture coordinates or duration are outside the supported range.")
    return args


def move_argv(bundle: helper_jar.HelperBundle, points: tuple[int, ...], duration_ms: int) -> list[str]:
    return _argv(bundle, "touch_move", "move", 0, duration_ms, *points)


def double_tap_argv(bundle: helper_jar.HelperBundle, x: int, y: int) -> list[str]:
    return _argv(bundle, "touch_double_tap", "doubletap", 0, x, y)
