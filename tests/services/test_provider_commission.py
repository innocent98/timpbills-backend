"""VTPass commission is kept per bill (rate, type, our own computed amount) so the
Earn engine can cap cashback at a share of it. Bodies are the real VTPass sandbox
captures in docs/captures (airtime: vtpass-ambiguous-codes, WAEC registration:
vtpass-education). No money moves in this change."""

import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fakeredis.aioredis import FakeRedis

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.vtpass.client import _commission_from, translate_response
from app.integrations.vtpass.fake import FakeVTPassClient
from app.integrations.vtpass.schemas import BillDeliveryStatus
from app.services.bill_service import BillService
from app.services.transaction_service import TransactionService
from app.services.wallet_service import WalletService
from app.utils.masking import without_internal_meta

CAP = Path(__file__).resolve().parents[2] / "docs" / "captures"


def _cap(path: str) -> dict:
    d = json.loads((CAP / path).read_text())
    return d["body"] if "body" in d else d


def _translate(body: dict, requested: str):
    return translate_response(body, request_id="REQ", requested=Decimal(requested))


# ── parsing, from the captures ──────────────────────────────────────────


def test_airtime_percent_rate_from_the_pay_capture():
    r = _translate(_cap("vtpass-ambiguous-codes/pay-first-attempt.json"), "50")
    assert r.status == BillDeliveryStatus.delivered
    assert (r.commission_rate, r.commission_rate_type) == (Decimal("3.50"), "percent")


def test_same_rate_from_the_requery_capture_whose_amount_differs():
    r = _translate(_cap("vtpass-ambiguous-codes/requery-after-repeat.json"), "50")
    assert (r.commission_rate, r.commission_rate_type) == (Decimal("3.50"), "percent")


def test_flat_commission_from_the_waec_registration_capture():
    r = _translate(_cap("vtpass-education/waec_registration_pay.json"), "14450")
    assert (r.commission_rate, r.commission_rate_type) == (Decimal("150.00"), "flat")


@pytest.mark.parametrize(
    "details",
    [
        None,
        "x",
        {},
        {"rate": "3.5"},
        {"rate": "3.5", "rate_type": "weird"},
        {"rate": "abc", "rate_type": "percent"},
        {"rate": "-1", "rate_type": "percent"},
        {"rate": "NaN", "rate_type": "percent"},
        {"rate": None, "rate_type": "flat"},
    ],
)
def test_unreadable_commission_is_none_and_never_raises(details):
    assert _commission_from({"commission_details": details}) == (None, None)
    assert _commission_from({}) == (None, None)


def test_a_body_without_commission_still_delivers():
    body = _cap("vtpass-ambiguous-codes/pay-first-attempt.json")
    del body["content"]["transactions"]["commission_details"]
    r = _translate(body, "50")
    assert r.status == BillDeliveryStatus.delivered and r.commission_rate is None


# ── storing it on the transaction ───────────────────────────────────────


def _user(db) -> User:
    u = User(
        id=uuid.uuid4(),
        email=f"c-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="C",
        password_hash="x",
        is_active=True,
    )
    db.add(u)
    db.flush()
    db.add(
        Wallet(
            id=uuid.uuid4(),
            user_id=u.id,
            balance=Decimal("50000.00"),
            balance_cap=Decimal("500000.00"),
        )
    )
    db.commit()
    return u


def _svc(db) -> BillService:
    return BillService(
        db=db,
        tx_svc=TransactionService(db=db),
        wallet_svc=WalletService(db=db),
        provider=FakeVTPassClient(),
        redis=FakeRedis(decode_responses=True),
    )


def _tx(db, user, tx_type=TransactionType.airtime, amount="50.00"):
    t = TransactionService(db=db).create(
        user_id=user.id,
        type=tx_type,
        amount=Decimal(amount),
        meta={"service_id": "mtn"},
    )
    TransactionService(db=db).transition(t, to_status=TransactionStatus.processing, reason="t")
    return t


def test_percent_commission_is_computed_from_the_delivered_amount(db_session):
    user = _user(db_session)
    tx = _tx(db_session, user)
    r = _translate(_cap("vtpass-ambiguous-codes/pay-first-attempt.json"), "50")
    _svc(db_session).apply_provider_result(tx=tx, amount=tx.amount, result=r)
    db_session.expire_all()
    assert tx.status is TransactionStatus.success
    assert tx.meta["provider_commission"] == {
        "rate": "3.50",
        "rate_type": "percent",
        "computed_amount": "1.75",
    }  # VTPass's own pay figure was 1.7500000000000002, its requery figure 2


def test_flat_commission_is_the_rate_itself(db_session):
    user = _user(db_session)
    tx = _tx(db_session, user, TransactionType.education, "14450.00")
    r = _translate(_cap("vtpass-education/waec_registration_pay.json"), "14450")
    _svc(db_session).apply_provider_result(tx=tx, amount=tx.amount, result=r)
    db_session.expire_all()
    assert tx.meta["provider_commission"] == {
        "rate": "150.00",
        "rate_type": "flat",
        "computed_amount": "150.00",
    }


def test_the_first_rate_wins_over_a_later_requery(db_session):
    user = _user(db_session)
    tx = _tx(db_session, user)
    svc = _svc(db_session)
    first = _translate(_cap("vtpass-ambiguous-codes/pay-first-attempt.json"), "50")
    from app.services.bill_service import _record_provider_commission

    _record_provider_commission(tx, first)
    later = first.model_copy(update={"commission_rate": Decimal("9.00")})
    _record_provider_commission(tx, later)
    assert tx.meta["provider_commission"]["rate"] == "3.50"


def test_no_commission_in_the_answer_stores_nothing_and_still_succeeds(db_session):
    user = _user(db_session)
    tx = _tx(db_session, user)
    body = _cap("vtpass-ambiguous-codes/pay-first-attempt.json")
    del body["content"]["transactions"]["commission_details"]
    _svc(db_session).apply_provider_result(tx=tx, amount=tx.amount, result=_translate(body, "50"))
    db_session.expire_all()
    assert tx.status is TransactionStatus.success and "provider_commission" not in tx.meta


def test_a_failed_bill_records_no_commission(db_session):
    user = _user(db_session)
    tx = _tx(db_session, user)
    body = _cap("vtpass-ambiguous-codes/pay-first-attempt.json")
    body["content"]["transactions"]["status"] = "failed"
    r = _translate(body, "50")
    assert r.status == BillDeliveryStatus.failed
    _svc(db_session).apply_provider_result(tx=tx, amount=tx.amount, result=r)
    db_session.expire_all()
    assert "provider_commission" not in tx.meta


def test_commission_is_hidden_from_the_customer_view():
    meta = {"title": "x", "provider_commission": {"rate": "3.50"}}
    assert without_internal_meta(meta) == {"title": "x"}
