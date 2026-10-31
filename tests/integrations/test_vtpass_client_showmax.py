"""Real VTPassClient: Showmax plans and purchase. Response bodies come from
the sandbox captures in docs/captures/vtpass-education/ (placeholder values,
real structure)."""

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.integrations.vtpass.base import ProviderTemporaryFailure
from app.integrations.vtpass.client import VTPassClient
from app.integrations.vtpass.schemas import BillDeliveryStatus, CablePlanList

CAPTURES = Path(__file__).parents[2] / "docs" / "captures" / "vtpass-education"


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


def _patch_client(*, post_return=None, get_return=None):
    inner = MagicMock()
    inner.post = AsyncMock(return_value=post_return)
    inner.get = AsyncMock(return_value=get_return)
    return patch("app.integrations.vtpass.client._http", return_value=inner), inner


@pytest.mark.asyncio
async def test_purchase_showmax_wire_shape_and_real_capture(vtpass_client):
    body = json.loads((CAPTURES / "showmax_pay.json").read_text())
    patcher, inner = _patch_client(post_return=_resp(body))
    with patcher:
        result = await vtpass_client.purchase_showmax(
            request_id="TMP-261031-1",
            phone="08011111111",
            variation_code="full_3",
            amount_ngn=Decimal("8400.00"),
        )
    call = inner.post.call_args
    assert call.args[0].endswith("/api/pay")
    assert call.kwargs["json"] == {
        "request_id": "TMP-261031-1",
        "serviceID": "showmax",
        "billersCode": "08011111111",
        "variation_code": "full_3",
        "phone": "08011111111",
    }
    assert result.status == BillDeliveryStatus.delivered
    # The capture shows total_amount 8416 and a 100 fee; delivered follows
    # the plan amount, so no partial refund can fire on the fee.
    assert result.delivered_amount_ngn == Decimal("8400.00")
    assert result.raw["Voucher"] == ["PLACEHOLDER-VOUCHER"]


@pytest.mark.asyncio
async def test_list_service_plans_reads_variations_and_dedupes(vtpass_client):
    body = {
        "content": {
            "ServiceName": "ShowMax",
            "serviceID": "showmax",
            "variations": [
                {
                    "variation_code": "full_3",
                    "name": "Full 3 Months",
                    "variation_amount": "8400.00",
                    "fixedPrice": "Yes",
                },
                {
                    "variation_code": "full_3",
                    "name": "Full 3 Months",
                    "variation_amount": "8400.00",
                    "fixedPrice": "Yes",
                },
                {
                    "variation_code": "sports-only-1",
                    "name": "Sports Only",
                    "variation_amount": "2900.00",
                    "fixedPrice": "Yes",
                },
            ],
        }
    }
    patcher, inner = _patch_client(get_return=_resp(body))
    with patcher:
        plans = await vtpass_client.list_service_plans(service_id="showmax")
    assert isinstance(plans, CablePlanList)
    assert [v.variation_code for v in plans.variations] == ["full_3", "sports-only-1"]
    assert plans.variations[0].price_ngn == Decimal("8400.00")
    assert inner.get.call_args.kwargs["params"] == {"serviceID": "showmax"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectTimeout("t"),
        httpx.WriteTimeout("t"),
        httpx.PoolTimeout("t"),
        httpx.RemoteProtocolError("t"),
        httpx.ReadTimeout("t"),
    ],
)
async def test_transport_errors_become_temporary_failures(vtpass_client, exc):
    inner = MagicMock()
    inner.post = AsyncMock(side_effect=exc)
    inner.get = AsyncMock(side_effect=exc)
    with patch("app.integrations.vtpass.client._http", return_value=inner):
        with pytest.raises(ProviderTemporaryFailure):
            await vtpass_client._post("/api/pay", {}, use_secret_key=True)
        with pytest.raises(ProviderTemporaryFailure):
            await vtpass_client._get("/api/service-variations", {})
