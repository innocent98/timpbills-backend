"""BillService Showmax: plan catalogue and purchase. Money path."""

import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fakeredis.aioredis import FakeRedis

from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.vtpass.base import ProviderTemporaryFailure
from app.integrations.vtpass.client import translate_response
from app.integrations.vtpass.fake import FakeVTPassClient
from app.integrations.vtpass.schemas import (
    BillDeliveryStatus,
    BillPurchaseResponse,
    CablePlanList,
    CablePlanVariation,
)
from app.services.bill_service import BillService, CablePlanNotFound, PriceChanged
from app.services.transaction_service import TransactionService
from app.services.wallet_service import InsufficientBalance, WalletService

CAPTURES = Path(__file__).parents[2] / "docs" / "captures" / "vtpass-education"


def _svc(db, provider, redis) -> BillService:
    return BillService(
        db=db,
        tx_svc=TransactionService(db=db),
        wallet_svc=WalletService(db=db),
        provider=provider,
        redis=redis,
    )


def _user(db, balance=Decimal("20000.00")) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"smx-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Showmax Test",
        password_hash="x",
        is_active=True,
    )
    db.add(user)
    db.flush()
    db.add(
        Wallet(
            id=uuid.uuid4(),
            user_id=user.id,
            balance=balance,
            balance_cap=Decimal("100000.00"),
        )
    )
    db.commit()
    return user


def _balance(db, user_id) -> Decimal:
    db.expire_all()
    return db.query(Wallet).filter(Wallet.user_id == user_id).one().balance


class _RepeatingProvider:
    """Fake that repeats a variation, as VTPass can."""

    def __init__(self, inner: FakeVTPassClient) -> None:
        self._inner = inner
        self.list_calls = 0

    async def list_service_plans(self, *, service_id: str) -> CablePlanList:
        self.list_calls += 1
        plan = CablePlanVariation(
            variation_code="full_3",
            name="Full 3 Months",
            price_ngn=Decimal("8400.00"),
            validity="3 months",
        )
        return CablePlanList(service_id=service_id, variations=[plan, plan])

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.mark.asyncio
async def test_list_service_plans_dedupes_and_caches(db_session):
    redis = FakeRedis(decode_responses=True)
    provider = _RepeatingProvider(FakeVTPassClient())
    svc = _svc(db_session, provider, redis)
    plans = await svc.list_service_plans("showmax")
    assert isinstance(plans, CablePlanList)
    assert [v.variation_code for v in plans.variations] == ["full_3"]
    assert await redis.ttl("vtpass:plans:showmax") > 0
    again = await svc.list_service_plans("showmax")
    assert again == plans
    assert provider.list_calls == 1  # second call was served from the cache


@pytest.mark.asyncio
async def test_purchase_showmax_debits_server_price_and_stores_meta(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    result = await svc.purchase_showmax(
        user_id=user.id,
        phone="08011111111",
        variation_code="full_3",
        expected_amount=Decimal("8500.00"),
    )
    tx = result.tx
    assert tx.type is TransactionType.cable
    assert tx.status is TransactionStatus.success
    assert tx.amount == Decimal("8500.00")
    assert tx.fee == Decimal("100.00")
    assert tx.meta["plan_price"] == "8400.00"
    assert "partial_delivery" not in tx.meta
    assert tx.meta["service_id"] == "showmax"
    assert tx.meta["provider"] == "Showmax"
    assert tx.meta["quantity"] == 1
    assert tx.meta["plan_code"] == "full_3"
    assert tx.meta["delivered_items"][0]["kind"] == "voucher"
    assert tx.meta["delivered_items"][0]["value"]
    assert _balance(db_session, user.id) == Decimal("11500.00")


@pytest.mark.asyncio
async def test_stale_expected_amount_raises_before_any_tx_or_debit(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    with pytest.raises(PriceChanged) as exc:
        await svc.purchase_showmax(
            user_id=user.id,
            phone="08011111111",
            variation_code="full_3",
            expected_amount=Decimal("7000.00"),
        )
    assert exc.value.current_amount == Decimal("8500.00")
    assert db_session.query(Transaction).filter_by(user_id=user.id).count() == 0
    assert _balance(db_session, user.id) == Decimal("20000.00")


class _SpyProvider(FakeVTPassClient):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.sent: list[Decimal] = []

    async def purchase_showmax(self, *, request_id, phone, variation_code, amount_ngn):
        self.sent.append(amount_ngn)
        return await super().purchase_showmax(
            request_id=request_id,
            phone=phone,
            variation_code=variation_code,
            amount_ngn=amount_ngn,
        )


@pytest.mark.asyncio
async def test_vtpass_gets_the_plan_price_never_the_fee(db_session):
    user = _user(db_session)
    provider = _SpyProvider()
    svc = _svc(db_session, provider, FakeRedis(decode_responses=True))
    await svc.purchase_showmax(
        user_id=user.id,
        phone="08011111111",
        variation_code="full_3",
        expected_amount=Decimal("8500.00"),
    )
    assert provider.sent == [Decimal("8400.00")]


@pytest.mark.asyncio
async def test_plan_price_without_the_fee_is_price_changed(db_session):
    """An old build sends the plan price: no debit, and it learns the total."""
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    with pytest.raises(PriceChanged) as exc:
        await svc.purchase_showmax(
            user_id=user.id,
            phone="08011111111",
            variation_code="full_3",
            expected_amount=Decimal("8400.00"),
        )
    assert exc.value.current_amount == Decimal("8500.00")
    assert _balance(db_session, user.id) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_fee_setting_changes_the_total_without_code(db_session, monkeypatch):
    monkeypatch.setattr(settings, "BILL_SHOWMAX_SERVICE_FEE", Decimal("0.00"))
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    result = await svc.purchase_showmax(
        user_id=user.id,
        phone="08011111111",
        variation_code="full_3",
        expected_amount=Decimal("8400.00"),
    )
    assert result.tx.amount == Decimal("8400.00")
    assert result.tx.fee == Decimal("0.00")


def _fee_tx(db, user):
    wallet = WalletService(db=db)
    wallet.debit(user_id=user.id, amount=Decimal("8500.00"))
    svc_tx = TransactionService(db=db)
    tx = svc_tx.create(
        user_id=user.id,
        type=TransactionType.cable,
        amount=Decimal("8500.00"),
        fee=Decimal("100.00"),
        meta={
            "service_id": "showmax",
            "provider": "Showmax",
            "quantity": 1,
            "phone": "08011111111",
            "plan_code": "full_3",
            "plan_name": "Full 3 Months",
        },
    )
    svc_tx.transition(
        tx, to_status=TransactionStatus.processing, reason="wallet_debit",
    )
    return tx


@pytest.mark.asyncio
async def test_full_delivery_with_fee_is_not_a_partial_refund(db_session):
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    user = _user(db_session)
    tx = _fee_tx(db_session, user)
    body = json.loads((CAPTURES / "showmax_pay.json").read_text())
    real = translate_response(body, request_id="TMP-REAL", requested=Decimal("8400.00"))
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=real)
    assert tx.status is TransactionStatus.success
    assert "partial_delivery" not in tx.meta
    assert _balance(db_session, user.id) == Decimal("11500.00")


@pytest.mark.asyncio
async def test_real_partial_with_fee_refunds_only_the_plan_shortfall(db_session):
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    user = _user(db_session)
    tx = _fee_tx(db_session, user)
    body = json.loads((CAPTURES / "showmax_pay.json").read_text())
    real = translate_response(body, request_id="TMP-REAL", requested=Decimal("8400.00"))
    real = real.model_copy(update={"delivered_amount_ngn": Decimal("8000.00")})
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=real)
    assert tx.meta["shortfall_ngn"] == "400.00"
    assert _balance(db_session, user.id) == Decimal("11900.00")


@pytest.mark.asyncio
async def test_failed_purchase_refunds_the_fee_too(db_session):
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    user = _user(db_session)
    tx = _fee_tx(db_session, user)
    failed = BillPurchaseResponse(
        request_id="TMP-F",
        transaction_id="",
        status=BillDeliveryStatus.failed,
        code="016",
        requested_amount_ngn=Decimal("8400.00"),
        delivered_amount_ngn=Decimal("0.00"),
        raw={},
    )
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=failed)
    assert tx.status is TransactionStatus.failed
    assert _balance(db_session, user.id) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_purchase_ignores_stale_browse_cache(db_session):
    """A price in the browse cache must not decide the charge."""
    user = _user(db_session)
    redis = FakeRedis(decode_responses=True)
    stale = CablePlanList(
        service_id="showmax",
        variations=[
            CablePlanVariation(
                variation_code="full_3",
                name="Full 3 Months",
                price_ngn=Decimal("7000.00"),
                validity="3 months",
            ),
        ],
    )
    await redis.set("vtpass:plans:showmax", stale.model_dump_json(), ex=1800)
    svc = _svc(db_session, FakeVTPassClient(), redis)
    with pytest.raises(PriceChanged):
        await svc.purchase_showmax(
            user_id=user.id,
            phone="08011111111",
            variation_code="full_3",
            expected_amount=Decimal("7000.00"),
        )
    assert _balance(db_session, user.id) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_unknown_variation_raises_before_any_tx(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    with pytest.raises(CablePlanNotFound):
        await svc.purchase_showmax(
            user_id=user.id,
            phone="08011111111",
            variation_code="nope",
            expected_amount=Decimal("100.00"),
        )
    assert db_session.query(Transaction).filter_by(user_id=user.id).count() == 0


@pytest.mark.asyncio
async def test_insufficient_balance_does_not_call_provider(db_session):
    user = _user(db_session, balance=Decimal("100.00"))
    fake = FakeVTPassClient()
    calls = []

    async def _spy(**kw):
        calls.append(kw)

    fake.purchase_showmax = _spy
    svc = _svc(db_session, fake, FakeRedis(decode_responses=True))
    with pytest.raises(InsufficientBalance):
        await svc.purchase_showmax(
            user_id=user.id,
            phone="08011111111",
            variation_code="full_3",
            expected_amount=Decimal("8500.00"),
        )
    assert calls == []
    assert _balance(db_session, user.id) == Decimal("100.00")


@pytest.mark.asyncio
async def test_real_capture_with_vtpass_fee_triggers_no_partial_refund(db_session):
    """The sandbox capture shows convinience_fee 100 and total_amount 8416 on
    an 8400 plan. The user pays 8400; delivered follows transactions.amount,
    so apply_provider_result must not refund anything."""
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    body = json.loads((CAPTURES / "showmax_pay.json").read_text())
    assert body["content"]["transactions"]["convinience_fee"] == 100
    real = translate_response(
        body,
        request_id="TMP-REAL",
        requested=Decimal("8400.00"),
    )
    assert real.status is BillDeliveryStatus.delivered
    assert real.delivered_amount_ngn == Decimal("8400.00")

    # Run the real capture through the shared result path.
    user2 = _user(db_session)
    wallet = WalletService(db=db_session)
    wallet.debit(user_id=user2.id, amount=Decimal("8400.00"))
    tx2 = TransactionService(db=db_session).create(
        user_id=user2.id,
        type=TransactionType.cable,
        amount=Decimal("8400.00"),
        meta={
            "service_id": "showmax",
            "provider": "Showmax",
            "quantity": 1,
            "phone": "08011111111",
            "plan_code": "full_3",
            "plan_name": "Full 3 Months",
        },
    )
    TransactionService(db=db_session).transition(
        tx2,
        to_status=TransactionStatus.processing,
        reason="wallet_debit",
    )
    svc.apply_provider_result(tx=tx2, amount=tx2.amount, result=real)
    assert tx2.status is TransactionStatus.success
    assert "partial_delivery" not in tx2.meta
    assert tx2.meta["delivered_items"] == [
        {"kind": "voucher", "value": "PLACEHOLDER-VOUCHER", "serial": None}
    ]
    # Debited 8400 once, nothing credited back.
    assert _balance(db_session, user2.id) == Decimal("11600.00")


class _EmptyProvider:
    def __init__(self) -> None:
        self.calls = 0

    async def list_service_plans(self, *, service_id: str) -> CablePlanList:
        self.calls += 1
        return CablePlanList(service_id=service_id, variations=[])


@pytest.mark.asyncio
async def test_empty_catalogue_is_a_provider_failure_and_never_cached(db_session):
    redis = FakeRedis(decode_responses=True)
    svc = _svc(db_session, _EmptyProvider(), redis)
    with pytest.raises(ProviderTemporaryFailure):
        await svc.list_service_plans("showmax")
    assert await redis.get("vtpass:plans:showmax") is None


@pytest.mark.asyncio
async def test_purchase_with_empty_catalogue_fails_before_any_tx(db_session):
    user = _user(db_session)
    redis = FakeRedis(decode_responses=True)
    svc = _svc(db_session, _EmptyProvider(), redis)
    with pytest.raises(ProviderTemporaryFailure):
        await svc.purchase_showmax(
            user_id=user.id,
            phone="08011111111",
            variation_code="full_3",
            expected_amount=Decimal("8500.00"),
        )
    assert await redis.get("vtpass:plans:showmax") is None
    assert db_session.query(Transaction).filter_by(user_id=user.id).count() == 0
    assert _balance(db_session, user.id) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_raising_dispatch_does_not_fail_a_delivered_purchase(
    db_session,
    monkeypatch,
):
    def _boom(**kw):
        raise RuntimeError("broker down")

    monkeypatch.setattr(
        "app.workers.tasks.notification_tasks.dispatch_delay",
        _boom,
    )
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    result = await svc.purchase_showmax(
        user_id=user.id,
        phone="08011111111",
        variation_code="full_3",
        expected_amount=Decimal("8500.00"),
    )
    assert result.tx.status is TransactionStatus.success
    assert result.tx.meta["delivered_items"]


@pytest.mark.asyncio
async def test_failed_result_with_raising_notification_still_refunds(
    db_session,
    monkeypatch,
):
    """Provider-failed result via apply_provider_result (webhook/reconcile
    path): a raising notification must not escape after the refund."""
    from app.integrations.vtpass.schemas import BillPurchaseResponse

    def _boom(**kw):
        raise RuntimeError("template fault")

    monkeypatch.setattr("app.services.bill_service._notify_bill_failure_refund", _boom)
    user = _user(db_session)
    tsvc = TransactionService(db=db_session)
    WalletService(db=db_session).debit(user_id=user.id, amount=Decimal("8400.00"))
    tx = tsvc.create(
        user_id=user.id,
        type=TransactionType.cable,
        amount=Decimal("8400.00"),
        meta={"service_id": "showmax", "quantity": 1},
    )
    tsvc.transition(tx, to_status=TransactionStatus.processing, reason="wallet_debit")
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    failed = BillPurchaseResponse(
        request_id=tx.reference,
        transaction_id="",
        status=BillDeliveryStatus.failed,
        code="016",
        requested_amount_ngn=tx.amount,
        delivered_amount_ngn=Decimal("0.00"),
        description="FAILED",
        raw={},
    )
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=failed)
    assert tx.status is TransactionStatus.failed
    assert _balance(db_session, user.id) == Decimal("20000.00")


@pytest.mark.asyncio
async def test_purchase_showmax_seals_voucher_in_meta_and_still_emails_it(
    db_session, monkeypatch
):
    import base64
    import os

    from app.services.delivered_items import reveal_meta

    monkeypatch.setattr(
        settings, "ITEM_ENCRYPTION_KEYS", "k1:" + base64.b64encode(os.urandom(32)).decode()
    )
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")
    sent: list[dict] = []
    monkeypatch.setattr(
        "app.workers.tasks.notification_tasks.dispatch_delay", lambda **kw: sent.append(kw)
    )
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    result = await svc.purchase_showmax(
        user_id=user.id, phone="08011111111", variation_code="full_3",
        expected_amount=Decimal("8500.00"),
    )
    stored = result.tx.meta["delivered_items"][0]
    assert "enc" in stored and "value" not in stored
    voucher = reveal_meta(result.tx.meta)["delivered_items"][0]["value"]
    assert voucher and voucher not in repr(result.tx.meta)
    # the user is still emailed the real voucher (decrypted for the email only)
    assert voucher in repr(sent), "voucher email context lost the code"
