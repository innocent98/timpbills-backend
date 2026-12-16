"""Card payments, the payments list and the reconcile (virtual cards plan
Task C5, paths 4 and 6)."""

from decimal import Decimal

import pytest

from app.db.models.card import Card, CardPayment
from app.db.models.transaction import Transaction
from app.services import card_payment_service as cps
from app.services.anchor_inbound_service import InboundNotReady
from app.services.card_events import CARD_EVENT_HANDLERS, handle_card_payment
from app.services.card_payment_service import (
    BadCursor,
    CardPaymentService,
    list_payments,
    payment_view,
)
from app.services.card_service import card_view, spent_this_month
from app.services.card_settings import load as load_card_settings
from tests.services.test_card_funding import _env_with_card
from tests.services.test_card_service import _env, _wallet  # noqa: F401


@pytest.fixture
def pushes(monkeypatch):
    from app.services import card_funding_service as cfs
    from app.services import card_service as cs

    sent = []
    monkeypatch.setattr(cfs, "_notify", lambda db, uid, ev, ctx: sent.append((ev, ctx)))
    monkeypatch.setattr(cs, "_notify", lambda db, uid, ev, ctx: None)
    return sent


@pytest.fixture
def alerts(monkeypatch):
    seen = []
    monkeypatch.setattr(
        cps, "card_alert", lambda kind, detail, *a, **kw: seen.append((kind, detail))
    )
    return seen


async def _setup(db, *, fund="5000"):
    e = await _env_with_card(db)
    if fund:
        row = await e.funding.fund(e.user, e.card_id, fund)
        assert row.status == "completed"
    e.payments = CardPaymentService(db, card_client=e.fake)
    return e


def _rows(db, e):
    db.expire_all()
    return db.query(CardPayment).filter_by(card_id=e.card_id).all()


# ── path 4: events ──────────────────────────────────────────────────────────


async def test_payment_event_confirmed_by_get(db_session, pushes, alerts):
    e = await _setup(db_session)
    p = e.fake.add_card_payment(e.anchor_card_id, 250_000, status="AUTHORIZED")
    # The event claims settled; the GET says authorised. The GET wins.
    out = await e.payments.on_payment_event(p.id, "cardPayment.settled")
    assert out == "created"
    (row,) = _rows(db_session, e)
    assert row.status == "AUTHORIZED" and row.last_event == "cardPayment.settled"
    # A payment Anchor does not show yet is not stored; the webhook retries.
    assert await e.payments.on_payment_event("missing", "cardPayment.authorized") == "not_found"
    assert len(_rows(db_session, e)) == 1


async def test_payment_upsert_by_anchor_id(db_session, pushes, alerts):
    e = await _setup(db_session)
    p = e.fake.add_card_payment(e.anchor_card_id, 100_000, status="AUTHORIZED")
    assert await e.payments.on_payment_event(p.id, "cardPayment.authorized") == "created"
    assert await e.payments.on_payment_event(p.id, "cardPayment.authorized") == "unchanged"
    e.fake.update_card_payment(p.id, "SETTLED", settled_kobo=100_000)
    assert await e.payments.on_payment_event(p.id, "cardPayment.settled") == "updated"
    (row,) = _rows(db_session, e)
    assert row.status == "SETTLED" and row.amount_settled == Decimal("1000.00")
    assert row.anchor_payment_id == p.id and row.user_id == e.user.id


async def test_minor_units_converted_once(db_session, pushes, alerts):
    e = await _setup(db_session)
    p = e.fake.add_card_payment(e.anchor_card_id, 123_456, status="SETTLED")
    await e.payments.on_payment_event(p.id, "cardPayment.settled")
    await e.payments.on_payment_event(p.id, "cardPayment.settled")
    (row,) = _rows(db_session, e)
    assert row.amount_authorized == Decimal("1234.56")
    assert row.amount_settled == Decimal("1234.56")
    assert payment_view(row)["amount"] == "1234.56"


async def test_spent_this_month_counts_refunds_and_reversals(db_session, pushes, alerts):
    e = await _setup(db_session, fund="20000")
    held = e.fake.add_card_payment(e.anchor_card_id, 500_000, status="AUTHORIZED")
    refunded = e.fake.add_card_payment(e.anchor_card_id, 300_000, status="SETTLED")
    e.fake.update_card_payment(refunded.id, "REFUNDED", refunded_kobo=100_000)
    reversed_ = e.fake.add_card_payment(e.anchor_card_id, 200_000, status="SETTLED")
    e.fake.update_card_payment(reversed_.id, "REVERSED", reversed_kobo=200_000)
    declined = e.fake.add_card_payment(
        e.anchor_card_id, 900_000, status="DECLINED", decline_reason="insufficient funds"
    )
    for p in (held, refunded, reversed_, declined):
        await e.payments.on_payment_event(p.id)
    # 5,000 held + (3,000 settled less 1,000 refunded) + 0 reversed + 0 declined.
    assert spent_this_month(db_session, e.card_id) == Decimal("7000.00")
    card = db_session.get(Card, e.card_id)
    view = card_view(db_session, card, load_card_settings(db_session))
    assert view["spent_this_month"] == "7000.00"
    # The card balance is refreshed from Anchor after each event.
    assert view["balance"] == "13000.00"


async def test_payment_events_never_touch_wallet(db_session, pushes, alerts):
    e = await _setup(db_session)
    before = _wallet(db_session, e.user)
    tx_count = db_session.query(Transaction).filter_by(user_id=e.user.id).count()
    p = e.fake.add_card_payment(e.anchor_card_id, 200_000, status="AUTHORIZED")
    await e.payments.on_payment_event(p.id, "cardPayment.authorized")
    e.fake.update_card_payment(p.id, "SETTLED", settled_kobo=200_000)
    await e.payments.on_payment_event(p.id, "cardPayment.settled")
    e.fake.update_card_payment(p.id, "REFUNDED", refunded_kobo=200_000)
    await e.payments.on_payment_event(p.id, "cardPayment.refunded")
    assert _wallet(db_session, e.user) == before
    assert db_session.query(Transaction).filter_by(user_id=e.user.id).count() == tx_count


async def test_payment_on_a_card_we_do_not_hold_alerts(db_session, pushes, alerts):
    e = await _setup(db_session, fund=None)
    p = e.fake.add_card_payment("someone-elses-card", 10_000, status="AUTHORIZED")
    assert await e.payments.on_payment_event(p.id) == "unmatched"
    assert _rows(db_session, e) == []
    assert alerts == [("card_payment_unmatched", f"anchor_payment={p.id}")]


async def test_webhook_routes_every_payment_event(db_session, pushes, alerts, monkeypatch):
    e = await _setup(db_session)
    p = e.fake.add_card_payment(e.anchor_card_id, 10_000, status="AUTHORIZED")
    monkeypatch.setattr(cps, "card_payment_service_for", lambda db: e.payments)
    for kind in ("authorized", "declined", "canceled", "settled", "refunded", "adjusted"):
        assert CARD_EVENT_HANDLERS[f"cardPayment.{kind}"] is handle_card_payment
    payload = {
        "data": {
            "id": "evt-1",
            "type": "cardPayment.authorized",
            "relationships": {"cardPayment": {"data": {"id": p.id, "type": "CardPayment"}}},
        }
    }
    await handle_card_payment(db_session, payload)
    assert len(_rows(db_session, e)) == 1
    payload["data"]["relationships"]["cardPayment"]["data"]["id"] = "not-yet"
    with pytest.raises(InboundNotReady):
        await handle_card_payment(db_session, payload)


# ── the list ────────────────────────────────────────────────────────────────


async def test_list_is_newest_first_with_a_cursor(db_session, pushes, alerts):
    e = await _setup(db_session, fund="20000")
    ids = []
    for n in range(5):
        p = e.fake.add_card_payment(e.anchor_card_id, 10_000 * (n + 1), status="SETTLED")
        await e.payments.on_payment_event(p.id)
        ids.append(p.id)
    page1, cur = list_payments(db_session, e.card_id, limit=2)
    page2, cur2 = list_payments(db_session, e.card_id, cursor=cur, limit=2)
    page3, cur3 = list_payments(db_session, e.card_id, cursor=cur2, limit=2)
    seen = [r.anchor_payment_id for r in page1 + page2 + page3]
    assert sorted(seen) == sorted(ids) and len(set(seen)) == 5
    dates = [r.transaction_date for r in page1 + page2 + page3]
    assert dates == sorted(dates, reverse=True)
    assert cur and cur2 and cur3 is None
    with pytest.raises(BadCursor):
        list_payments(db_session, e.card_id, cursor="not a cursor")


# ── path 6: the reconcile ───────────────────────────────────────────────────


async def test_reconcile_alerts_on_drift_with_ids_only(db_session, pushes, alerts):
    e = await _setup(db_session, fund="5000")
    p = e.fake.add_card_payment(e.anchor_card_id, 100_000, status="SETTLED", merchant_name="SHOP")
    await e.payments.on_payment_event(p.id)
    assert await e.payments.reconcile() == {"ok": 1}
    assert alerts == []
    # Anchor shows ₦500 less than our rows explain.
    e.fake.set_card_balance(e.anchor_card_id, e.fake.card_balance(e.anchor_card_id) - 50_000)
    assert await e.payments.reconcile() == {"drift": 1}
    ((kind, detail),) = alerts
    assert kind == "card_reconcile_drift"
    assert detail == (
        f"card={e.card_id} anchor_card={e.anchor_card_id} "
        "expected_kobo=400000 anchor_kobo=350000"
    )
    # The stored balance follows Anchor.
    db_session.expire_all()
    assert db_session.get(Card, e.card_id).balance_cached == Decimal("3500.00")


async def test_reconcile_tolerates_a_naira_and_skips_open_moves(db_session, pushes, alerts):
    e = await _setup(db_session, fund="5000")
    e.fake.set_card_balance(e.anchor_card_id, 500_000 - 100)  # ₦1 off: rounding
    assert await e.payments.reconcile() == {"ok": 1}
    e.fake.card_transfer_outcome("PENDING")
    row = await e.funding.fund(e.user, e.card_id, "1000")
    assert row.status == "submitted"
    assert await e.payments.reconcile() == {"skipped": 1}
    assert alerts == []


async def test_reconcile_heals_a_lost_payment_webhook(db_session, pushes, alerts):
    e = await _setup(db_session, fund="5000")
    # Anchor recorded a payment; its webhook never reached us.
    p = e.fake.add_card_payment(e.anchor_card_id, 120_000, status="SETTLED")
    assert _rows(db_session, e) == []
    assert await e.payments.reconcile() == {"ok": 1}
    (row,) = _rows(db_session, e)
    assert row.anchor_payment_id == p.id and row.amount_settled == Decimal("1200.00")
    assert row.last_event is None
    assert alerts == []


async def test_reconcile_unreadable_list_is_not_drift(db_session, pushes, alerts):
    e = await _setup(db_session, fund="5000")
    e.fake.card_fail_next(503)
    assert await e.payments.reconcile() == {"unreadable": 1}
    assert alerts == []
