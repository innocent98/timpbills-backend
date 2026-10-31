"""Real VTPassClient: WAEC / JAMB purchase wire shapes and JAMB profile
verification. The WAEC response comes from the sandbox capture in
docs/captures/vtpass-education/ (placeholder values, real structure).

The JAMB merchant-verify and JAMB pay bodies below are NOT sandbox
captures: their shapes follow the VTPass docs and are labelled as such.
"""

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.integrations.vtpass.base import (
    ProviderPermanentFailure,
    ProviderTemporaryFailure,
)
from app.integrations.vtpass.client import VTPassClient
from app.integrations.vtpass.schemas import BillDeliveryStatus, JambValidation

CAPTURES = Path(__file__).parents[2] / "docs" / "captures" / "vtpass-education"


@pytest.fixture
def vtpass_client(monkeypatch):
    monkeypatch.setattr(settings, "VTPASS_API_KEY", "test-api-key")
    monkeypatch.setattr(settings, "VTPASS_SECRET_KEY", "test-secret-key")
    monkeypatch.setattr(settings, "VTPASS_PUBLIC_KEY", "test-public-key")
    monkeypatch.setattr(settings, "VTPASS_BASE_URL", "https://sandbox.vtpass.test")
    return VTPassClient()


def _resp(body: dict, status: int = 200) -> MagicMock:
    r = MagicMock(spec=httpx.Response)
    r.status_code = status
    r.json = MagicMock(return_value=body)
    r.text = ""
    return r


def _patch_client(*, post_return=None):
    inner = MagicMock()
    inner.post = AsyncMock(return_value=post_return)
    return patch("app.integrations.vtpass.client._http", return_value=inner), inner


@pytest.mark.asyncio
async def test_purchase_education_waec_wire_shape_and_real_capture(vtpass_client):
    body = json.loads((CAPTURES / "waec_quantity_2_pay.json").read_text())
    patcher, inner = _patch_client(post_return=_resp(body))
    with patcher:
        result = await vtpass_client.purchase_education(
            request_id="TMP-261031-1",
            service_id="waec",
            variation_code="waecdirect",
            quantity=2,
            phone="08011111111",
            amount_ngn=Decimal("1800.00"),
        )
    call = inner.post.call_args
    assert call.args[0].endswith("/api/pay")
    # Same payload the sandbox capture was made with (no amount, no billersCode).
    assert call.kwargs["json"] == {
        "request_id": "TMP-261031-1",
        "serviceID": "waec",
        "variation_code": "waecdirect",
        "quantity": 2,
        "phone": "08011111111",
    }
    assert result.status == BillDeliveryStatus.delivered
    # transactions.amount is already the full total for quantity 2.
    assert result.delivered_amount_ngn == Decimal("1800.00")
    assert len(result.raw["cards"]) == 3  # sandbox sent 3 for quantity 2


@pytest.mark.asyncio
async def test_purchase_education_waec_registration_wire_shape(vtpass_client):
    patcher, inner = _patch_client(post_return=_resp({"code": "000", "content": {}}))
    with patcher:
        await vtpass_client.purchase_education(
            request_id="TMP-261031-2",
            service_id="waec-registration",
            variation_code="waec-registraion",
            quantity=3,
            phone="08011111111",
            amount_ngn=Decimal("43350.00"),
        )
    sent = inner.post.call_args.kwargs["json"]
    assert sent["serviceID"] == "waec-registration"
    assert sent["quantity"] == 3
    assert "billersCode" not in sent


@pytest.mark.asyncio
async def test_purchase_education_jamb_wire_shape(vtpass_client):
    """Shape from the VTPass docs (no sandbox JAMB pay capture exists)."""
    patcher, inner = _patch_client(post_return=_resp({"code": "000", "content": {}}))
    with patcher:
        await vtpass_client.purchase_education(
            request_id="TMP-261031-3",
            service_id="jamb",
            variation_code="utme-mock",
            quantity=1,
            phone="08011111111",
            amount_ngn=Decimal("7700.00"),
            profile_id="0123456789",
        )
    sent = inner.post.call_args.kwargs["json"]
    assert sent == {
        "request_id": "TMP-261031-3",
        "serviceID": "jamb",
        "billersCode": "0123456789",
        "variation_code": "utme-mock",
        "phone": "08011111111",
        "amount": 7700,
    }


@pytest.mark.asyncio
async def test_validate_jamb_profile_wire_shape_and_result(vtpass_client):
    """Body shape follows the VTPass docs (Customer_Name under content)."""
    body = {"code": "000", "content": {"Customer_Name": "PLACEHOLDER NAME"}}
    patcher, inner = _patch_client(post_return=_resp(body))
    with patcher:
        result = await vtpass_client.validate_jamb_profile(
            request_id="TMPMV-1",
            profile_id="0123456789",
            variation_code="utme-mock",
        )
    call = inner.post.call_args
    assert call.args[0].endswith("/api/merchant-verify")
    assert call.kwargs["json"] == {
        "billersCode": "0123456789",
        "serviceID": "jamb",
        "type": "utme-mock",
    }
    assert call.kwargs["headers"]["secret-key"] == "test-secret-key"
    assert result == JambValidation(
        profile_id="0123456789",
        variation_code="utme-mock",
        customer_name="PLACEHOLDER NAME",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"code": "000", "content": {"Customer_Name": ""}},
        {"code": "000", "content": {"Customer_Name": "   "}},
        {"code": "000", "content": {}},
        {"code": "000", "content": {"error": "Invalid Profile"}},
        {"code": "011", "response_description": "INVALID ARGUMENTS"},
    ],
)
async def test_validate_jamb_profile_empty_name_or_bad_code_is_permanent(vtpass_client, body):
    patcher, _ = _patch_client(post_return=_resp(body))
    with patcher, pytest.raises(ProviderPermanentFailure):
        await vtpass_client.validate_jamb_profile(
            request_id="TMPMV-2",
            profile_id="0123456789",
            variation_code="utme-mock",
        )


@pytest.mark.asyncio
async def test_validate_jamb_profile_transport_error_is_temporary(vtpass_client):
    inner = MagicMock()
    inner.post = AsyncMock(side_effect=httpx.ConnectTimeout("slow"))
    with (
        patch("app.integrations.vtpass.client._http", return_value=inner),
        pytest.raises(ProviderTemporaryFailure),
    ):
        await vtpass_client.validate_jamb_profile(
            request_id="TMPMV-3",
            profile_id="0123456789",
            variation_code="utme-mock",
        )
