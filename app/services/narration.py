"""Transfer narration (N5 / L16): optional plain text, cleaned server side.

Never logged: callers pass the cleaned value around but must not put it in a
log line, Sentry event or error body.
"""

import re
import unicodedata

MAX_NARRATION_CHARS = 100

_SPACES = re.compile(r" {2,}")


class NarrationTooLong(Exception):
    """More than 100 characters after cleaning (422 NARRATION_TOO_LONG)."""


def clean_narration(text: str | None) -> str | None:
    """Trim, turn every whitespace character (newline, tab, no-break space...)
    into a plain space, drop control and other ``C*`` category characters,
    collapse runs of spaces, and return ``None`` when nothing is left.

    Raises ``NarrationTooLong`` when the cleaned text is over 100 characters
    (counted as Unicode characters); a longer input is rejected, never cut."""
    if text is None:
        return None
    out: list[str] = []
    for ch in text:
        if ch.isspace():
            out.append(" ")
        elif unicodedata.category(ch).startswith("C"):
            continue
        else:
            out.append(ch)
    cleaned = _SPACES.sub(" ", "".join(out)).strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_NARRATION_CHARS:
        raise NarrationTooLong()
    return cleaned
