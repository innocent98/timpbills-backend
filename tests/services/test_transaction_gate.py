"""The transaction gate (AML plan Task 6b, Review Focus 5, backend-gaps 20)."""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.security import hash_password
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.transaction_hold import StepUpGrant, TransactionHold
from app.db.models.user import KycLevel, User
from app.services import transaction_gate as gate_mod
from app.services.anchor_money_errors import spend_locked_error
from app.services.notification_service import ACCESS_COPY, NotificationEvent
from app.services.p2p_errors import p2p_money_http_error
from app.services.payment_hold_service import PaymentHoldService
from app.services.transaction_gate import (
    GateUnavailable,
    NOT_ALLOWED_MESSAGE,
    STEP_UP_MESSAGE,
    UNDER_REVIEW_MESSAGE,
    StepUpRequired,
    TransactionGate,
    TransferNotAllowed,
    TransferUnderReview,
    fingerprint,
)
from app.services.wallet_hold_service import WalletHoldError

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
CP = "user:00000000-0000-0000-0000-0000000000bb"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gate_mod, "_alert", lambda kind, detail, **kw: alerts.append((kind, detail))
    )
    monkeypatch.setattr(gate_mod, "_notify_user", lambda db, uid, ev: alerts.append(("notify", ev)))
    return alerts


@pytest.fixture
def comp(db_session):
    a = AdminUser(
        email="comp@example.com",
        password_hash=hash_password("pw"),
        full_name="Comp",
        role=AdminRole.compliance,
    )
    db_session.add(a)
    db_session.commit()
    return a


@pytest.fixture
def user(db_session):
    u = User(
        email=f"{uuid4().hex[:6]}@example.com",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Gate User",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db_session.add(u)
    db_session.commit()
    return u


def _review(db, comp, user, min_amount="0"):
    r = PaymentHoldService.place_review(
        db,
        actor=comp,
        user_id=user.id,
        min_amount=min_amount,
        reason_code="fraud_suspected",
        note=None,
        now=T0 - timedelta(minutes=1),
    )
    db.commit()
    return r


def _check(db, user, amount="1000.00", cp=CP, now=T0, **kw):
    return TransactionGate(db, now=now, **kw).check(
        user_id=user.id, rail="p2p", amount=Decimal(amount), counterparty_key=cp
    )


def _enforce(db, user, amount="1000.00", cp=CP, now=T0, token=None, **kw):
    TransactionGate(db, now=now, **kw).enforce(
        user_id=user.id,
        rail="p2p",
        amount=Decimal(amount),
        counterparty_key=cp,
        step_up_token=token,
    )


def _held(db):
    db.expire_all()
    return db.query(TransactionHold).order_by(TransactionHold.created_at).all()


def verify_step_up_grant(db, *, user_id, token, now):
    """Test stand-in for N18's check: marks the grant verified WITHOUT rotating
    the token (production only verifies through ``StepUpService.complete``,
    which runs the Dojah judge and rotates; see test_customer_step_up.py)."""
    from sqlalchemy import update

    return (
        db.execute(
            update(StepUpGrant)
            .where(
                StepUpGrant.token_hash == gate_mod._token_hash(token),
                StepUpGrant.user_id == user_id,
                StepUpGrant.status == "issued",
                StepUpGrant.expires_at > now,
            )
            .values(status="verified", verified_at=now)
        ).rowcount
        == 1
    )


class _Policy:
    def __init__(self, methods=("face",)):
        self.methods = list(methods)

    def required(self, db, user_id, rail, amount, now):
        return self.methods


class _Rule:
    code = "R07"

    def should_hold(self, db, **kw):
        return True


# ── allow / hold ────────────────────────────────────────────────────────────


def test_no_review_no_policy_allows(db_session, user):
    assert _check(db_session, user).outcome == "allow"
    assert _held(db_session) == []


def test_payment_review_holds_with_reference_and_alerts_once(db_session, comp, user, _quiet):
    _review(db_session, comp, user)
    with pytest.raises(TransferUnderReview) as exc:
        _enforce(db_session, user)
    [hold] = _held(db_session)
    assert hold.status == "pending" and hold.source == "payment_review"
    assert hold.reference.startswith("HLD")
    assert exc.value.details["reference"] == hold.reference
    assert exc.value.details["status"] == "under_review"
    assert exc.value.details["amount"] == "1000.00"
    # Explicit UTC offset on every time the app reads (backend-gaps 20.2).
    assert exc.value.details["created_at"].endswith("+00:00")
    assert [k for k, _ in _quiet] == ["payment_held", "notify"]


def test_resend_with_a_new_key_returns_the_same_hold(db_session, comp, user, _quiet):
    """backend-gaps 20.1: the gate never sees the idempotency key; the same
    user, rail, amount and recipient find the same open hold, so approving can
    never pay twice. The resend does not alert again."""
    _review(db_session, comp, user)
    refs = []
    for _ in range(3):
        with pytest.raises(TransferUnderReview) as exc:
            _enforce(db_session, user)
        refs.append(exc.value.details["reference"])
    assert len(set(refs)) == 1 and len(_held(db_session)) == 1
    assert [k for k, _ in _quiet].count("payment_held") == 1


def test_review_below_min_amount_allows(db_session, comp, user):
    _review(db_session, comp, user, min_amount="5000")
    assert _check(db_session, user, amount="4999.99").outcome == "allow"
    assert _check(db_session, user, amount="5000.00").outcome == "hold"


def test_ended_review_no_longer_holds(db_session, comp, user):
    r = _review(db_session, comp, user)
    PaymentHoldService.end_review(db_session, actor=comp, review_id=r.id, reason="cleared")
    db_session.commit()
    assert _check(db_session, user).outcome == "allow"


def test_hold_rule_extension_point(db_session, user):
    d = _check(db_session, user, hold_rules=[_Rule()])
    assert d.outcome == "hold"
    [hold] = _held(db_session)
    assert (hold.source, hold.rule_code) == ("rule", "R07")


# ── release key (Review Focus 5) ────────────────────────────────────────────


def _release(db, comp, user, now=T0):
    with pytest.raises(TransferUnderReview) as exc:
        _enforce(db, user, now=now)
    PaymentHoldService.release(
        db, actor=comp, ref=exc.value.details["reference"], reason="checked with customer", now=now
    )
    db.commit()
    return exc.value.details["reference"]


def test_release_key_only_for_same_fingerprint(db_session, comp, user):
    _review(db_session, comp, user)
    _release(db_session, comp, user)
    assert _check(db_session, user, amount="1000.01").outcome == "hold"
    assert _check(db_session, user, cp="user:" + str(uuid4())).outcome == "hold"
    other = TransactionGate(db_session, now=T0).check(
        user_id=user.id, rail="bank", amount=Decimal("1000.00"), counterparty_key=CP
    )
    assert other.outcome == "hold"
    assert _check(db_session, user).outcome == "allow"


def test_release_key_single_use(db_session, comp, user):
    _review(db_session, comp, user)
    ref = _release(db_session, comp, user)
    assert _check(db_session, user).outcome == "allow"
    db_session.commit()  # the money write commits the consumption
    again = _check(db_session, user)
    assert again.outcome == "hold" and again.hold_reference != ref


def test_release_key_expires(db_session, comp, user):
    _review(db_session, comp, user)
    _release(db_session, comp, user)
    late = _check(db_session, user, now=T0 + timedelta(hours=24, seconds=1))
    assert late.outcome == "hold"


def test_block_refuses_the_same_payment_for_24_hours(db_session, comp, user):
    _review(db_session, comp, user)
    with pytest.raises(TransferUnderReview) as exc:
        _enforce(db_session, user)
    PaymentHoldService.block(
        db_session, actor=comp, ref=exc.value.details["reference"], reason="mule pattern", now=T0
    )
    db_session.commit()
    with pytest.raises(TransferNotAllowed):
        _enforce(db_session, user, now=T0 + timedelta(hours=23))
    assert _check(db_session, user, now=T0 + timedelta(hours=25)).outcome == "hold"


def test_decided_hold_cannot_be_decided_again(db_session, comp, user):
    _review(db_session, comp, user)
    ref = _release(db_session, comp, user)
    with pytest.raises(WalletHoldError) as exc:
        PaymentHoldService.block(db_session, actor=comp, ref=ref, reason="too late")
    assert exc.value.code == "HOLD_NOT_PENDING"


def test_decisions_are_audited(db_session, comp, user):
    _review(db_session, comp, user)
    _release(db_session, comp, user)
    actions = [a for (a,) in db_session.query(AdminAuditLog.action).order_by(AdminAuditLog.id)]
    assert actions == ["payment.review.place", "payment.release"]


# ── fail open for rules and policies, fail closed for stored facts ─────────


def test_stored_facts_error_refuses_the_payment(db_session, comp, user, monkeypatch, _quiet):
    """Opus review: a block or a review that cannot be read must not let the
    payment through. Refused with 503, nothing written, session usable."""
    _review(db_session, comp, user)

    def boom(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(TransactionGate, "_active_review", boom)
    assert _check(db_session, user).outcome == "unavailable"
    with pytest.raises(GateUnavailable) as exc:
        _enforce(db_session, user)
    assert spend_locked_error(exc.value)[:2] == (503, "PAYMENTS_UNAVAILABLE")
    assert _quiet[-1][0] == "transaction_gate_unavailable"
    assert "db hiccup" not in _quiet[-1][1]
    assert _held(db_session) == []
    assert db_session.query(User).filter_by(id=user.id).one()


class _BrokenRule:
    code = "R99"

    def should_hold(self, db, **kw):
        raise RuntimeError("rule bug")


class _BrokenPolicy:
    def required(self, db, user_id, rail, amount, now):
        raise RuntimeError("policy bug")


def test_broken_rule_or_policy_is_skipped_and_alerted(db_session, user, _quiet):
    d = _check(db_session, user, hold_rules=[_BrokenRule()], step_up_policies=[_BrokenPolicy()])
    assert d.outcome == "allow"
    kinds = [k for k, _ in _quiet]
    assert kinds.count("transaction_gate_error") == 2
    assert all("bug" not in detail for _, detail in _quiet)
    # a working rule after the broken one still holds
    d = _check(db_session, user, hold_rules=[_BrokenRule(), _Rule()])
    assert d.outcome == "hold"


def test_release_of_a_bank_payment_is_bound_to_the_bank_code(db_session, comp, user):
    _review(db_session, comp, user)
    gate = lambda code: TransactionGate(db_session, now=T0)  # noqa: E731
    with pytest.raises(TransferUnderReview) as exc:
        gate("A").enforce(
            user_id=user.id,
            rail="bank",
            amount=Decimal("1000.00"),
            counterparty_key="bank:" + "a" * 32,
            match_key="bank:" + "a" * 32 + "@000014",
        )
    PaymentHoldService.release(
        db_session,
        actor=comp,
        ref=exc.value.details["reference"],
        reason="checked with customer",
        now=T0,
    )
    db_session.commit()
    other_bank = gate("B").check(
        user_id=user.id,
        rail="bank",
        amount=Decimal("1000.00"),
        counterparty_key="bank:" + "a" * 32,
        match_key="bank:" + "a" * 32 + "@000016",
    )
    assert other_bank.outcome == "hold"
    same = gate("A").check(
        user_id=user.id,
        rail="bank",
        amount=Decimal("1000.00"),
        counterparty_key="bank:" + "a" * 32,
        match_key="bank:" + "a" * 32 + "@000014",
    )
    assert same.outcome == "allow"


def test_bill_key_separates_recipient_and_product():
    from app.db.models._enums import TransactionType
    from app.services.transaction_facts_service import bill_key

    a = bill_key(TransactionType.airtime, {"network": "MTN", "phone": "08000000001"})
    assert a.startswith("bill:") and len(a) == 37 and "08000000001" not in a
    assert a == bill_key(TransactionType.airtime, {"network": "mtn", "phone": " 08000000001"})
    assert a != bill_key(TransactionType.airtime, {"network": "MTN", "phone": "08000000002"})
    assert a != bill_key(TransactionType.data, {"network": "MTN", "phone": "08000000001"})
    m = {"service_id": "ikeja-electric", "meter_number": "1234", "meter_type": "prepaid"}
    assert bill_key(TransactionType.electricity, m) != bill_key(
        TransactionType.electricity, {**m, "meter_number": "1235"}
    )
    # receipt-only fields never change the key
    assert bill_key(TransactionType.electricity, m) == bill_key(
        TransactionType.electricity, {**m, "customer_name": "X"}
    )


# ── customer step-up (N18 extension point) ──────────────────────────────────


def test_no_policy_registered_means_no_step_up(db_session, user):
    assert gate_mod._STEP_UP_POLICIES == []
    assert _check(db_session, user).outcome == "allow"


def test_step_up_token_bound_to_fingerprint_single_use(db_session, user):
    pol = [_Policy()]
    first = TransactionGate(db_session, now=T0, step_up_policies=pol).check(
        user_id=user.id, rail="p2p", amount=Decimal("1000.00"), counterparty_key=CP
    )
    assert first.outcome == "step_up" and first.methods == ["face"]
    assert first.expires_at.utcoffset() == timedelta(0)
    token = first.step_up_token
    # stored only as a hash
    grant = db_session.query(StepUpGrant).one()
    assert grant.token_hash != token and token not in grant.token_hash
    # not usable before the face check passed
    assert _gate_with(db_session, user, pol, token).outcome == "step_up"
    assert verify_step_up_grant(db_session, user_id=user.id, token=token, now=T0)
    db_session.commit()
    # another fingerprint cannot use it
    assert _gate_with(db_session, user, pol, token, amount="1000.01").outcome == "step_up"
    # backend-gaps 20.3: a resend after a PIN re-entry (new idempotency key) passes
    assert _gate_with(db_session, user, pol, token).outcome == "allow"
    db_session.commit()
    # and only once
    assert _gate_with(db_session, user, pol, token).outcome == "step_up"


def test_step_up_token_expires(db_session, user):
    pol = [_Policy()]
    token = _gate_with(db_session, user, pol, None).step_up_token
    verify_step_up_grant(db_session, user_id=user.id, token=token, now=T0)
    db_session.commit()
    late = _gate_with(db_session, user, pol, token, now=T0 + timedelta(minutes=16))
    assert late.outcome == "step_up"


def test_step_up_token_of_another_user_is_useless(db_session, user):
    other = User(
        email="o@example.com",
        phone="+2348000000777",
        full_name="O",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db_session.add(other)
    db_session.commit()
    pol = [_Policy()]
    token = _gate_with(db_session, other, pol, None).step_up_token
    verify_step_up_grant(db_session, user_id=other.id, token=token, now=T0)
    db_session.commit()
    assert _gate_with(db_session, user, pol, token).outcome == "step_up"


def test_admin_hold_beats_customer_step_up(db_session, comp, user):
    """A customer cannot pass a held payment by completing a face check."""
    pol = [_Policy()]
    token = _gate_with(db_session, user, pol, None).step_up_token
    verify_step_up_grant(db_session, user_id=user.id, token=token, now=T0)
    db_session.commit()
    _review(db_session, comp, user)
    assert _gate_with(db_session, user, pol, token).outcome == "hold"
    db_session.expire_all()
    assert db_session.query(StepUpGrant).one().status == "verified"  # not spent


def test_released_payment_still_asks_the_customer_step_up(db_session, comp, user):
    _review(db_session, comp, user)
    _release(db_session, comp, user)
    d = _gate_with(db_session, user, [_Policy()], None)
    assert d.outcome == "step_up"
    db_session.commit()
    # the release was not spent by the step-up answer
    assert db_session.query(TransactionHold).one().release_used_at is None


def _gate_with(db, user, pol, token, amount="1000.00", now=T0):
    return TransactionGate(db, now=now, step_up_policies=pol).check(
        user_id=user.id,
        rail="p2p",
        amount=Decimal(amount),
        counterparty_key=CP,
        step_up_token=token,
    )


# ── customer-facing mapping and copy ────────────────────────────────────────


def test_refusals_map_through_the_spend_lock_helpers():
    held = TransferUnderReview({"reference": "HLD0", "status": "under_review"})
    assert spend_locked_error(held) == (423, "TRANSFER_UNDER_REVIEW", UNDER_REVIEW_MESSAGE)
    http = p2p_money_http_error(held)
    assert http.status_code == 423
    assert http.detail["details"] == {"reference": "HLD0", "status": "under_review"}
    assert spend_locked_error(TransferNotAllowed()) == (
        422,
        "TRANSFER_NOT_ALLOWED",
        NOT_ALLOWED_MESSAGE,
    )
    assert "details" not in p2p_money_http_error(TransferNotAllowed()).detail
    step = p2p_money_http_error(StepUpRequired({"methods": ["face"]}))
    assert (step.status_code, step.detail["code"]) == (428, "STEP_UP_REQUIRED")


def test_bill_endpoint_helper_carries_details():
    from app.api.v1.endpoints.bills import spend_locked_http_error

    http = spend_locked_http_error(TransferUnderReview({"reference": "HLD1"}))
    assert http.status_code == 423 and http.detail["details"] == {"reference": "HLD1"}


_FORBIDDEN = re.compile(
    r"\b(aml|alert|case|str|suspicio\w*|investigat\w*|review\w*|fraud\w*|launder\w*|"
    r"compliance|sanction\w*|mule)\b|[–—]",
    re.IGNORECASE,
)
_NEW = (
    "transfer_under_review",
    "transfer_released",
    "transfer_blocked",
    "funds_on_hold",
    "funds_hold_released",
)


def test_customer_copy_has_no_tipping_off_words():
    texts = [UNDER_REVIEW_MESSAGE, NOT_ALLOWED_MESSAGE, STEP_UP_MESSAGE]
    for name in _NEW:
        texts += list(ACCESS_COPY[NotificationEvent(name)])
        for ext in ("txt", "html"):
            texts.append(
                (Path("app/integrations/email/templates/files") / f"{name}.{ext}").read_text()
            )
    for t in texts:
        assert not _FORBIDDEN.search(t), t


def test_fingerprint_ignores_amount_formatting():
    uid = uuid4()
    assert fingerprint(uid, "p2p", Decimal("10"), CP) == fingerprint(
        uid, "p2p", Decimal("10.00"), CP
    )
    assert fingerprint(uid, "p2p", Decimal("10"), None) != fingerprint(
        uid, "p2p", Decimal("10"), CP
    )
