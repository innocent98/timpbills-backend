"""Payment reports, admin holds and the approved admin unfund (virtual cards
plan Task C8)."""

import uuid
from decimal import Decimal

import pytest

from app.core.security import hash_password
from app.db.models._enums import UserAccessState
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.card import Card, CardPayment, CardPaymentReport
from app.services import card_admin_service as cas
from app.services import card_freeze_service as cfz
from app.services import card_funding_service as cfs
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.card_admin_service import (
    CardAdminError,
    CardPaymentNotFound,
    CardReportExists,
    admin_card_view,
    compliance_freeze,
    compliance_unfreeze,
    file_report,
    request_unfund,
    update_report,
)
from app.services.card_errors import CardNotFound, CardUnavailable
from app.services.card_freeze_service import CardFreezeService
from app.services.card_funding_service import sweep_admin_unfunds
from tests.services.test_card_funding import _env_with_card, _rows
from tests.services.test_card_service import _env  # noqa: F401
from tests.services.test_card_service import _user, _wallet


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    from app.services import card_service as cs

    monkeypatch.setattr(cs, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(cfs, "_notify", lambda *a, **k: None)
    queued: list = []
    monkeypatch.setattr(cfz, "enqueue_sync", lambda uid: queued.append(("sync", uid)))
    monkeypatch.setattr(cas, "enqueue_admin_unfund", lambda cid: queued.append(("unfund", cid)))
    return queued


@pytest.fixture
def alerts(monkeypatch):
    seen: list = []
    for mod in (cfz, cas, cfs):
        monkeypatch.setattr(mod, "card_alert", lambda kind, detail, **kw: seen.append(kind))
    return seen


async def _setup(db, **kw):
    e = await _env_with_card(db, **kw)
    e.freezes = CardFreezeService(db, card_client=e.fake, now=e.clock)
    return e


def _admin(db, role=AdminRole.compliance) -> AdminUser:
    a = AdminUser(
        email=f"a-{uuid.uuid4().hex[:6]}@x.co",
        password_hash=hash_password("pw"),
        full_name="Ops",
        role=role,
    )
    db.add(a)
    db.commit()
    return a


def _card(db, e) -> Card:
    db.expire_all()
    return db.get(Card, e.card_id)


def _anchor_status(e) -> str:
    return e.fake._cards[e.anchor_card_id].status


def _payment(db, e, amount="2500.00") -> CardPayment:
    p = CardPayment(
        card_id=e.card_id,
        user_id=e.user.id,
        anchor_payment_id=f"pay-{uuid.uuid4().hex[:8]}",
        status="SETTLED",
        currency="NGN",
        amount_authorized=Decimal(amount),
        amount_settled=Decimal(amount),
        merchant_name="Shop",
    )
    db.add(p)
    db.commit()
    return p


def _other_card(db) -> Card:
    """Another user's card row (one fake card env per test only)."""
    other = _user(db)
    card = Card(
        user_id=other.id,
        status="active",
        anchor_card_id=f"c-{uuid.uuid4().hex[:8]}",
        anchor_customer_id="cust-x",
        deposit_account_id="dep-x",
        product_name="NAIRA",
    )
    db.add(card)
    db.commit()
    return card


def _audit_actions(db) -> list[str]:
    db.expire_all()
    return [r.action for r in db.query(AdminAuditLog).order_by(AdminAuditLog.id).all()]


# ── "Report a problem" ──────────────────────────────────────────────────


async def test_report_not_recognised_freezes_card(db_session):
    db = db_session
    e = await _setup(db)
    p = _payment(db, e)
    report, frozen = await file_report(
        db,
        user=e.user,
        card_id=e.card_id,
        payment_id=p.id,
        reason="not_recognised",
        note=" I never paid this ",
        freezer=e.freezes,
    )
    assert frozen is True and report.status == "open" and report.note == "I never paid this"
    card = _card(db, e)
    # A user freeze: the user can lift it; compliance is untouched.
    assert card.status == "frozen" and card.user_frozen_at is not None
    assert card.compliance_frozen_at is None
    assert _anchor_status(e) == "INACTIVE"
    # One open report per payment.
    with pytest.raises(CardReportExists):
        await file_report(
            db,
            user=e.user,
            card_id=e.card_id,
            payment_id=p.id,
            reason="other",
            note=None,
            freezer=e.freezes,
        )


async def test_report_other_reason_does_not_freeze(db_session):
    db = db_session
    e = await _setup(db)
    p = _payment(db, e)
    _report, frozen = await file_report(
        db,
        user=e.user,
        card_id=e.card_id,
        payment_id=p.id,
        reason="wrong_amount",
        note=None,
        freezer=e.freezes,
    )
    assert frozen is False and _card(db, e).status == "active"


async def test_report_kept_when_freeze_fails(db_session, alerts):
    db = db_session
    e = await _setup(db)
    p = _payment(db, e)
    e.fake.card_fail_next(503)
    e.fake.card_fail_next(503)  # the read back after the lost freeze answer
    report, frozen = await file_report(
        db,
        user=e.user,
        card_id=e.card_id,
        payment_id=p.id,
        reason="not_recognised",
        note=None,
        freezer=e.freezes,
    )
    assert frozen is False
    db.expire_all()
    assert db.get(CardPaymentReport, report.id) is not None
    assert "card_report_freeze_failed" in alerts


async def test_report_only_own_card_and_its_payments(db_session):
    db = db_session
    e = await _setup(db)
    other = _other_card(db)
    theirs = CardPayment(
        card_id=other.id,
        user_id=other.user_id,
        anchor_payment_id="pay-theirs",
        status="SETTLED",
        amount_authorized=Decimal("100.00"),
    )
    db.add(theirs)
    db.commit()
    with pytest.raises(CardNotFound):
        await file_report(
            db,
            user=e.user,
            card_id=other.id,
            payment_id=theirs.id,
            reason="other",
            note=None,
            freezer=e.freezes,
        )
    # Another card's payment on my own card: not found either.
    with pytest.raises(CardPaymentNotFound):
        await file_report(
            db,
            user=e.user,
            card_id=e.card_id,
            payment_id=theirs.id,
            reason="other",
            note=None,
            freezer=e.freezes,
        )


async def test_report_moves_and_needs_a_note_to_close(db_session):
    db = db_session
    e = await _setup(db)
    p = _payment(db, e)
    report, _ = await file_report(
        db,
        user=e.user,
        card_id=e.card_id,
        payment_id=p.id,
        reason="charged_twice",
        note=None,
        freezer=e.freezes,
    )
    support = _admin(db, AdminRole.support)
    view = update_report(
        db, actor=support, report_id=report.id, status="with_anchor", resolution_note=None
    )
    assert view["status"] == "with_anchor" and view["resolved_at"] is None
    with pytest.raises(CardAdminError) as exc:
        update_report(
            db, actor=support, report_id=report.id, status="resolved", resolution_note=" "
        )
    assert exc.value.code == "REASON_REQUIRED"
    view = update_report(
        db,
        actor=support,
        report_id=report.id,
        status="resolved",
        resolution_note="Refunded by the merchant",
    )
    assert view["status"] == "resolved" and view["resolved_at"] is not None
    with pytest.raises(CardAdminError) as exc:
        update_report(
            db, actor=support, report_id=report.id, status="rejected", resolution_note="late"
        )
    assert exc.value.code == "REPORT_STATUS_INVALID"
    # A closed report frees the payment for a new one.
    again, _ = await file_report(
        db,
        user=e.user,
        card_id=e.card_id,
        payment_id=p.id,
        reason="other",
        note=None,
        freezer=e.freezes,
    )
    assert again.id != report.id


# ── admin holds (Review Focus 3) ────────────────────────────────────────


async def test_admin_hold_survives_reconcile_and_lifts(db_session):
    db = db_session
    e = await _setup(db)
    admin = _admin(db)
    assert (
        await compliance_freeze(
            db, actor=admin, card_id=e.card_id, reason="sanctions match review", freezer=e.freezes
        )
        == "repaired"
    )
    card = _card(db, e)
    assert card.status == "compliance_frozen" and card.compliance_freeze_error is None
    assert card.admin_hold_reason == "sanctions match review" and card.admin_hold_by == admin.id
    assert _anchor_status(e) == "INACTIVE"
    # The user is active, yet the daily reconcile keeps the admin's hold.
    assert await e.freezes.converge(e.user.id, verify=True) == "unchanged"
    assert _card(db, e).status == "compliance_frozen"
    with pytest.raises(CardAdminError) as exc:
        await compliance_freeze(
            db, actor=admin, card_id=e.card_id, reason="again", freezer=e.freezes
        )
    assert exc.value.code == "CARD_ALREADY_HELD"

    assert (
        await compliance_unfreeze(
            db, actor=admin, card_id=e.card_id, reason="cleared after review", freezer=e.freezes
        )
        == "unfrozen"
    )
    card = _card(db, e)
    assert card.status == "active" and card.admin_hold_at is None
    assert card.compliance_frozen_at is None and _anchor_status(e) == "ACTIVE"


async def test_admin_hold_failure_keeps_card_held(db_session, alerts):
    db = db_session
    e = await _setup(db)
    e.fake.card_fail_next(503)
    outcome = await compliance_freeze(
        db, actor=_admin(db), card_id=e.card_id, reason="review", freezer=e.freezes
    )
    assert outcome == "failed"
    card = _card(db, e)
    assert card.status == "compliance_frozen" and card.admin_hold_at is not None
    assert card.compliance_freeze_error and "card_compliance_freeze_failed" in alerts
    # The reconcile repairs it.
    assert await e.freezes.converge(e.user.id, verify=True) == "repaired"
    assert _anchor_status(e) == "INACTIVE"


async def test_lifting_admin_hold_keeps_user_freeze(db_session):
    db = db_session
    e = await _setup(db)
    admin = _admin(db)
    await e.freezes.freeze(e.user, e.card_id)
    await compliance_freeze(db, actor=admin, card_id=e.card_id, reason="review", freezer=e.freezes)
    await compliance_unfreeze(
        db, actor=admin, card_id=e.card_id, reason="cleared", freezer=e.freezes
    )
    card = _card(db, e)
    # The user's own freeze stays, and Anchor stays INACTIVE.
    assert card.status == "frozen" and card.user_frozen_at is not None
    assert _anchor_status(e) == "INACTIVE"


async def test_lifting_admin_hold_keeps_access_hold(db_session):
    db = db_session
    e = await _setup(db)
    admin = _admin(db)
    e.user.access_state = UserAccessState.restricted
    db.commit()
    await compliance_freeze(db, actor=admin, card_id=e.card_id, reason="review", freezer=e.freezes)
    await compliance_unfreeze(
        db, actor=admin, card_id=e.card_id, reason="cleared", freezer=e.freezes
    )
    card = _card(db, e)
    # The access state still stops money out: the card stays held.
    assert card.status == "compliance_frozen" and card.compliance_frozen_at is not None
    assert _anchor_status(e) == "INACTIVE"


async def test_unfreeze_without_admin_hold_refused(db_session):
    db = db_session
    e = await _setup(db)
    with pytest.raises(CardAdminError) as exc:
        await compliance_unfreeze(
            db, actor=_admin(db), card_id=e.card_id, reason="nothing", freezer=e.freezes
        )
    assert exc.value.code == "CARD_NOT_HELD"


async def test_support_role_cannot_see_compliance_reason(db_session):
    db = db_session
    e = await _setup(db)
    compliance = _admin(db)
    await compliance_freeze(
        db, actor=compliance, card_id=e.card_id, reason="possible mule account", freezer=e.freezes
    )
    card = _card(db, e)
    support_view = admin_card_view(db, card, _admin(db, AdminRole.support))
    assert support_view["held_for_compliance"] is True
    assert support_view["compliance"] is None
    assert "possible mule account" not in repr(support_view)
    full = admin_card_view(db, card, compliance)
    assert full["compliance"]["admin_hold"]["reason"] == "possible mule account"
    # Never a card number in either view.
    for v in (support_view, full):
        assert set(v) >= {"last4", "masked_pan"} and "pan" not in v and "cvv" not in v


# ── the approved admin unfund (C15) ─────────────────────────────────────


async def _held_card_with_money(db, e, amount="5000"):
    await e.funding.fund(e.user, e.card_id, amount)
    e.user.access_state = UserAccessState.restricted
    db.commit()
    assert await e.freezes.converge(e.user.id) == "frozen"


async def test_admin_unfund_needs_approval(db_session, quiet):
    db = db_session
    e = await _setup(db)
    await _held_card_with_money(db, e)
    wallet_before = _wallet(db, e.user)
    maker, checker = _admin(db), _admin(db)

    # Support cannot even ask.
    with pytest.raises(AdminApprovalError) as exc:
        request_unfund(
            db, actor=_admin(db, AdminRole.support), card_id=e.card_id, reason="customer asked"
        )
    assert exc.value.code == "ADMIN_FORBIDDEN"

    approval = request_unfund(db, actor=maker, card_id=e.card_id, reason="return the money")
    assert approval.status == "pending"
    # Asking moves nothing.
    assert _card(db, e).admin_unfund_at is None
    assert [r.direction for r in _rows(db, e.user)] == ["fund"]
    # The maker cannot approve it, not even with break glass.
    with pytest.raises(AdminApprovalError) as exc:
        AdminApprovalService.approve(db, approver=maker, approval_id=approval.id)
    assert exc.value.code == "APPROVAL_SELF_APPROVE"
    with pytest.raises(AdminApprovalError) as exc:
        AdminApprovalService.approve(
            db, approver=maker, approval_id=approval.id, break_glass=True, reason="urgent"
        )
    assert exc.value.code == "BREAK_GLASS_NOT_ALLOWED"

    AdminApprovalService.approve(db, approver=checker, approval_id=approval.id)
    assert _card(db, e).admin_unfund_at is not None
    assert ("unfund", e.card_id) in quiet
    # The worker moves everything on the card back to the balance.
    row = await e.funding.unfund_for_admin(e.card_id)
    assert row.direction == "unfund" and row.status == "completed"
    assert row.amount_kobo == 500_000
    assert _wallet(db, e.user) == wallet_before + Decimal("5000.00")
    card = _card(db, e)
    assert card.admin_unfund_at is None and card.status == "compliance_frozen"
    # The history row says nothing about an admin (no tipping off).
    from app.db.models.transaction import Transaction
    from app.utils.masking import without_internal_meta

    db.expire_all()
    tx = db.get(Transaction, row.transaction_id)
    assert tx.meta["card_move_origin"] == "admin"
    assert "card_move_origin" not in without_internal_meta(tx.meta)
    assert "admin" not in repr(without_internal_meta(tx.meta))
    # Run again: nothing to do.
    assert await e.funding.unfund_for_admin(e.card_id) is None


async def test_admin_unfund_only_for_a_held_card(db_session):
    db = db_session
    e = await _setup(db)
    await e.funding.fund(e.user, e.card_id, "1000")
    with pytest.raises(AdminApprovalError) as exc:
        request_unfund(db, actor=_admin(db), card_id=e.card_id, reason="return it")
    assert exc.value.code == "CARD_NOT_HELD"


async def test_admin_unfund_retried_by_the_sweep(db_session):
    db = db_session
    e = await _setup(db)
    await _held_card_with_money(db, e, "3000")
    approval = request_unfund(db, actor=_admin(db), card_id=e.card_id, reason="return it")
    AdminApprovalService.approve(db, approver=_admin(db), approval_id=approval.id)
    # Anchor down when the queued task runs: the marker stays.
    e.fake.card_fail_next(503)
    counts = await sweep_admin_unfunds(e.funding)
    assert counts == {"admin_unfund_card_provider_unavailable": 1}
    assert _card(db, e).admin_unfund_at is not None
    # The next sweep moves it.
    assert await sweep_admin_unfunds(e.funding) == {"admin_unfund_started": 1}
    assert _card(db, e).admin_unfund_at is None
    assert sorted(r.direction for r in _rows(db, e.user)) == ["fund", "unfund"]


async def test_admin_writes_audited(db_session):
    db = db_session
    e = await _setup(db)
    await _held_card_with_money(db, e, "2000")
    a, b = _admin(db), _admin(db)
    p = _payment(db, e)
    report, _ = await file_report(
        db,
        user=e.user,
        card_id=e.card_id,
        payment_id=p.id,
        reason="other",
        note=None,
        freezer=e.freezes,
    )
    before = len(_audit_actions(db))
    await compliance_freeze(db, actor=a, card_id=e.card_id, reason="review", freezer=e.freezes)
    await compliance_unfreeze(db, actor=a, card_id=e.card_id, reason="cleared", freezer=e.freezes)
    approval = request_unfund(db, actor=a, card_id=e.card_id, reason="return it")
    AdminApprovalService.approve(db, approver=b, approval_id=approval.id)
    update_report(
        db,
        actor=a,
        report_id=report.id,
        status="rejected",
        resolution_note="Payment was the user's own",
    )
    assert _audit_actions(db)[before:] == [
        "card.compliance_freeze",
        "card.compliance_unfreeze",
        "approval.requested",
        "approval.approved",
        "card.unfund",
        "card_report.update",
    ]
    db.expire_all()
    row = db.query(AdminAuditLog).filter(AdminAuditLog.action == "card.compliance_freeze").one()
    assert row.target_type == "card" and row.target_id == str(e.card_id)


async def test_only_an_admin_release_lifts_an_admin_hold(db_session):
    """Neither the converge after a reactivation nor the user can lift it."""
    db = db_session
    e = await _setup(db)
    admin = _admin(db)
    e.user.access_state = UserAccessState.restricted
    db.commit()
    await compliance_freeze(db, actor=admin, card_id=e.card_id, reason="review", freezer=e.freezes)
    # The user is reactivated: the converge (and the verify reconcile) keep the hold.
    e.user.access_state = UserAccessState.active
    db.commit()
    assert await e.freezes.converge(e.user.id) != "unfrozen"
    assert await e.freezes.converge(e.user.id, verify=True) != "unfrozen"
    assert _card(db, e).status == "compliance_frozen" and _anchor_status(e) == "INACTIVE"
    # The user's own unfreeze is refused with the neutral answer.
    with pytest.raises(CardUnavailable):
        await e.freezes.unfreeze(e.user, e.card_id)
    # Only the admin release lifts it, and it is audited.
    await compliance_unfreeze(
        db, actor=admin, card_id=e.card_id, reason="cleared", freezer=e.freezes
    )
    assert _card(db, e).status == "active" and _anchor_status(e) == "ACTIVE"
    assert _audit_actions(db)[-1] == "card.compliance_unfreeze"


# ── review fixes: the approved admin unfund never fails silently ────────


async def _approved_unfund(db, e, amount="3000"):
    await _held_card_with_money(db, e, amount)
    approval = request_unfund(db, actor=_admin(db), card_id=e.card_id, reason="return it")
    AdminApprovalService.approve(db, approver=_admin(db), approval_id=approval.id)


async def test_refused_admin_unfund_alerts_ops_not_the_user(db_session, alerts, monkeypatch):
    db = db_session
    e = await _setup(db)
    await _approved_unfund(db, e)
    pushed: list = []
    monkeypatch.setattr(cfs, "_notify", lambda db, uid, ev, ctx: pushed.append(ev))
    e.fake.card_transfer_fail_next(400)
    row = await e.funding.unfund_for_admin(e.card_id)
    assert row.status == "failed"
    assert "card_admin_unfund_failed" in alerts
    assert pushed == []  # the user did not ask for this move
    # The money is still on the held card; nothing retries a refused move.
    assert _card(db, e).admin_unfund_at is None
    assert await sweep_admin_unfunds(e.funding) == {}


async def test_admin_unfund_dropped_when_card_no_longer_held(db_session):
    db = db_session
    e = await _setup(db)
    await _approved_unfund(db, e)
    # Lifted before the worker ran (admin release and the user reactivated).
    e.user.access_state = UserAccessState.active
    db.commit()
    await e.freezes.converge(e.user.id)
    assert _card(db, e).compliance_frozen_at is None
    assert await e.funding.unfund_for_admin(e.card_id) is None
    assert _card(db, e).admin_unfund_at is None
    assert [r.direction for r in _rows(db, e.user)] == ["fund"]


async def test_stuck_admin_unfund_alerts_once_an_hour(db_session, alerts):
    db = db_session
    e = await _setup(db)
    await _approved_unfund(db, e)
    e.fake.card_fail_next(503)
    await sweep_admin_unfunds(e.funding)
    assert "card_admin_unfund_stuck" not in alerts  # under an hour
    e.clock.advance(hours=2)
    e.fake.card_fail_next(503)
    await sweep_admin_unfunds(e.funding)
    assert alerts.count("card_admin_unfund_stuck") == 1
    e.fake.card_fail_next(503)
    await sweep_admin_unfunds(e.funding)
    assert alerts.count("card_admin_unfund_stuck") == 1  # the clock restarted
    assert _card(db, e).admin_unfund_at is not None
