"""Real SogoClient: wire behaviour and error mapping.

Sogo does not document response shapes (spec section 3), so the bodies below
are plausible shapes used to exercise the tolerant parser, not captures.
"""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.integrations.sogo.client import SogoClient
from app.integrations.sogo.errors import (
    SogoNotFound,
    SogoPermanentError,
    SogoTemporaryError,
)


@pytest.fixture
def sogo(monkeypatch):
    monkeypatch.setattr(settings, "SOGO_SECRET_KEY", "sogo_sk_test_abc")
    monkeypatch.setattr(settings, "SOGO_BASE_URL", "https://sogo.test/v1")
    return SogoClient()


def _resp(body, status: int = 200) -> MagicMock:
    r = MagicMock(spec=httpx.Response)
    r.status_code = status
    r.json = MagicMock(return_value=body)
    r.text = ""
    return r


def _patch(*, post=None, get=None):
    inner = MagicMock()
    inner.post = AsyncMock(
        return_value=post, side_effect=post if isinstance(post, Exception) else None
    )
    inner.get = AsyncMock(return_value=get, side_effect=get if isinstance(get, Exception) else None)
    return patch("app.integrations.sogo.client._http", return_value=inner), inner


def _buy_kwargs(**over):
    kw = {
        "product_id": 18270,
        "amount": Decimal("25"),
        "quantity": 2,
        "expected_amount_ngn": Decimal("81700.00"),
        "idempotency_key": "idem-1",
    }
    kw.update(over)
    return kw


TX_201 = {
    "status": "success",
    "message": "ok",
    "transaction": {
        "id": 1,
        "reference": "SBXGC12345678",
        "idempotency_key": "idem-1",
        "status": {"value": "processing"},
        "amount_ngn": 81700,
    },
}


@pytest.mark.asyncio
async def test_buy_sends_idempotency_key_and_expected_amount(sogo):
    p, inner = _patch(post=_resp(TX_201, 201))
    with p:
        await sogo.buy(**_buy_kwargs())
    args, kwargs = inner.post.call_args
    assert args[0] == "https://sogo.test/v1/gift-cards/buy"
    assert kwargs["headers"]["Idempotency-Key"] == "idem-1"
    assert kwargs["headers"]["Authorization"] == "Bearer sogo_sk_test_abc"
    assert kwargs["json"] == {
        "product_id": 18270,
        "amount": 25,
        "quantity": 2,
        "expected_amount_ngn": 81700,
    }
    assert kwargs["timeout"] == 30.0


@pytest.mark.asyncio
async def test_buy_201_returns_processing_with_reference(sogo):
    p, _ = _patch(post=_resp(TX_201, 201))
    with p:
        tx = await sogo.buy(**_buy_kwargs())
    assert tx.status == "processing"
    assert tx.reference == "SBXGC12345678"
    assert tx.idempotency_key == "idem-1"
    assert tx.amount_ngn == Decimal("81700")
    assert tx.gift_card_codes == []


@pytest.mark.asyncio
async def test_buy_422_insufficient_funds_is_permanent(sogo):
    body = {"error": {"code": "insufficient_funds", "message": "no"}}
    p, _ = _patch(post=_resp(body, 422))
    with p, pytest.raises(SogoPermanentError) as ei:
        await sogo.buy(**_buy_kwargs())
    assert ei.value.code == "insufficient_funds"
    assert ei.value.http_status == 422


@pytest.mark.asyncio
async def test_buy_401_is_permanent(sogo):
    body = {"error": {"code": "invalid_api_key"}}
    p, _ = _patch(post=_resp(body, 401))
    with p, pytest.raises(SogoPermanentError):
        await sogo.buy(**_buy_kwargs())


@pytest.mark.asyncio
async def test_buy_409_in_progress_is_temporary(sogo):
    body = {"error": {"code": "idempotency_request_in_progress"}}
    p, _ = _patch(post=_resp(body, 409))
    with p, pytest.raises(SogoTemporaryError):
        await sogo.buy(**_buy_kwargs())


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_buy_retryable_statuses_are_temporary(sogo, status):
    p, _ = _patch(post=_resp({"error": {"code": "x"}}, status))
    with p, pytest.raises(SogoTemporaryError):
        await sogo.buy(**_buy_kwargs())


@pytest.mark.asyncio
async def test_buy_500_and_timeout_are_temporary(sogo):
    p, _ = _patch(post=_resp({}, 500))
    with p, pytest.raises(SogoTemporaryError):
        await sogo.buy(**_buy_kwargs())
    p, _ = _patch(post=httpx.ReadTimeout("slow"))
    with p, pytest.raises(SogoTemporaryError):
        await sogo.buy(**_buy_kwargs())


@pytest.mark.asyncio
async def test_non_json_body_is_temporary(sogo):
    r = _resp(None, 200)
    r.json = MagicMock(side_effect=ValueError("no json"))
    p, _ = _patch(post=r)
    with p, pytest.raises(SogoTemporaryError):
        await sogo.buy(**_buy_kwargs())


@pytest.mark.asyncio
async def test_get_transaction_404_raises_not_found(sogo):
    p, inner = _patch(get=_resp({"error": {"code": "not_found"}}, 404))
    with p, pytest.raises(SogoNotFound):
        await sogo.get_transaction("idem-1")
    args, kwargs = inner.get.call_args
    assert args[0] == "https://sogo.test/v1/transactions/idem-1"
    assert kwargs["timeout"] == 10.0
    assert "Idempotency-Key" not in kwargs["headers"]


@pytest.mark.asyncio
async def test_get_transaction_returns_codes(sogo):
    body = {
        "transaction": {
            "reference": "SBXGC1",
            "status": "completed",
            "gift_card_codes": [{"code": "ABCD", "pin": "1"}],
        }
    }
    p, _ = _patch(get=_resp(body))
    with p:
        tx = await sogo.get_transaction("SBXGC1")
    assert tx.status == "completed"
    assert tx.gift_card_codes == [{"code": "ABCD", "pin": "1"}]


@pytest.mark.asyncio
async def test_products_parse_fixed_and_range_and_skip_bad(sogo):
    body = {
        "data": [
            {
                "id": 18270,
                "name": "Amazon US",
                "brand": "Amazon",
                "country_code": "US",
                "currency": "USD",
                "logo": "https://img/a.png",
                "fixed_amounts": [10, 25.5, "50"],
                "redeem_instructions": "Redeem at amazon.com",
            },
            {
                "product_id": 7,
                "product_name": "Steam",
                "brand_name": "Steam",
                "country": {"code": "us"},
                "recipient_currency": "USD",
                "min_recipient_denomination": 5,
                "max_recipient_denomination": 500,
            },
            {"name": "no id here", "brand": "X", "country_code": "US"},
        ]
    }
    p, inner = _patch(get=_resp(body))
    with p:
        products = await sogo.list_products(country_code="US", search=None)
    assert [x.id for x in products] == [18270, 7]
    a, s = products
    assert a.denomination_type == "fixed"
    assert a.fixed_amounts == [Decimal("10"), Decimal("25.5"), Decimal("50")]
    assert a.logo_url == "https://img/a.png"
    assert s.denomination_type == "range"
    assert (s.min_amount, s.max_amount) == (Decimal("5"), Decimal("500"))
    assert s.country_code == "US"
    assert inner.get.call_args.kwargs["params"] == {"country_code": "US"}


@pytest.mark.asyncio
async def test_products_parse_sogo_sandbox_shape(sogo):
    """Shapes copied from the Sogo sandbox (2026-11-29, trimmed): ``currency_code``,
    ``logo_urls`` list, ``redeem_instruction`` object, uppercase types."""
    body = {
        "status": "success",
        "data": [
            {
                "product_id": 1,
                "product_name": "1-800-PetSupplies",
                "global": False,
                "denomination_type": "FIXED",
                "min_recipient_denomination": None,
                "max_recipient_denomination": None,
                "fixed_recipient_denominations": [25, 50],
                "currency_code": "USD",
                "brand_name": "1-800-PetSupplies",
                "category_name": "Shopping",
                "logo_urls": ["https://sogo.africa/api/gift-cards/image/a.png"],
                "country_code": "US",
                "country_flag_url": "https://s3.amazonaws.com/rld-flags/us.svg",
                "redeem_instruction": {"concise": "Redeem online.", "verbose": "Long terms."},
            },
            {
                "product_id": 18272,
                "product_name": "ASOS US",
                "denomination_type": "RANGE",
                "min_recipient_denomination": "5.0000",
                "max_recipient_denomination": "100.0000",
                "fixed_recipient_denominations": [],
                "currency_code": "USD",
                "brand_name": "ASOS",
                "logo_urls": [],
                "country_code": "US",
                "redeem_instruction": {"concise": "Enter this URL to redeem."},
            },
        ],
    }
    p, _ = _patch(get=_resp(body))
    with p:
        products = await sogo.list_products(country_code="US", search=None)
    assert [x.id for x in products] == [1, 18272]
    pet, asos = products
    assert pet.currency == "USD" and pet.denomination_type == "fixed"
    assert pet.fixed_amounts == [Decimal("25"), Decimal("50")]
    assert pet.logo_url == "https://sogo.africa/api/gift-cards/image/a.png"
    assert pet.redeem_instructions == "Redeem online."
    assert asos.denomination_type == "range"
    assert (asos.min_amount, asos.max_amount) == (Decimal("5"), Decimal("100"))
    assert asos.logo_url is None
    assert asos.redeem_instructions == "Enter this URL to redeem."


@pytest.mark.asyncio
async def test_countries_parse_sogo_sandbox_shape(sogo):
    body = {
        "status": "success",
        "data": [
            {
                "country_code": "AF",
                "country_name": "Afghanistan",
                "country_flag_url": "https://s3.amazonaws.com/rld-flags/af.svg",
                "currency_code": "USD",
            }
        ],
    }
    p, _ = _patch(get=_resp(body))
    with p:
        cs = await sogo.list_countries()
    assert (cs[0].code, cs[0].name) == ("AF", "Afghanistan")
    assert cs[0].flag_url == "https://s3.amazonaws.com/rld-flags/af.svg"


@pytest.mark.asyncio
async def test_products_accept_top_level_list(sogo):
    body = [
        {
            "id": 1,
            "name": "n",
            "brand": "b",
            "country_code": "GB",
            "currency": "GBP",
            "denominations": [10],
        }
    ]
    p, _ = _patch(get=_resp(body))
    with p:
        products = await sogo.list_products(country_code=None, search="n")
    assert len(products) == 1 and products[0].fixed_amounts == [Decimal("10")]


@pytest.mark.asyncio
async def test_countries_and_calculate(sogo):
    p, _ = _patch(get=_resp({"countries": [{"code": "us", "name": "United States"}]}))
    with p:
        cs = await sogo.list_countries()
    assert cs[0].code == "US" and cs[0].flag_url is None

    p, inner = _patch(post=_resp({"data": {"exact_unit_price_ngn": "40850.50"}}))
    with p:
        q = await sogo.calculate(product_id=1, amount=Decimal("25"), quantity=2)
    assert q.unit_price_ngn == Decimal("40850.50")
    assert q.quantity == 2
    assert inner.post.call_args.args[0].endswith("/gift-cards/buy/calculate")
    assert "Idempotency-Key" not in inner.post.call_args.kwargs["headers"]


@pytest.mark.asyncio
async def test_error_messages_never_contain_body(sogo):
    body = {"error": {"code": "bad", "message": "SECRET-CODE-123"}, "x": "SECRET-CODE-123"}
    for status, exc_type in [(422, SogoPermanentError), (500, SogoTemporaryError)]:
        p, _ = _patch(post=_resp(body, status))
        with p, pytest.raises(exc_type) as ei:
            await sogo.buy(**_buy_kwargs())
        assert "SECRET-CODE-123" not in str(ei.value)
    # hostile code value is dropped, not echoed
    hostile = {"error": {"code": "SECRET-CODE-123 with spaces"}}
    p, _ = _patch(post=_resp(hostile, 422))
    with p, pytest.raises(SogoPermanentError) as ei:
        await sogo.buy(**_buy_kwargs())
    assert "SECRET-CODE-123" not in str(ei.value)
    assert ei.value.code is None
