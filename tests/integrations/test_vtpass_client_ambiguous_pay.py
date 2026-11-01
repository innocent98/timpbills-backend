"""Real VTPassClient transport: /api/pay answers that do not prove the
purchase failed must stay retriable by the reconcile worker, never refund.
Shapes come from docs/captures/vtpass-ambiguous-codes."""
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.integrations.vtpass.base import ProviderTemporaryFailure
from app.integrations.vtpass.client import VTPassClient
from app.integrations.vtpass.schemas import BillDeliveryStatus


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "VTPASS_API_KEY", "k")
    monkeypatch.setattr(settings, "VTPASS_SECRET_KEY", "s")
    monkeypatch.setattr(settings, "VTPASS_PUBLIC_KEY", "p")
    monkeypatch.setattr(settings, "VTPASS_BASE_URL", "https://sandbox.vtpass.test")
    return VTPassClient()


def _response(status: int = 200, *, body=None) -> MagicMock:
    r = MagicMock(spec=httpx.Response)
    r.status_code = status
    if body is None:
        r.json = MagicMock(side_effect=ValueError("no json"))
    else:
        r.json = MagicMock(return_value=body)
    return r


def _patch_http(*responses):
    inner = MagicMock()
    inner.post = AsyncMock(side_effect=list(responses))
    return patch("app.integrations.vtpass.client._http", return_value=inner), inner


async def _buy(client):
    return await client.purchase_airtime(
        request_id="R1", service_id="mtn", phone="08011111111",
        amount_ngn=Decimal("50.00"),
    )


@pytest.mark.asyncio
async def test_empty_200_body_on_pay_is_temporary(client):
    # Sandbox "no response" number: HTTP 200 with an empty body.
    patcher, _ = _patch_http(_response(200))
    with patcher, pytest.raises(ProviderTemporaryFailure):
        await _buy(client)


@pytest.mark.asyncio
async def test_non_object_json_on_pay_is_temporary(client):
    patcher, _ = _patch_http(_response(200, body=["unexpected"]))
    with patcher, pytest.raises(ProviderTemporaryFailure):
        await _buy(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first",
    [
        _response(500, body={"code": "083"}),
        httpx.ReadTimeout("read timed out"),
    ],
)
async def test_pay_not_resent_after_request_may_have_landed(client, first):
    """A second /api/pay on the same request_id can't be read: 014 comes back
    while the first attempt delivers, and any rejection code would refund it."""
    patcher, inner = _patch_http(first, _response(200, body={"code": "000"}))
    with patcher, pytest.raises(ProviderTemporaryFailure):
        await _buy(client)
    assert inner.post.await_count == 1


@pytest.mark.asyncio
async def test_pay_retried_when_connection_never_opened(client):
    delivered = {
        "code": "000",
        "content": {"transactions": {"status": "delivered", "amount": "50"}},
    }
    patcher, inner = _patch_http(
        httpx.ConnectError("refused"), _response(200, body=delivered),
    )
    with patcher:
        r = await _buy(client)
    assert r.code == "000"
    assert inner.post.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        _response(403),
        _response(429),
        _response(400, body={"code": "083"}),
        _response(400, body={"code": "014"}),
    ],
)
async def test_pay_4xx_without_a_failure_code_is_temporary(client, response):
    patcher, _ = _patch_http(response)
    with patcher, pytest.raises(ProviderTemporaryFailure):
        await _buy(client)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["016", "018", "087"])
async def test_pay_4xx_carrying_a_failure_code_fails(client, code):
    patcher, _ = _patch_http(_response(400, body={"code": code}))
    with patcher:
        r = await _buy(client)
    assert r.status == BillDeliveryStatus.failed
