"""Backfill for old electricity rows: what the receipt page reads is ``meta.token``
(clean digits) and ``meta.units``. Old rows can hold ``"Token : <digits>"``
verbatim (stored before the prefix was stripped), or no token / units at all
(finalised by requery / reconcile before those paths wrote them).

Placeholder values only."""
import uuid
from decimal import Decimal

import pytest

from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.integrations.vtpass.base import ProviderPermanentFailure, ProviderTemporaryFailure
from app.integrations.vtpass.schemas import BillDeliveryStatus
from app.services.electricity_backfill import backfill, plan_patch

DIGITS = "26362054405982757802"


# ── plan_patch: pure ────────────────────────────────────────────────────

def test_prefixed_token_is_normalised():
    assert plan_patch({"token": f"Token : {DIGITS}", "units": "5"}) == {"token": DIGITS}


def test_clean_row_needs_nothing():
    assert plan_patch({"token": DIGITS, "units": "79.9"}) == {}


def test_prefix_only_token_is_left_alone_not_blanked():
    assert plan_patch({"token": "Token :", "units": "1"}) == {}


def test_missing_values_are_filled_from_provider_raw():
    raw = {"content": {"transactions": {"token": f"Token : {DIGITS}", "units": "79.9"}}}
    assert plan_patch({}, raw) == {"token": DIGITS, "units": "79.9"}


def test_existing_values_are_never_replaced_by_provider_raw():
    raw = {"content": {"transactions": {"token": "Token : 999", "units": "1"}}}
    assert plan_patch({"token": DIGITS, "units": "79.9"}, raw) == {}


def test_prefixed_existing_token_wins_over_raw_but_is_cleaned():
    raw = {"content": {"transactions": {"token": "Token : 999"}}}
    assert plan_patch({"token": f"Token : {DIGITS}", "units": "2"}, raw) == {"token": DIGITS}


def test_non_string_token_is_ignored_safely():
    assert plan_patch({"token": 12345, "units": None}) == {}


# ── DB-backed ───────────────────────────────────────────────────────────

@pytest.fixture
def user(db_session):
    u = User(id=uuid.uuid4(), email=f"el-{uuid.uuid4().hex[:6]}@t.co",
             phone=f"+234{uuid.uuid4().int % 10**10:010d}", full_name="E",
             password_hash="x", is_active=True)
    db_session.add(u)
    db_session.flush()
    return u


def _tx(db, user, meta, *, type_=TransactionType.electricity, status=TransactionStatus.success):
    tx = Transaction(user_id=user.id, reference=f"EL-{uuid.uuid4().hex[:10]}", type=type_,
                     status=status, amount=Decimal("5000.00"), fee=Decimal("0.00"), meta=meta)
    db_session = db
    db_session.add(tx)
    db_session.flush()
    return tx


def _meta(db, tx):
    db.expire_all()
    return db.get(Transaction, tx.id).meta


class _Resp:
    def __init__(self, raw, status=BillDeliveryStatus.delivered):
        self.raw, self.status = raw, status


class _Provider:
    def __init__(self, answers=None, exc=None):
        self.answers, self.exc, self.calls = answers or {}, exc, []

    async def requery(self, *, request_id):
        self.calls.append(request_id)
        if self.exc:
            raise self.exc
        return self.answers[request_id]


@pytest.mark.asyncio
async def test_dry_run_changes_nothing_but_reports(db_session, user):
    tx = _tx(db_session, user, {"token": f"Token : {DIGITS}"})
    db_session.commit()
    counts = await backfill(db_session, apply=False)
    assert counts["changed"] == 1
    assert _meta(db_session, tx)["token"] == f"Token : {DIGITS}"


@pytest.mark.asyncio
async def test_apply_normalises_and_second_run_is_a_noop(db_session, user):
    tx = _tx(db_session, user, {"token": f"Token : {DIGITS}", "units": "5", "service_id": "ikeja-electric"})
    db_session.commit()
    assert (await backfill(db_session, apply=True))["changed"] == 1
    assert _meta(db_session, tx) == {"token": DIGITS, "units": "5", "service_id": "ikeja-electric"}
    assert (await backfill(db_session, apply=True))["changed"] == 0


@pytest.mark.asyncio
async def test_only_successful_electricity_rows_are_touched(db_session, user):
    other_type = _tx(db_session, user, {"token": "Token : 1"}, type_=TransactionType.airtime)
    failed = _tx(db_session, user, {"token": "Token : 2"}, status=TransactionStatus.failed)
    pending = _tx(db_session, user, {"token": "Token : 3"}, status=TransactionStatus.processing)
    db_session.commit()
    counts = await backfill(db_session, apply=True)
    assert counts["changed"] == 0
    for tx, tok in ((other_type, "Token : 1"), (failed, "Token : 2"), (pending, "Token : 3")):
        assert _meta(db_session, tx)["token"] == tok


@pytest.mark.asyncio
async def test_no_requery_without_a_provider_even_if_token_missing(db_session, user):
    tx = _tx(db_session, user, {"service_id": "ikeja-electric"})
    db_session.commit()
    counts = await backfill(db_session, apply=True)
    assert counts["changed"] == 0 and counts["still_missing"] == 1
    assert "token" not in _meta(db_session, tx)


@pytest.mark.asyncio
async def test_requery_fills_missing_token_and_units(db_session, user):
    tx = _tx(db_session, user, {"service_id": "ikeja-electric"})
    db_session.commit()
    prov = _Provider({tx.reference: _Resp(
        {"content": {"transactions": {"token": f"Token : {DIGITS}", "units": "79.9"}}})})
    counts = await backfill(db_session, apply=True, provider=prov)
    assert prov.calls == [tx.reference]
    assert counts["requeried"] == 1 and counts["changed"] == 1
    assert _meta(db_session, tx) == {"service_id": "ikeja-electric", "token": DIGITS, "units": "79.9"}
    # second run: nothing missing, so no provider call at all
    await backfill(db_session, apply=True, provider=prov)
    assert prov.calls == [tx.reference]


@pytest.mark.asyncio
async def test_requery_not_called_on_dry_run(db_session, user):
    tx = _tx(db_session, user, {})
    db_session.commit()
    prov = _Provider({tx.reference: _Resp({"content": {"transactions": {"token": DIGITS}}})})
    counts = await backfill(db_session, apply=False, provider=prov)
    assert prov.calls == [] and counts["would_requery"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [ProviderTemporaryFailure("x"), ProviderPermanentFailure("x")])
async def test_provider_errors_skip_the_row_and_continue(db_session, user, exc):
    a = _tx(db_session, user, {})
    db_session.commit()
    counts = await backfill(db_session, apply=True, provider=_Provider(exc=exc))
    assert counts["requery_failed"] == 1 and counts["changed"] == 0
    assert "token" not in _meta(db_session, a)


@pytest.mark.asyncio
async def test_requery_answer_that_is_not_delivered_is_ignored(db_session, user):
    tx = _tx(db_session, user, {})
    db_session.commit()
    prov = _Provider({tx.reference: _Resp({"content": {"transactions": {"token": DIGITS}}},
                                          status=BillDeliveryStatus.pending)})
    counts = await backfill(db_session, apply=True, provider=prov)
    assert counts["changed"] == 0 and counts["requery_skipped"] == 1


@pytest.mark.asyncio
async def test_requery_delivered_without_token_leaves_row_untouched(db_session, user):
    tx = _tx(db_session, user, {})
    db_session.commit()
    prov = _Provider({tx.reference: _Resp({"content": {"transactions": {"status": "delivered"}}})})
    counts = await backfill(db_session, apply=True, provider=prov)
    assert counts["changed"] == 0 and counts["still_missing"] == 1


@pytest.mark.asyncio
async def test_units_only_missing_is_requeried_too(db_session, user):
    tx = _tx(db_session, user, {"token": DIGITS})
    db_session.commit()
    prov = _Provider({tx.reference: _Resp({"content": {"transactions": {"token": "Token : 111", "units": "3.1"}}})})
    await backfill(db_session, apply=True, provider=prov)
    assert _meta(db_session, tx) == {"token": DIGITS, "units": "3.1"}  # token untouched


@pytest.mark.asyncio
async def test_limit_caps_requeries(db_session, user):
    rows = [_tx(db_session, user, {}) for _ in range(3)]
    db_session.commit()
    prov = _Provider({r.reference: _Resp({"content": {"transactions": {"token": DIGITS}}}) for r in rows})
    counts = await backfill(db_session, apply=True, provider=prov, limit=2)
    assert len(prov.calls) == 2 and counts["requeried"] == 2
