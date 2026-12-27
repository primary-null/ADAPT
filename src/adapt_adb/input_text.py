"""Escape single-line text for Android's `input text`.

The rule, shared by the `type` MCP tool and `adapt input text`:

- Android's `input text` reads `%s` as a space, so ADAPT sends each space as `%s`.
- The argument is then single-quoted for the device shell (`'` becomes `'"'"'`), so quotes,
  `$`, `;`, `&`, `|`, backticks and backslashes arrive as typed and nothing runs as a command.
  ADAPT's shell safety check still inspects the result before anything is sent.
- A literal `%s` cannot be sent in one argument, so the text is split between the `%` and the
  `s` and sent in two calls.
- Control characters (newline, tab, escape...) are refused; use the `key` tool for Enter.
- Android's `input text` uses its virtual keyboard map. A character outside that map can
  cause Android to reject the entire chunk. ADAPT then pastes the rest of the text
  (`adapt_adb.type_helper`), unless a pause between characters was asked for.

Pure functions only: no adb, no MCP SDK, so the CLI can import this without the `mcp` extra.
"""

from __future__ import annotations

import shlex

MAX_TYPE_CHAR_DELAY_MS = 2000
MAX_PACED_TYPE_CHARS = 500


UNMAPPABLE_REASON = "characters_not_typable"
MAX_NAMED_CHARACTERS = 8


def unmappable_characters(chunk: str, stderr: str | None) -> list[str]:
    """The characters that may have made Android refuse `chunk`, as `U+00E9`; empty for any other failure.

    Never the text itself: it may be private.
    """
    error = stderr or ""
    if "NullPointerException" not in error or ".sendText(" not in error or "null array" not in error:
        return []
    return [f"U+{ord(character):04X}" for character in sorted({c for c in chunk if not c.isascii()})]


def unmappable_message(characters: list[str], advice: str | None = None) -> str:
    candidates = ", ".join(characters[:MAX_NAMED_CHARACTERS])
    if len(characters) > MAX_NAMED_CHARACTERS:
        candidates += f" and {len(characters) - MAX_NAMED_CHARACTERS} more"
    return (
        f"Android's virtual keyboard could not map this text chunk. Possible characters: {candidates}. "
        + (advice or "Send the text without a pause between characters, and ADAPT pastes it instead.")
    )


class InputTextError(ValueError):
    """Text or pacing that `input text` cannot send; nothing was sent."""

    failure_id = "input.text_invalid"


def has_control_characters(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def escape_adb_input_text(text: str) -> str:
    """POSIX-quote one control-free argument for Android ``input text`` (spaces sent as `%s`)."""
    if has_control_characters(text):
        raise InputTextError("type accepts single-line text without control characters")
    return shlex.quote(text.replace(" ", "%s"))


def input_text_chunks(text: str, *, per_character: bool = False) -> list[str]:
    """Split text into unescaped `input text` arguments that each arrive exactly.

    A literal `%s` is split between the `%` and the `s`. With `per_character`, every
    character is its own chunk (paced typing).
    """
    if has_control_characters(text):
        raise InputTextError("type accepts single-line text without control characters")
    if per_character:
        return list(text)
    chunks: list[str] = []
    current = ""
    for ch in text:
        if ch == "s" and current.endswith("%"):
            chunks.append(current)
            current = ""
        current += ch
    if current:
        chunks.append(current)
    return chunks


def plan_input_text(text: str, char_delay_ms: int = 0) -> tuple[list[str], list[str], int]:
    """Validate and return (chunks, escaped arguments, delay in ms); raises ValueError."""
    delay = int(char_delay_ms)
    if not 0 <= delay <= MAX_TYPE_CHAR_DELAY_MS:
        raise InputTextError(f"char_delay_ms must be from 0 to {MAX_TYPE_CHAR_DELAY_MS}")
    if delay > 0 and len(text) > MAX_PACED_TYPE_CHARS:
        raise InputTextError(f"paced typing accepts at most {MAX_PACED_TYPE_CHARS} characters per call")
    chunks = input_text_chunks(text, per_character=delay > 0)
    return chunks, [escape_adb_input_text(chunk) for chunk in chunks], delay
