"""Bank logos, served from our own files so they change without an app release.

A logo is a file in ``app/static/bank_logos`` named by the bank's NIP code:
``120001.png`` or ``120001.svg`` (PNG preferred when both exist). There is no
separate map: the file name IS the map. Adding or replacing a logo is a commit
and a deploy; the app picks it up on the next response.

URLs are absolute (built from the request's own base URL, which nginx and the
trusted-proxy worker make the public API origin) and carry ``?v=`` with a short
content hash, so a replaced file gets a new URL and caches never serve the old
one. URLs are computed at read time and never stored on rows.

Only names the registry knows are ever served (see the logo file route), so no
path from the request reaches the filesystem.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

LOGO_DIR = Path(__file__).resolve().parent.parent / "static" / "bank_logos"
ROUTE_PREFIX = "/static/bank-logos"
# NIP codes are digits (Anchor's list: 5 or 6); anything else is not a logo.
_NAME = re.compile(r"([0-9]{3,10})\.(png|svg)")
_MEDIA = {"png": "image/png", "svg": "image/svg+xml"}
_PREFERENCE = {"png": 0, "svg": 1}


@dataclass(frozen=True)
class _Logo:
    filename: str
    path: Path
    media_type: str
    version: str


class LogoRegistry:
    """The logo files in one directory, keyed by file name stem. ``name`` must
    capture the stem and the extension; anything it does not match is ignored."""

    def __init__(self, directory: Path, name: re.Pattern[str], route_prefix: str) -> None:
        self._route_prefix = route_prefix
        self._by_code: dict[str, _Logo] = {}
        self._by_name: dict[str, _Logo] = {}
        if not directory.is_dir():
            return
        found: dict[str, tuple[int, _Logo]] = {}
        for path in sorted(directory.iterdir()):
            m = name.fullmatch(path.name)
            if m is None or not path.is_file():
                continue
            code, ext = m.group(1), m.group(2)
            logo = _Logo(
                filename=path.name,
                path=path,
                media_type=_MEDIA[ext],
                version=hashlib.sha256(path.read_bytes()).hexdigest()[:10],
            )
            rank = _PREFERENCE[ext]
            if code not in found or rank < found[code][0]:
                found[code] = (rank, logo)
        self._by_code = {code: logo for code, (_, logo) in found.items()}
        self._by_name = {logo.filename: logo for logo in self._by_code.values()}

    def codes(self) -> set[str]:
        return set(self._by_code)

    def url(self, code: str | None, base_url: str) -> str | None:
        logo = self._by_code.get(code or "")
        if logo is None:
            return None
        return f"{base_url.rstrip('/')}{self._route_prefix}/{logo.filename}?v={logo.version}"

    def file_for(self, filename: str) -> tuple[Path, str] | None:
        logo = self._by_name.get(filename)
        return None if logo is None else (logo.path, logo.media_type)


class BankLogoRegistry(LogoRegistry):
    def __init__(self, directory: Path) -> None:
        super().__init__(directory, _NAME, ROUTE_PREFIX)


@lru_cache(maxsize=1)
def _shipped() -> BankLogoRegistry:
    return BankLogoRegistry(LOGO_DIR)


def default_registry() -> BankLogoRegistry:
    """The shipped logos, read once per process (a deploy restarts it)."""
    return _shipped()


def bank_logo_url(code: str | None, base_url: str) -> str | None:
    return default_registry().url(code, base_url)


def with_bank_logo(meta: dict, base_url: str) -> dict:
    """A copy of a transaction's meta with ``bank_logo_url`` when it names a bank."""
    code = meta.get("bank_code")
    if not isinstance(code, str):
        return meta
    return {**meta, "bank_logo_url": bank_logo_url(code, base_url)}
