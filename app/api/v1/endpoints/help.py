"""/help: FAQ and support contacts for the Help centre (UI gap 17).

Public (the Help centre is reachable before sign-in). Served from the content
file with an ETag, so the app can cache it and revalidate cheaply.
"""

from fastapi import APIRouter, Request, Response

from app.core.limiter import limiter
from app.services.help_content import current_served
from app.utils.responses import success

router = APIRouter(prefix="/help", tags=["help"])

_CACHE = "public, max-age=300"


@router.get("", response_model=None, status_code=200)
@limiter.limit("60/minute")
async def help_content(request: Request, response: Response):
    """``faqs`` in display order; ``contacts`` values may be null (hide that
    channel). Send ``If-None-Match`` with the last ``ETag`` to get a 304."""
    served = current_served()
    headers = {"ETag": served.etag, "Cache-Control": _CACHE}
    if request.headers.get("if-none-match") == served.etag:
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return success(
        served.content.model_dump(mode="json"),
        request_id=getattr(request.state, "request_id", None),
    )
