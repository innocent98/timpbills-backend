"""Sogo ePIN client: stock shapes, buy request, image sources, host guard.

Bodies follow Sogo's OpenAPI (partner-v1.json, 2026-12-09), not a live capture.
"""

import base64
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.integrations.sogo.client import SogoClient, _parse_epin_stock, decode_data_uri
from app.integrations.sogo.errors import SogoNotFound, SogoPermanentError, SogoTemporaryError
from app.integrations.sogo.fake import TINY_WEBP, TINY_WEBP_DATA_URI, FakeSogoClient


@pytest.fixture
def sogo(monkeypatch):
    monkeypatch.setattr(settings, "SOGO_SECRET_KEY", "sogo_sk_test_main")
    monkeypatch.setattr(settings, "SOGO_BILLS_SECRET_KEY", None)
    monkeypatch.setattr(settings, "SOGO_BASE_URL", "https://sogo.test/v1")
    return SogoClient()


def _resp(body=None, status=200, content=b"", ctype="image/webp"):
    r = MagicMock(spec=httpx.Response)
    r.status_code = status
    r.json = MagicMock(return_value=body)
    r.text = ""
    r.content = content
    r.headers = {"content-type": ctype}
    return r


def _patch(*, post=None, get=None):
    inner = MagicMock()
    inner.post = AsyncMock(return_value=post)
    inner.get = AsyncMock(return_value=get)
    return patch("app.integrations.sogo.client._http", return_value=inner), inner


STOCK = {
    "stock": {"MTN": {"100": 45, "1000": 0}, "T2MOBILE": {"500": 3}},
    "pack_size": 10,
    "max_packs_per_transaction": 5,
}
BUY_201 = {
    "message": "Your ePINs are ready.",
    "transaction": {
        "reference": "BILLEP1",
        "status": "completed",
        "amount": {"raw": 9950},
        "is_epin": True,
        "epin_cards": [
            {
                "id": "P1",
                "network": "mtn",
                "denomination": 100,
                "pieces_count": 10,
                "image_url": TINY_WEBP_DATA_URI,
                "download_url": "/v1/bills/epin/vouchers/P1/image",
            }
        ],
    },
}


def test_stock_object_shape():
    s = _parse_epin_stock(STOCK)
    assert s.stock == {"MTN": {100: 45, 1000: 0}, "T2MOBILE": {500: 3}}
    assert (s.pack_size, s.max_packs) == (10, 5)
    assert s.available("mtn", 100) == 45 and s.available("MTN", 1000) == 0
    assert s.available("glo", 100) == 0


def test_stock_list_shape_and_data_wrapper():
    body = {"data": {"stock": {"MTN": [{"denomination": 100, "available": 7}]}}}
    assert _parse_epin_stock(body).available("MTN", 100) == 7


def test_stock_unreadable_is_temporary():
    with pytest.raises(SogoTemporaryError):
        _parse_epin_stock({"nothing": 1})


@pytest.mark.asyncio
async def test_epin_buy_wire_and_parse(sogo):
    ctx, inner = _patch(post=_resp(BUY_201, 201))
    with ctx:
        tx = await sogo.epin_buy(
            network="mtn", denomination=100, quantity=2, idempotency_key="idem-1"
        )
    args, kwargs = inner.post.call_args
    assert args[0] == "https://sogo.test/v1/bills/epin"
    assert kwargs["json"] == {"network": "mtn", "denomination": 100, "quantity": 2}
    assert kwargs["headers"]["Idempotency-Key"] == "idem-1"
    assert kwargs["headers"]["Authorization"] == "Bearer sogo_sk_test_main"
    assert tx.status == "completed" and tx.provider_cost == Decimal("9950")
    assert tx.epin_cards[0]["id"] == "P1"


@pytest.mark.asyncio
async def test_epin_buy_rejects_unknown_network_without_a_call(sogo):
    ctx, inner = _patch()
    with ctx, pytest.raises(SogoPermanentError):
        await sogo.epin_buy(network="9mobile", denomination=100, quantity=1, idempotency_key="k")
    inner.post.assert_not_called()


@pytest.mark.asyncio
async def test_epin_buy_error_text_never_carries_card_data(sogo):
    body = {"error": {"code": "out_of_stock", "message": TINY_WEBP_DATA_URI}}
    ctx, _ = _patch(post=_resp(body, 422))
    with ctx, pytest.raises(SogoPermanentError) as e:
        await sogo.epin_buy(network="mtn", denomination=100, quantity=1, idempotency_key="k")
    assert "base64" not in str(e.value) and e.value.code == "out_of_stock"


def test_decode_data_uri():
    assert decode_data_uri(TINY_WEBP_DATA_URI) == ("image/webp", TINY_WEBP)
    svg = "data:image/svg+xml;base64," + base64.b64encode(b"<svg onload=x/>").decode()
    for bad in ("", "http://x", "data:text/html;base64,AAAA", "data:image/webp;base64,@@@@", svg):
        assert decode_data_uri(bad) is None


def test_decode_data_uri_refuses_oversize(monkeypatch):
    monkeypatch.setattr("app.integrations.sogo.client._MAX_IMAGE_BYTES", 10)
    big = "data:image/webp;base64," + base64.b64encode(b"x" * 50).decode()
    assert decode_data_uri(big) is None


@pytest.mark.asyncio
async def test_image_prefers_the_inline_data_uri(sogo):
    ctx, inner = _patch()
    with ctx:
        out = await sogo.epin_image({"image_url": TINY_WEBP_DATA_URI, "download_url": "/x"})
    assert out == ("image/webp", TINY_WEBP)
    inner.get.assert_not_called()


@pytest.mark.asyncio
async def test_image_download_uses_our_key_on_the_sogo_host_only(sogo):
    ctx, inner = _patch(get=_resp(content=TINY_WEBP))
    with ctx:
        out = await sogo.epin_image({"download_url": "/v1/bills/epin/vouchers/P1/image"})
    assert out == ("image/webp", TINY_WEBP)
    args, kwargs = inner.get.call_args
    assert args[0] == "https://sogo.test/v1/bills/epin/vouchers/P1/image"
    assert kwargs["headers"]["Authorization"] == "Bearer sogo_sk_test_main"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/steal",
        "http://sogo.test/v1/x",  # wrong scheme
        "//evil.example/x",
        "relative/path",
        "",
        None,
    ],
)
async def test_image_download_never_sends_the_key_elsewhere(sogo, url):
    ctx, inner = _patch(get=_resp(content=TINY_WEBP))
    with ctx:
        out = await sogo.epin_image({"download_url": url})
    assert out is None
    inner.get.assert_not_called()


@pytest.mark.asyncio
async def test_image_download_errors(sogo):
    for status, exc in ((404, SogoNotFound), (503, SogoTemporaryError)):
        ctx, _ = _patch(get=_resp(status=status))
        with ctx, pytest.raises(exc):
            await sogo.epin_image({"download_url": "/v1/x"})
    for ctype in ("text/html", "image/svg+xml"):
        ctx, _ = _patch(get=_resp(content=b"<svg/>", ctype=ctype))
        with ctx:
            assert await sogo.epin_image({"download_url": "/v1/x"}) is None


@pytest.mark.asyncio
async def test_fake_buy_is_idempotent_and_stocked():
    fake = FakeSogoClient()
    a = await fake.epin_buy(network="mtn", denomination=100, quantity=2, idempotency_key="k")
    b = await fake.epin_buy(network="mtn", denomination=100, quantity=2, idempotency_key="k")
    assert a.reference == b.reference and len(a.epin_cards) == 2 and a.status == "processing"
    assert (await fake.epin_stock()).available("T2MOBILE", 1000) == 0
