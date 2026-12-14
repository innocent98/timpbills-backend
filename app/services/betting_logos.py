"""Betting operator logos, served from our own files (Sogo sends none).

A logo is a file in ``app/static/betting_logos`` named by the operator's slug:
``bet9ja.png`` or ``bet9ja.svg`` (PNG preferred when both exist). Same rules as
the bank logos: the file name is the map, adding one is a commit and a deploy,
and an operator without a file gets ``logo_url: null`` (the app shows its
initials).
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from app.services.bank_logos import LogoRegistry

LOGO_DIR = Path(__file__).resolve().parent.parent / "static" / "betting_logos"
ROUTE_PREFIX = "/static/betting-logos"
NAME = re.compile(r"([a-z0-9]{2,30})\.(png|svg)")


@lru_cache(maxsize=1)
def _shipped() -> LogoRegistry:
    return LogoRegistry(LOGO_DIR, NAME, ROUTE_PREFIX)


def default_registry() -> LogoRegistry:
    """The shipped logos, read once per process (a deploy restarts it)."""
    return _shipped()


def betting_logo_url(slug: str, base_url: str) -> str | None:
    return default_registry().url(slug, base_url)
