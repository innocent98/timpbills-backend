"""Sogo bills client (betting funding): parsing and wire behaviour.

Bodies are copied from Sogo's OpenAPI examples (partner-v1.json, 2026-12-09),
not from a live capture. The live shapes are captured separately on staging.
"""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.integrations.sogo.client import SogoClient
from app.integrations.sogo.errors import SogoNotFound, SogoPermanentError, SogoTemporaryError
from app.integrations.sogo.fake import FakeSogoClient, bet_outcome_for


@pytest.fixture
def sogo(monkeypatch):
    monkeypatch.setattr(settings, "SOGO_SECRET_KEY", "sogo_sk_test_main")
    monkeypatch.setattr(settings, "SOGO_BILLS_SECRET_KEY", None)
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
    inner.post = AsyncMock(return_value=post)
    inner.get = AsyncMock(return_value=get)
    return patch("app.integrations.sogo.client._http", return_value=inner), inner


VERIFY_OK = {
    "message": "Account verified successfully.",
    "validation": {
        "name": "ADA OBI",
        "username": "adaobi",
        "account_identifier": "12341234",
        "provider": "bet9ja",
        "provider_label": "Bet9ja",
        "min_payable_amount": 100,
    },
}
VERIFY_SANDBOX = {"account_id": "12341234", "account_name": "Sandbox Account", "is_valid": True}

BET_201 = {
    "message": "Betting account funding is being processed.",
    "transaction": {
        "id": "01J0",
        "reference": "BILLABC123",
        "type": "bill_payment",
        "status": {"value": "processing", "is_final": False},
        "amount": {"raw": 2000, "formatted": "₦2,000.00", "currency": "NGN"},
        "fee": {"raw": 0},
        "metadata": {"bill_type": "betting", "provider": "bet9ja"},
        "failure_reason": None,
    },
}


async def test_parse_verify_both_shapes(sogo):
    ctx, _ = _patch(post=_resp(VERIFY_OK))
    with ctx:
        acct = await sogo.bet_verify_account(provider="bet9ja", account_id="12341234")
    assert acct.name == "ADA OBI"
    assert acct.min_payable_amount == Decimal("100")
    assert acct.account_identifier == "12341234"

    ctx, _ = _patch(post=_resp(VERIFY_SANDBOX))
    with ctx:
        acct = await sogo.bet_verify_account(provider="bet9ja", account_id="12341234")
    assert acct.name == "Sandbox Account"
    assert acct.min_payable_amount is None


async def test_verify_is_valid_false_is_a_definitive_refusal(sogo):
    ctx, _ = _patch(post=_resp({"account_id": "1", "account_name": "x", "is_valid": False}))
    with ctx, pytest.raises(SogoPermanentError) as ei:
        await sogo.bet_verify_account(provider="bet9ja", account_id="1")
    assert ei.value.http_status == 422


async def test_verify_422_is_permanent(sogo):
    ctx, _ = _patch(post=_resp({"message": "Account not found", "errors": {}}, 422))
    with ctx, pytest.raises(SogoPermanentError) as ei:
        await sogo.bet_verify_account(provider="bet9ja", account_id="12340000")
    assert ei.value.http_status == 422


async def test_parse_bet_transaction_amount_object(sogo):
    ctx, inner = _patch(post=_resp(BET_201, 201))
    with ctx:
        stx = await sogo.bet_fund(
            provider="bet9ja",
            account_id="12341234",
            amount=Decimal("2000"),
            idempotency_key="idem-1",
        )
    assert stx.status == "processing"
    assert stx.reference == "BILLABC123"
    assert stx.amount_ngn == Decimal("2000")
    assert stx.provider_cost == Decimal("2000")
    sent = inner.post.await_args.kwargs
    assert sent["json"] == {"provider": "bet9ja", "account_id": "12341234", "amount": 2000}
    assert sent["headers"]["Idempotency-Key"] == "idem-1"


async def test_bills_calls_use_bills_key_when_set(sogo, monkeypatch):
    monkeypatch.setattr(settings, "SOGO_BILLS_SECRET_KEY", "sogo_sk_test_bills")
    client = SogoClient()
    ctx, inner = _patch(post=_resp(VERIFY_OK))
    with ctx:
        await client.bet_verify_account(provider="bet9ja", account_id="12341234")
    assert inner.post.await_args.kwargs["headers"]["Authorization"] == "Bearer sogo_sk_test_bills"
    # Gift cards keep the original key.
    assert client._headers()["Authorization"] == "Bearer sogo_sk_test_main"


async def test_bills_key_falls_back_to_main_key(sogo):
    ctx, inner = _patch(post=_resp(VERIFY_OK))
    with ctx:
        await sogo.bet_verify_account(provider="bet9ja", account_id="12341234")
    assert inner.post.await_args.kwargs["headers"]["Authorization"] == "Bearer sogo_sk_test_main"


async def test_get_by_key_adds_type_query(sogo):
    ctx, inner = _patch(get=_resp(BET_201))
    with ctx:
        await sogo.get_bill_transaction("my-key", by_key=True)
        assert inner.get.await_args.kwargs["params"] == {"type": "bill_payment"}
        await sogo.get_bill_transaction("BILLABC123", by_key=False)
        assert inner.get.await_args.kwargs["params"] is None


async def test_get_by_key_404_is_not_found(sogo):
    ctx, _ = _patch(get=_resp({"error": {"code": "not_found"}}, 404))
    with ctx, pytest.raises(SogoNotFound):
        await sogo.get_bill_transaction("never-created", by_key=True)


async def test_missing_scope_is_permanent_with_code(sogo):
    ctx, _ = _patch(post=_resp({"error": {"code": "invalid_scope"}}, 403))
    with ctx, pytest.raises(SogoPermanentError) as ei:
        await sogo.bet_verify_account(provider="bet9ja", account_id="12341234")
    assert ei.value.code == "invalid_scope"


async def test_conflict_is_temporary(sogo):
    ctx, _ = _patch(post=_resp({"error": {"code": "idempotency_in_progress"}}, 409))
    with ctx, pytest.raises(SogoTemporaryError):
        await sogo.bet_fund(
            provider="bet9ja", account_id="1234", amount=Decimal("100"), idempotency_key="k"
        )


async def test_gift_card_amount_number_still_parses(sogo):
    body = {
        "transaction": {
            "reference": "SBXGC1",
            "status": "processing",
            "amount": 81700,
        }
    }
    ctx, _ = _patch(get=_resp(body))
    with ctx:
        stx = await sogo.get_transaction("SBXGC1")
    assert stx.amount_ngn == Decimal("81700")
    assert stx.provider_cost is None


def test_bet_outcome_rule():
    assert bet_outcome_for("12340000") == "refunded"
    assert bet_outcome_for("12349999") == "stuck"
    assert bet_outcome_for("12341234") == "completed"


async def test_fake_verify_and_fund():
    fake = FakeSogoClient()
    acct = await fake.bet_verify_account(provider="bet9ja", account_id="12341234")
    assert acct.account_identifier == "12341234"
    with pytest.raises(SogoPermanentError):
        await fake.bet_verify_account(provider="bet9ja", account_id="12340000")
    first = await fake.bet_fund(
        provider="bet9ja", account_id="12341234", amount=Decimal("500"), idempotency_key="k1"
    )
    again = await fake.bet_fund(
        provider="bet9ja", account_id="12341234", amount=Decimal("500"), idempotency_key="k1"
    )
    assert first.status == "processing"
    assert again.reference == first.reference
    assert (await fake.get_bill_transaction("k1", by_key=True)).reference == first.reference
