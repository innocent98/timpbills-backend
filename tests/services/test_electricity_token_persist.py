"""Electricity token + units persistence and "Token : " prefix stripping.

Bug (staging 2026-11-30): the VTPass token arrives as ``"Token : 2636..."``
and was stored verbatim; and an electricity purchase finalised by the
webhook / requery / reconcile path never wrote ``meta.token`` / ``meta.units``
at all, so the receipt had nothing to show.

Placeholder values only. Payload shape: the sandbox capture in
docs/sop/2026-08-15-vtpass-sandbox-integration-verification.md
(``content.transactions.token`` = ``"Token : <digits>"``, ``units``)."""

import uuid
from decimal import Decimal
from unittest.mock import patch

import pytest
from fakeredis.aioredis import FakeRedis

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.vtpass.client import translate_response
from app.integrations.vtpass.fake import FakeVTPassClient
from app.integrations.vtpass.schemas import BillDeliveryStatus
from app.services.bill_service import BillService
from app.services.delivered_items import (
    extract_electricity_token_units,
    normalize_meter_token,
)
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService

DIGITS = "26362054405982757802"


def _envelope(token: str | None = f"Token : {DIGITS}", units: str | None = "79.9") -> dict:
    """VTPass pay / requery / webhook envelope (same shape for all three)."""
    tx: dict = {"status": "delivered", "amount": 5000, "transactionId": "VT1"}
    if token is not None:
        tx["token"] = token
    if units is not None:
        tx["units"] = units
    return {"code": "000", "response_description": "TRANSACTION SUCCESSFUL",
            "content": {"transactions": tx}}


# ── normalisation ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "value,expected",
    [
        (f"Token : {DIGITS}", DIGITS),
        (f"Token: {DIGITS}", DIGITS),
        (f"token:{DIGITS}", DIGITS),
        (f"  TOKEN   :   {DIGITS}  ", DIGITS),
        (DIGITS, DIGITS),
        ("1234-5678-9012-3456-7890", "1234-5678-9012-3456-7890"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_meter_token(value, expected):
    assert normalize_meter_token(value) == expected


def test_extract_from_envelope_nested_content():
    assert extract_electricity_token_units(_envelope()) == (DIGITS, "79.9")


def test_extract_prefers_top_level_raw_keys_set_by_the_client():
    raw = {**_envelope(token="Token : 1"), "token": f"Token : {DIGITS}", "units": "5"}
    assert extract_electricity_token_units(raw) == (DIGITS, "5")


def test_extract_purchased_code_fallback():
    raw = {"code": "000", "purchased_code": f"Token : {DIGITS}",
           "content": {"transactions": {"status": "delivered"}}}
    assert extract_electricity_token_units(raw) == (DIGITS, None)


def test_extract_fallback_ignores_free_text():
    raw = {"purchased_code": "Token : 1234 Units : 79.9 kWh", "content": {}}
    assert extract_electricity_token_units(raw) == (None, None)


def test_extract_nothing():
    assert extract_electricity_token_units(_envelope(token=None, units=None)) == (None, None)
    assert extract_electricity_token_units({}) == (None, None)


# ── helpers ─────────────────────────────────────────────────────────────


def _seed_user(db) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"el-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Token Test",
        password_hash="x",
        is_active=True,
    )
    db.add(user)
    db.flush()
    db.add(Wallet(id=uuid.uuid4(), user_id=user.id, balance=Decimal("50000.00"),
                  balance_cap=Decimal("500000.00")))
    db.commit()
    return user


def _svc(db, provider=None) -> BillService:
    return BillService(
        db=db,
        tx_svc=TransactionService(db=db),
        wallet_svc=WalletService(db=db),
        provider=provider or FakeVTPassClient(),
        redis=FakeRedis(decode_responses=True),
    )


def _processing_electricity_tx(db, user, meta_extra: dict | None = None):
    meta = {"service_id": "ikeja-electric", "meter_number": "04123456789",
            "meter_type": "prepaid", **(meta_extra or {})}
    tx = TransactionService(db=db).create(
        user_id=user.id, type=TransactionType.electricity,
        amount=Decimal("5000.00"), meta=meta,
    )
    TransactionService(db=db).transition(
        tx, to_status=TransactionStatus.processing, reason="test",
    )
    return tx


def _translate(body: dict):
    return translate_response(body, request_id="REQ", requested=Decimal("5000.00"))


# ── async finalisation persists token + units ───────────────────────────


def test_webhook_or_requery_envelope_persists_stripped_token_and_units(db_session):
    user = _seed_user(db_session)
    tx = _processing_electricity_tx(db_session, user)
    result = _translate(_envelope())
    assert result.status == BillDeliveryStatus.delivered

    _svc(db_session).apply_provider_result(tx=tx, amount=tx.amount, result=result)
    db_session.expire_all()

    assert tx.status == TransactionStatus.success
    assert tx.meta["token"] == DIGITS
    assert tx.meta["units"] == "79.9"
    assert tx.meta["vtpass_transaction_id"] == "VT1"


def test_pending_then_requery_delivered_persists_token(db_session):
    user = _seed_user(db_session)
    tx = _processing_electricity_tx(db_session, user)
    svc = _svc(db_session)
    pending = {"code": "099", "response_description": "PENDING", "content": {}}
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=_translate(pending))
    assert "token" not in tx.meta

    requery = {**_envelope(), "code": "001"}
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=_translate(requery))
    db_session.expire_all()
    assert tx.status == TransactionStatus.success
    assert tx.meta["token"] == DIGITS


def test_existing_token_is_not_overwritten(db_session):
    user = _seed_user(db_session)
    tx = _processing_electricity_tx(
        db_session, user, {"token": "FIRSTTOKEN", "units": "1.0"},
    )
    _svc(db_session).apply_provider_result(
        tx=tx, amount=tx.amount, result=_translate(_envelope()),
    )
    db_session.expire_all()
    assert tx.status == TransactionStatus.success
    assert tx.meta["token"] == "FIRSTTOKEN"
    assert tx.meta["units"] == "1.0"


def test_delivered_without_token_leaves_meta_untouched(db_session):
    user = _seed_user(db_session)
    tx = _processing_electricity_tx(db_session, user)
    _svc(db_session).apply_provider_result(
        tx=tx, amount=tx.amount, result=_translate(_envelope(token=None, units=None)),
    )
    db_session.expire_all()
    assert tx.status == TransactionStatus.success
    assert "token" not in tx.meta and "units" not in tx.meta


def test_non_electricity_tx_never_gets_a_token(db_session):
    user = _seed_user(db_session)
    tx = TransactionService(db=db_session).create(
        user_id=user.id, type=TransactionType.airtime, amount=Decimal("5000.00"),
        meta={"service_id": "mtn"},
    )
    TransactionService(db=db_session).transition(
        tx, to_status=TransactionStatus.processing, reason="test",
    )
    _svc(db_session).apply_provider_result(
        tx=tx, amount=tx.amount, result=_translate(_envelope()),
    )
    db_session.expire_all()
    assert "token" not in tx.meta


def test_async_path_fires_electricity_token_notification(db_session):
    user = _seed_user(db_session)
    tx = _processing_electricity_tx(db_session, user)
    with patch("app.workers.tasks.notification_tasks.dispatch_delay") as dispatch:
        _svc(db_session).apply_provider_result(
            tx=tx, amount=tx.amount, result=_translate(_envelope()),
        )
    events = [c.kwargs["event"].value for c in dispatch.call_args_list]
    assert "electricity_token_delivered" in events
    ctx = next(
        c.kwargs["context"] for c in dispatch.call_args_list
        if c.kwargs["event"].value == "electricity_token_delivered"
    )
    assert ctx["token"] == DIGITS  # no "Token : " prefix in the email/push
    assert ctx["units"] == "79.9"


# ── sync path ───────────────────────────────────────────────────────────


class _PrefixedProvider:
    """Fake whose electricity purchase returns the real prefixed token."""

    def __init__(self) -> None:
        self._inner = FakeVTPassClient()

    async def purchase_electricity(self, **kw):
        body = _envelope()
        return translate_response(
            body, request_id=kw["request_id"], requested=kw["amount_ngn"],
            pay_response=True,
        ).model_copy(update={"raw": {**body, "token": f"Token : {DIGITS}",
                                      "units": "79.9"}})

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.mark.asyncio
async def test_sync_purchase_stores_digits_only_token(db_session):
    user = _seed_user(db_session)
    svc = _svc(db_session, provider=_PrefixedProvider())
    result = await svc.purchase_electricity(
        user_id=user.id, service_id="ikeja-electric", meter_number="04123456789",
        meter_type="prepaid", amount_ngn=Decimal("5000.00"), phone="08012345678",
    )
    db_session.expire_all()
    assert result.tx.meta["token"] == DIGITS
    assert result.tx.meta["units"] == "79.9"
