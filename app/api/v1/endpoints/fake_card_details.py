"""GET /cards/fake-details: the fake card client's stand in for Anchor's card
details call (staging proof, ``ANCHOR_CARDS_FAKE``).

The app calls ``details_url`` from ``POST /cards/{id}/reveal`` with
``Authorization: Bearer <reveal token>`` and reads a JSON:API ``CardDetails``
resource (``pan``, ``cvv``, ``expiryMonth``, ``expiryYear``). With the fake
card client that URL is this route; the details are made up from the card id
and are not a real card.

Two gates. The route is only registered in dev, test and staging
(``include_fake_card_details``), so production has no such path. At request
time it also answers 404 (the usual error envelope, ``HTTP_ERROR``) unless
``ANCHOR_CARDS_FAKE`` is on in one of those environments.
"""

from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from app.core.config import SANDBOX_ALIAS_ENVS, settings
from app.core.limiter import limiter, per_user_or_ip
from app.integrations.anchor.factory import select_anchor_card_client
from app.integrations.anchor.fake import FakeAnchorClient

router = APIRouter(prefix="/cards", tags=["cards"])

_TOKEN_REFUSED = {
    "code": "CARD_DETAILS_TOKEN_INVALID",
    "message": "This card details link has expired. Please try again.",
}


def _env_allows(environment: str) -> bool:
    return environment.strip().lower() in SANDBOX_ALIAS_ENVS


def include_fake_card_details(api_router: APIRouter, environment: str) -> bool:
    """Register the route only where the fake card client may run. Must be
    included before the cards router: ``/cards/{card_id}`` would otherwise
    take ``fake-details`` as a card id."""
    if not _env_allows(environment):
        return False
    api_router.include_router(router)
    return True


def fake_card_details_enabled() -> bool:
    return settings.ANCHOR_CARDS_FAKE and _env_allows(settings.ENVIRONMENT)


def _bearer(authorization: str | None) -> str | None:
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


@router.get("/fake-details", response_model=None, include_in_schema=False)
@limiter.limit("30/minute", key_func=per_user_or_ip)
def fake_card_details(
    request: Request, authorization: str | None = Header(default=None)
) -> JSONResponse:
    """**200** ``{"data": {"type": "CardDetails", "id", "attributes": {pan,
    cvv, expiryMonth, expiryYear}}}`` with ``Cache-Control: no-store``.
    **401** ``CARD_DETAILS_TOKEN_INVALID`` for a missing, unknown or expired
    reveal token. **404** when the fake card client is off. Plain ``def``:
    the fake reads Redis (and, for an old card, the DB) synchronously, so it
    runs in the threadpool rather than on the event loop."""
    if not fake_card_details_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    client = select_anchor_card_client()
    token = _bearer(authorization)
    details = (
        client.fake_card_details(token) if token and isinstance(client, FakeAnchorClient) else None
    )
    if details is None:
        raise HTTPException(status_code=401, detail=_TOKEN_REFUSED)
    return JSONResponse({"data": details}, headers={"Cache-Control": "no-store"})
