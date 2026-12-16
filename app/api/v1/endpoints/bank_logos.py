"""GET /static/bank-logos/{filename} and /static/betting-logos/{filename}: the
logo files, public (no auth, like any image).

Only file names the registry loaded are served, so the request path never
reaches the filesystem. SVG is a document type, so every response carries a
sandboxing CSP and nosniff: opened directly in a browser it cannot run script
on the API origin.
"""

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.services import bank_logos, betting_logos

router = APIRouter()

_HEADERS = {
    "Cache-Control": "public, max-age=86400",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
}


def _logo_file(registry: bank_logos.LogoRegistry, filename: str) -> FileResponse:
    found = registry.file_for(filename)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Not found"})
    path, media_type = found
    return FileResponse(path, media_type=media_type, headers=_HEADERS)


@router.get(bank_logos.ROUTE_PREFIX + "/{filename}", include_in_schema=False)
def bank_logo(filename: str) -> FileResponse:
    return _logo_file(bank_logos.default_registry(), filename)


@router.get(betting_logos.ROUTE_PREFIX + "/{filename}", include_in_schema=False)
def betting_logo(filename: str) -> FileResponse:
    return _logo_file(betting_logos.default_registry(), filename)
