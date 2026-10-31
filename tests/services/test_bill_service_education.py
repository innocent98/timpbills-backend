"""BillService WAEC / JAMB: product listing, JAMB profile validation and
purchase. Money path."""

import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fakeredis.aioredis import FakeRedis

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.vtpass.base import (
    ProviderPermanentFailure,
    ProviderTemporaryFailure,
)
from app.integrations.vtpass.client import translate_response
from app.integrations.vtpass.fake import FakeVTPassClient
from app.integrations.vtpass.schemas import (
    BillDeliveryStatus,
    BillPurchaseResponse,
    CablePlanList,
    CablePlanVariation,
    JambValidation,
)
from app.services.bill_service import (
    MAX_QUANTITY_WAEC,
    BillService,
    EducationProductNotFound,
    InvalidEducationRequest,
    JambValidationRequired,
    PriceChanged,
)
from app.services.transaction_service import TransactionService
from app.services.wallet_service import InsufficientBalance, WalletService

CAPTURES = Path(__file__).parents[2] / "docs" / "captures" / "vtpass-education"
PHONE = "08011111111"
PROFILE = "0123456789"


def _svc(db, provider, redis) -> BillService:
    return BillService(
        db=db,
        tx_svc=TransactionService(db=db),
        wallet_svc=WalletService(db=db),
        provider=provider,
        redis=redis,
    )


def _user(db, balance=Decimal("50000.00")) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"edu-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Education Test",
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
            balance_cap=Decimal("200000.00"),
        )
    )
    db.commit()
    return user


def _balance(db, user_id) -> Decimal:
    db.expire_all()
    return db.query(Wallet).filter(Wallet.user_id == user_id).one().balance


def _tx_count(db, user_id) -> int:
    return db.query(Transaction).filter_by(user_id=user_id).count()


async def _buy(svc, user, **over):
    args = {
        "user_id": user.id,
        "service_id": "waec",
        "variation_code": "waecdirect",
        "quantity": 1,
        "expected_amount": Decimal("900.00"),
        "phone": PHONE,
        **over,
    }
    return await svc.purchase_education(**args)


async def _validate(svc, user, profile=PROFILE, code="utme-mock"):
    return await svc.validate_jamb_profile(user_id=user.id, profile_id=profile, variation_code=code)


# ── WAEC ────────────────────────────────────────────────────────────────


def test_max_quantity_waec_is_five():
    assert MAX_QUANTITY_WAEC == 5


@pytest.mark.asyncio
async def test_quantity_two_debits_unit_times_two(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    result = await _buy(svc, user, quantity=2, expected_amount=Decimal("1800.00"))
    tx = result.tx
    assert tx.type is TransactionType.education
    assert tx.status is TransactionStatus.success
    assert tx.amount == Decimal("1800.00")
    assert _balance(db_session, user.id) == Decimal("48200.00")
    assert tx.meta["service_id"] == "waec"
    assert tx.meta["exam"] == "waec"
    assert tx.meta["quantity"] == 2
    assert tx.meta["plan_name"]
    assert "profile_id" not in tx.meta
    items = tx.meta["delivered_items"]
    assert len(items) == 2
    assert {i["kind"] for i in items} == {"pin"}
    assert all(i["value"] and i["serial"] for i in items)
    assert "delivery_issue" not in tx.meta


@pytest.mark.asyncio
async def test_waec_registration_buys_one_under_the_waec_exam(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    plans = await svc.list_service_plans("waec-registration")
    plan = plans.variations[0]
    result = await _buy(
        svc,
        user,
        service_id="waec-registration",
        variation_code=plan.variation_code,
        quantity=1,
        expected_amount=plan.price_ngn,
    )
    assert result.tx.meta["service_id"] == "waec-registration"
    assert result.tx.meta["exam"] == "waec"
    assert [i["kind"] for i in result.tx.meta["delivered_items"]] == ["token"]


@pytest.mark.asyncio
async def test_waec_registration_quantity_two_rejected_before_any_tx(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    plan = (await svc.list_service_plans("waec-registration")).variations[0]
    with pytest.raises(InvalidEducationRequest):
        await _buy(
            svc,
            user,
            service_id="waec-registration",
            variation_code=plan.variation_code,
            quantity=2,
            expected_amount=plan.price_ngn * 2,
        )
    assert _tx_count(db_session, user.id) == 0
    assert _balance(db_session, user.id) == Decimal("50000.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("quantity", [0, 6, -1])
async def test_waec_quantity_outside_one_to_five_rejected_before_any_tx(db_session, quantity):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    with pytest.raises(InvalidEducationRequest):
        await _buy(svc, user, quantity=quantity)
    assert _tx_count(db_session, user.id) == 0
    assert _balance(db_session, user.id) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_unknown_service_id_rejected(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    with pytest.raises(InvalidEducationRequest):
        await _buy(svc, user, service_id="neco")
    assert _tx_count(db_session, user.id) == 0


@pytest.mark.asyncio
async def test_price_changed_raises_with_total_and_no_tx_or_debit(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    # The user saw the unit price, but bought 2: the comparison is on the total.
    with pytest.raises(PriceChanged) as exc:
        await _buy(svc, user, quantity=2, expected_amount=Decimal("900.00"))
    assert exc.value.current_amount == Decimal("1800.00")
    assert _tx_count(db_session, user.id) == 0
    assert _balance(db_session, user.id) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_purchase_ignores_stale_browse_cache(db_session):
    user = _user(db_session)
    redis = FakeRedis(decode_responses=True)
    stale = CablePlanList(
        service_id="waec",
        variations=[
            CablePlanVariation(
                variation_code="waecdirect",
                name="WAEC Result Checker PIN",
                price_ngn=Decimal("500.00"),
            )
        ],
    )
    await redis.set("vtpass:plans:waec", stale.model_dump_json(), ex=1800)
    svc = _svc(db_session, FakeVTPassClient(), redis)
    with pytest.raises(PriceChanged) as exc:
        await _buy(svc, user, expected_amount=Decimal("500.00"))
    assert exc.value.current_amount == Decimal("900.00")
    assert _balance(db_session, user.id) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_unknown_variation_raises_before_any_tx(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    with pytest.raises(EducationProductNotFound):
        await _buy(svc, user, variation_code="nope")
    assert _tx_count(db_session, user.id) == 0


@pytest.mark.asyncio
async def test_empty_catalogue_is_temporary_failure_with_no_tx(db_session):
    user = _user(db_session)
    fake = FakeVTPassClient()

    async def _empty(*, service_id):
        return CablePlanList(service_id=service_id, variations=[])

    fake.list_service_plans = _empty
    redis = FakeRedis(decode_responses=True)
    svc = _svc(db_session, fake, redis)
    with pytest.raises(ProviderTemporaryFailure):
        await _buy(svc, user)
    assert _tx_count(db_session, user.id) == 0
    assert await redis.get("vtpass:plans:waec") is None


@pytest.mark.asyncio
async def test_failed_provider_refunds_full_total(db_session):
    user = _user(db_session)
    fake = FakeVTPassClient()

    async def _fail(**kw):
        return BillPurchaseResponse(
            request_id=kw["request_id"],
            transaction_id="",
            status=BillDeliveryStatus.failed,
            code="016",
            requested_amount_ngn=kw["amount_ngn"],
            delivered_amount_ngn=Decimal("0.00"),
            description="TRANSACTION FAILED",
            raw={"code": "016"},
        )

    fake.purchase_education = _fail
    svc = _svc(db_session, fake, FakeRedis(decode_responses=True))
    result = await _buy(svc, user, quantity=2, expected_amount=Decimal("1800.00"))
    assert result.tx.status is TransactionStatus.failed
    assert _balance(db_session, user.id) == Decimal("50000.00")
    refunds = (
        db_session.query(Transaction).filter_by(user_id=user.id, type=TransactionType.refund).all()
    )
    assert [r.amount for r in refunds] == [Decimal("1800.00")]


@pytest.mark.asyncio
async def test_insufficient_balance_does_not_call_provider(db_session):
    user = _user(db_session, balance=Decimal("100.00"))
    fake = FakeVTPassClient()
    calls = []

    async def _spy(**kw):
        calls.append(kw)

    fake.purchase_education = _spy
    svc = _svc(db_session, fake, FakeRedis(decode_responses=True))
    with pytest.raises(InsufficientBalance):
        await _buy(svc, user)
    assert calls == []
    assert _balance(db_session, user.id) == Decimal("100.00")


@pytest.mark.asyncio
async def test_provider_receives_total_quantity_and_phone(db_session):
    user = _user(db_session)
    fake = FakeVTPassClient()
    real = fake.purchase_education
    seen = {}

    async def _spy(**kw):
        seen.update(kw)
        return await real(**kw)

    fake.purchase_education = _spy
    svc = _svc(db_session, fake, FakeRedis(decode_responses=True))
    await _buy(svc, user, quantity=3, expected_amount=Decimal("2700.00"))
    assert seen["amount_ngn"] == Decimal("2700.00")
    assert seen["quantity"] == 3
    assert seen["phone"] == PHONE
    assert seen["service_id"] == "waec"
    assert seen["profile_id"] is None


@pytest.mark.asyncio
async def test_real_capture_quantity_two_keeps_every_card_and_no_partial_refund(
    db_session,
):
    """The sandbox capture (qty 2, 1800, 3 cards) through the shared result
    path: delivered equals the debit, so no refund, and all 3 items stay."""
    user = _user(db_session)
    wallet = WalletService(db=db_session)
    wallet.debit(user_id=user.id, amount=Decimal("1800.00"))
    tx = TransactionService(db=db_session).create(
        user_id=user.id,
        type=TransactionType.education,
        amount=Decimal("1800.00"),
        meta={
            "service_id": "waec",
            "exam": "waec",
            "quantity": 2,
            "phone": PHONE,
            "plan_code": "waecdirect",
            "plan_name": "WAEC Result Checker PIN",
        },
    )
    TransactionService(db=db_session).transition(
        tx, to_status=TransactionStatus.processing, reason="wallet_debit"
    )
    body = json.loads((CAPTURES / "waec_quantity_2_pay.json").read_text())
    result = translate_response(body, request_id=tx.reference, requested=tx.amount)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    out = svc.apply_provider_result(tx=tx, amount=tx.amount, result=result)
    assert out.tx.status is TransactionStatus.success
    assert len(out.tx.meta["delivered_items"]) == 3
    assert "delivery_issue" not in out.tx.meta
    assert "partial_delivery" not in out.tx.meta
    assert _balance(db_session, user.id) == Decimal("48200.00")


# ── Product listing ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_education_products_waec_covers_both_services(db_session):
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    products, unavailable = await svc.list_education_products("waec")
    assert {sid for sid, _ in products} == {"waec", "waec-registration"}
    assert unavailable == []
    assert ("waec", "waecdirect") in [(s, v.variation_code) for s, v in products]


@pytest.mark.asyncio
async def test_list_education_products_jamb(db_session):
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    products, unavailable = await svc.list_education_products("jamb")
    assert {sid for sid, _ in products} == {"jamb"}
    codes = [v.variation_code for _, v in products]
    assert "utme-mock" in codes and "utme-no-mock" in codes


@pytest.mark.asyncio
async def test_list_education_products_survives_one_service_failing(db_session):
    fake = FakeVTPassClient()
    real = fake.list_service_plans

    async def _flaky(*, service_id):
        if service_id == "waec-registration":
            raise ProviderTemporaryFailure("vtpass 503")
        return await real(service_id=service_id)

    fake.list_service_plans = _flaky
    svc = _svc(db_session, fake, FakeRedis(decode_responses=True))
    products, unavailable = await svc.list_education_products("waec")
    assert {sid for sid, _ in products} == {"waec"}
    assert unavailable == ["waec-registration"]


@pytest.mark.asyncio
async def test_list_education_products_raises_when_every_service_fails(db_session):
    fake = FakeVTPassClient()

    async def _down(*, service_id):
        raise ProviderTemporaryFailure("vtpass 503")

    fake.list_service_plans = _down
    svc = _svc(db_session, fake, FakeRedis(decode_responses=True))
    with pytest.raises(ProviderTemporaryFailure):
        await svc.list_education_products("waec")


# ── JAMB ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_validate_jamb_profile_caches_per_user_profile_and_variation(db_session):
    user = _user(db_session)
    redis = FakeRedis(decode_responses=True)
    fake = FakeVTPassClient()
    real = fake.validate_jamb_profile
    calls = []

    async def _spy(**kw):
        calls.append(kw)
        return await real(**kw)

    fake.validate_jamb_profile = _spy
    svc = _svc(db_session, fake, redis)
    first = await _validate(svc, user)
    assert isinstance(first, JambValidation)
    assert first.customer_name
    key = f"bill_validate:jamb:{user.id}:{PROFILE}:utme-mock"
    assert 0 < await redis.ttl(key) <= 300

    again = await _validate(svc, user)
    assert again == first
    assert len(calls) == 1  # served from the cache
    # Request id is the validation-only kind (alphanumeric TMPMV prefix).
    assert "TMPMV" in calls[0]["request_id"]

    await _validate(svc, user, code="utme-no-mock")  # other variation: new lookup
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_validate_jamb_profile_failure_is_not_cached(db_session):
    user = _user(db_session)
    redis = FakeRedis(decode_responses=True)
    fake = FakeVTPassClient()
    fake.will_reject_jamb_profile(PROFILE)
    svc = _svc(db_session, fake, redis)
    with pytest.raises(ProviderPermanentFailure):
        await _validate(svc, user)
    assert await redis.keys("bill_validate:jamb:*") == []


@pytest.mark.asyncio
async def test_jamb_without_validation_is_refused_no_debit(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    with pytest.raises(JambValidationRequired):
        await _buy(
            svc,
            user,
            service_id="jamb",
            variation_code="utme-mock",
            expected_amount=Decimal("7700.00"),
            profile_id=PROFILE,
        )
    assert _tx_count(db_session, user.id) == 0
    assert _balance(db_session, user.id) == Decimal("50000.00")


@pytest.mark.asyncio
async def test_jamb_other_profile_is_refused(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    await _validate(svc, user, profile=PROFILE)
    with pytest.raises(JambValidationRequired):
        await _buy(
            svc,
            user,
            service_id="jamb",
            variation_code="utme-mock",
            expected_amount=Decimal("7700.00"),
            profile_id="9999999999",
        )
    assert _tx_count(db_session, user.id) == 0


@pytest.mark.asyncio
async def test_jamb_validation_from_another_user_does_not_count(db_session):
    owner, other = _user(db_session), _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    await _validate(svc, owner)
    with pytest.raises(JambValidationRequired):
        await _buy(
            svc,
            other,
            service_id="jamb",
            variation_code="utme-mock",
            expected_amount=Decimal("7700.00"),
            profile_id=PROFILE,
        )


@pytest.mark.asyncio
async def test_jamb_profile_id_is_required(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    with pytest.raises(InvalidEducationRequest):
        await _buy(
            svc,
            user,
            service_id="jamb",
            variation_code="utme-mock",
            expected_amount=Decimal("7700.00"),
        )


@pytest.mark.asyncio
async def test_jamb_quantity_two_rejected(db_session):
    user = _user(db_session)
    svc = _svc(db_session, FakeVTPassClient(), FakeRedis(decode_responses=True))
    await _validate(svc, user)
    with pytest.raises(InvalidEducationRequest):
        await _buy(
            svc,
            user,
            service_id="jamb",
            variation_code="utme-mock",
            quantity=2,
            expected_amount=Decimal("15400.00"),
            profile_id=PROFILE,
        )
    assert _tx_count(db_session, user.id) == 0


@pytest.mark.asyncio
async def test_jamb_validated_purchase_records_profile_and_pin(db_session):
    user = _user(db_session)
    fake = FakeVTPassClient()
    real = fake.purchase_education
    seen = {}

    async def _spy(**kw):
        seen.update(kw)
        return await real(**kw)

    fake.purchase_education = _spy
    svc = _svc(db_session, fake, FakeRedis(decode_responses=True))
    validation = await _validate(svc, user)
    result = await _buy(
        svc,
        user,
        service_id="jamb",
        variation_code="utme-mock",
        expected_amount=Decimal("7700.00"),
        profile_id=PROFILE,
    )
    tx = result.tx
    assert tx.type is TransactionType.education
    assert tx.status is TransactionStatus.success
    assert tx.amount == Decimal("7700.00")
    assert tx.meta["service_id"] == "jamb"
    assert tx.meta["exam"] == "jamb"
    assert tx.meta["quantity"] == 1
    assert tx.meta["profile_id"] == PROFILE
    assert tx.meta["customer_name"] == validation.customer_name
    assert [i["kind"] for i in tx.meta["delivered_items"]] == ["pin"]
    assert seen["profile_id"] == PROFILE
    assert _balance(db_session, user.id) == Decimal("42300.00")
