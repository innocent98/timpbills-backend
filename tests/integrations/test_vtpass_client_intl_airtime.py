"""Real VTPassClient: international airtime catalog. Bodies follow the
documented VTPass response shapes (placeholder-free public catalog data)."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.integrations.vtpass.client import VTPassClient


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
