"""Transfer narration (N5 / L16): optional plain text, cleaned server side.

Never logged: callers pass the cleaned value around but must not put it in a
log line, Sentry event or error body.
"""

import re
import unicodedata

MAX_NARRATION_CHARS = 100
MAX_NOTE_CHARS = 500
# Raw input longer than this is rejected before any cleaning work.
MAX_RAW_CHARS = 2000

_SPACES = re.compile(r" {2,}")


class NarrationTooLong(Exception):
    """More than 100 characters after cleaning (422 NARRATION_TOO_LONG)."""


class NoteTooLong(Exception):
    """More than 500 characters after cleaning (422 NOTE_TOO_LONG)."""


def _clean(text: str | None, too_long: type[Exception]) -> str | None:
    """Trim, turn every whitespace character (newline, tab, no-break space...)
    into a plain space, drop control and other ``C*`` category characters,
    collapse runs of spaces, and return ``None`` when nothing is left."""
    if text is None:
        return None
    if len(text) > MAX_RAW_CHARS:
        raise too_long()
    out: list[str] = []
    for ch in text:
        if ch.isspace():
            out.append(" ")
        elif unicodedata.category(ch).startswith("C"):
            continue
        else:
            out.append(ch)
    cleaned = _SPACES.sub(" ", "".join(out)).strip()
    return cleaned or None


def clean_narration(text: str | None) -> str | None:
    """Clean per ``_clean``; raises ``NarrationTooLong`` when over 100
    characters (counted as Unicode characters); never cut silently."""
    cleaned = _clean(text, NarrationTooLong)
    if cleaned is not None and len(cleaned) > MAX_NARRATION_CHARS:
        raise NarrationTooLong()
    return cleaned


def clean_note(text: str | None) -> str | None:
    """Same cleaning for a report note, with a 500 character limit
    (``NoteTooLong``)."""
    cleaned = _clean(text, NoteTooLong)
    if cleaned is not None and len(cleaned) > MAX_NOTE_CHARS:
        raise NoteTooLong()
    return cleaned
