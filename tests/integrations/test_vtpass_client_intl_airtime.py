"""Real VTPassClient: international airtime catalog. Bodies follow the
documented VTPass response shapes (placeholder-free public catalog data)."""

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.integrations.vtpass.client import VTPassClient
from app.integrations.vtpass.schemas import BillDeliveryStatus


CAPTURES = Path(__file__).parents[2] / "docs" / "captures" / "vtpass-intl-airtime"


@pytest.fixture
def vtpass_client(monkeypatch):
    monkeypatch.setattr(settings, "VTPASS_API_KEY", "test-api-key")
    monkeypatch.setattr(settings, "VTPASS_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(settings, "VTPASS_PUBLIC_KEY", "test-public-key")
    monkeypatch.setattr(settings, "VTPASS_BASE_URL", "https://sandbox.vtpass.test")
    return VTPassClient()


def _resp(body: dict) -> MagicMock:
    r = MagicMock(spec=httpx.Response)
    r.status_code = 200
    r.json = MagicMock(return_value=body)
    r.text = ""
    return r


def _patch_get(*bodies):
    inner = MagicMock()
    inner.get = AsyncMock(side_effect=[_resp(b) for b in bodies])
    return patch("app.integrations.vtpass.client._http", return_value=inner), inner


@pytest.mark.asyncio
async def test_list_intl_countries_maps_fields(vtpass_client):
    body = {
        "content": {
            "countries": [
                {
                    "code": "GH",
                    "flag": "https://img.test/gh.png",
                    "name": "Ghana",
                    "currency": "GHS",
                    "prefix": "+233",
                },
            ]
        }
    }
    patcher, inner = _patch_get(body)
    with patcher:
        out = await vtpass_client.list_intl_countries()
    assert inner.get.call_args.args[0].endswith("/api/get-international-airtime-countries")
    assert len(out) == 1
    c = out[0]
    assert (c.code, c.name, c.currency, c.dial_prefix, c.flag_url) == (
        "GH",
        "Ghana",
        "GHS",
        "+233",
        "https://img.test/gh.png",
    )


@pytest.mark.asyncio
async def test_list_intl_operators_checks_product_types_first(vtpass_client):
    types = {
        "content": [
            {"product_type_id": 2, "name": "Mobile Data"},
            {"product_type_id": 1, "name": "Mobile Top Up"},
        ]
    }
    ops = {
        "content": [
            {"operator_id": 5, "name": "Ghana MTN", "operator_image": "https://img.test/mtn.png"},
        ]
    }
    patcher, inner = _patch_get(types, ops)
    with patcher:
        out = await vtpass_client.list_intl_operators(country_code="GH")
    first, second = inner.get.call_args_list
    assert first.args[0].endswith("/api/get-international-airtime-product-types")
    assert first.kwargs["params"] == {"code": "GH"}
    assert second.args[0].endswith("/api/get-international-airtime-operators")
    assert second.kwargs["params"] == {"code": "GH", "product_type_id": 1}
    assert [(o.operator_id, o.name, o.image_url) for o in out] == [
        ("5", "Ghana MTN", "https://img.test/mtn.png"),
    ]


@pytest.mark.asyncio
async def test_no_topup_product_type_returns_empty_without_asking_operators(vtpass_client):
    types = {"content": [{"product_type_id": 2, "name": "Mobile Data"}]}
    patcher, inner = _patch_get(types)
    with patcher:
        out = await vtpass_client.list_intl_operators(country_code="GB")
    assert out == []
    assert inner.get.call_count == 1


LIVE_VARIATIONS = {
    "content": {
        "serviceID": "foreign-airtime",
        "currency": "GHS",
        "variations": [
            {
                "variation_code": "5", "name": "Enter flexible amount", "fixedPrice": "No",
                "variation_amount": None, "variation_amount_min": 1,
                "variation_amount_max": 500, "variation_rate": 132.23,
                "charged_amount": None, "charged_currency": "NGN",
            },
            {
                "variation_code": "18263", "name": "2.50GHS IDD Bundle", "fixedPrice": "Yes",
                "variation_amount": "2.50", "variation_amount_min": "2.50",
                "variation_amount_max": "2.50", "variation_rate": 132.224,
                "charged_amount": "330.56", "charged_currency": "NGN",
            },
            {
                # Sandbox row shape: no rate, no charge, price 0.00.
                "variation_code": "4987", "name": "160 -2000 GMD Top Up",
                "variation_amount": "0.00", "fixedPrice": "Yes",
            },
        ],
    }
}


@pytest.mark.asyncio
async def test_list_intl_variations_parses_flexible_and_fixed(vtpass_client):
    patcher, inner = _patch_get(LIVE_VARIATIONS)
    with patcher:
        out = await vtpass_client.list_intl_variations(operator_id="5")
    inner.get.assert_awaited_once()
    assert inner.get.await_args.kwargs["params"] == {
        "serviceID": "foreign-airtime", "operator_id": "5", "product_type_id": 1,
    }
    assert out.currency == "GHS"
    flexible, fixed = out.variations
    assert (flexible.fixed, flexible.rate) == (False, Decimal("132.23"))
    assert (flexible.min_amount, flexible.max_amount) == (Decimal("1"), Decimal("500"))
    assert flexible.charged_amount_ngn is None
    assert (fixed.fixed, fixed.charged_amount_ngn) == (True, Decimal("330.56"))
    assert fixed.foreign_amount == Decimal("2.50")


@pytest.mark.asyncio
async def test_list_intl_variations_drops_unpriced_rows_and_tolerates_empty(vtpass_client):
    patcher, _ = _patch_get(
        {"content": {"variations": [
            {"variation_code": "1", "variation_amount": "0.00", "fixedPrice": "Yes"},
            {"variation_code": "2", "fixedPrice": "No", "variation_rate": 0},
        ]}},
        {"content": {}},
    )
    with patcher:
        unpriced = await vtpass_client.list_intl_variations(operator_id="5")
        empty = await vtpass_client.list_intl_variations(operator_id="6")
    assert unpriced.variations == []
    assert empty.variations == []


@pytest.mark.asyncio
async def test_purchase_intl_airtime_payload_and_echoed_amount(vtpass_client):
    cap = json.loads((CAPTURES / "pay-ranged-5.json").read_text())["response"]
    inner = MagicMock()
    inner.post = AsyncMock(return_value=_resp(cap))
    with patch("app.integrations.vtpass.client._http", return_value=inner):
        out = await vtpass_client.purchase_intl_airtime(
            request_id="R1", recipient="233241234567", customer_phone="08011111111",
            email="e@e.co", country_code="GH", operator_id="5", variation_code="5",
            foreign_amount=Decimal("5"), amount_ngn=Decimal("661.15"),
        )
    assert inner.post.await_args.kwargs["json"] == {
        "request_id": "R1", "serviceID": "foreign-airtime",
        "billersCode": "233241234567", "phone": "08011111111", "email": "e@e.co",
        "variation_code": "5", "operator_id": "5", "country_code": "GH",
        "product_type_id": 1, "amount": 5.0,
    }
    assert out.status.value == "delivered"
    assert out.requested_amount_ngn == Decimal("661.15")


@pytest.mark.asyncio
async def test_purchase_intl_airtime_rejection_is_final_at_once(vtpass_client):
    """A pay refused with a rejection code bought nothing: it fails now
    rather than waiting for the requery window."""
    body = {"code": "087", "response_description": "INVALID CREDENTIALS"}
    inner = MagicMock()
    inner.post = AsyncMock(return_value=_resp(body))
    with patch("app.integrations.vtpass.client._http", return_value=inner):
        result = await vtpass_client.purchase_intl_airtime(
            request_id="R2", recipient="233241234567", customer_phone="08011111111",
            email="e@e.co", country_code="GH", operator_id="5", variation_code="5",
            foreign_amount=Decimal("5"), amount_ngn=Decimal("661.15"),
        )
    assert result.status is BillDeliveryStatus.failed


@pytest.mark.asyncio
async def test_list_intl_variations_bad_rate_and_missing_currency(vtpass_client):
    flexible = LIVE_VARIATIONS["content"]["variations"][0]
    patcher, _ = _patch_get(
        {"content": {"currency": "GHS", "variations": [{**flexible, "variation_rate": "n/a"}]}},
        {"content": {"variations": [flexible]}},
    )
    with patcher:
        bad_rate = await vtpass_client.list_intl_variations(operator_id="5")
        no_currency = await vtpass_client.list_intl_variations(operator_id="5")
    assert bad_rate.variations == []
    assert no_currency.variations == []
