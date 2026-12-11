"""Screening hook and internal watch list (AML plan 4.7, Task 10)."""

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest

from app.core.security import hash_password
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.aml_alert import AmlAlert
from app.db.models.screening_result import ScreeningResult
from app.db.models.transaction_hold import TransactionHold
from app.db.models.user import KycLevel, User
from app.db.models.watchlist_entry import WatchlistEntry
from app.services import transaction_gate as gate_mod
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.aml import screening as screening_mod
from app.services.aml.screening import (
    NoopScreeningProvider,
    ScreeningMatch,
    ScreeningService,
    entry_key,
    get_provider,
    normalize_name,
    register_provider,
)
from app.services.aml.watchlist_service import ScreeningError, resolve_screening
from app.services.app_setting_admin_service import EDITABLE_SETTINGS
from app.services.transaction_facts_service import bank_key
from app.services.transaction_gate import TransactionGate

T0 = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    sent: list = []
    monkeypatch.setattr(gate_mod, "_alert", lambda kind, detail, **kw: sent.append(kind))
    monkeypatch.setattr(gate_mod, "_notify_user", lambda db, uid, ev: sent.append(ev))
    monkeypatch.setattr(screening_mod, "_ops_alert", lambda kind, detail: sent.append(kind))
    return sent


def _admin(db, role, email):
    a = AdminUser(email=email, password_hash=hash_password("pw"), full_name=email, role=role)
    db.add(a)
    db.commit()
    return a


@pytest.fixture
def comp(db_session):
    return _admin(db_session, AdminRole.compliance, "comp@example.com")


@pytest.fixture
def boss(db_session):
    return _admin(db_session, AdminRole.superadmin, "boss@example.com")


def _user(db, name="Gate User"):
    u = User(
        email=f"{uuid4().hex[:6]}@example.com",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name=name,
        password_hash="x",
        kyc_level=KycLevel.tier_2,
    )
    db.add(u)
    db.commit()
    return u


@pytest.fixture
def user(db_session):
    return _user(db_session)


def _entry(db, admin, kind, value, *, expires_at=None, removed=False):
    key, display = entry_key(kind, value)
    e = WatchlistEntry(
        kind=kind,
        value_key=key,
        display=display,
        list_type="internal",
        note="test entry",
        added_by=admin.id,
        created_at=T0 - timedelta(days=1),
        expires_at=expires_at,
        removed_at=T0 - timedelta(hours=1) if removed else None,
    )
    db.add(e)
    db.commit()
    return e


def _pay(db, user, *, cp=None, name=None, amount="5000.00", now=T0):
    return TransactionGate(db, now=now, step_up_policies=[], hold_rules=[]).check(
        user_id=user.id, rail="bank", amount=amount, counterparty_key=cp, counterparty_name=name
    )


# ── the provider interface ───────────────────────────────────────────────


def test_noop_provider_returns_no_matches_and_logs_result(db_session, user):
    assert NoopScreeningProvider().screen("Gate User", date(1990, 1, 1), {"phone": "0801"}) == []
    assert get_provider(db_session).name == "noop"

    result = ScreeningService.screen_subject(
        db_session,
        subject_type="user",
        subject_id=str(user.id),
        context="onboarding",
        name=user.full_name,
        ids={"phone": user.phone},
        user_id=user.id,
        now=T0,
    )
    db_session.commit()

    row = db_session.get(ScreeningResult, result.id)
    assert (row.provider, row.outcome, row.matches, row.resolution) == ("noop", "clear", [], None)
    assert row.subject_type == "user" and row.user_id == user.id
    assert db_session.query(AmlAlert).count() == 0


def test_provider_match_raises_r13_and_holds_the_user(db_session, user, monkeypatch):
    class _Hit:
        name = "testlist"

        def screen(self, name, dob, ids):
            return [ScreeningMatch(source="testlist", list_type="pep", kind="name", display=name)]

    register_provider("testlist", _Hit)
    result = ScreeningService.screen_subject(
        db_session,
        subject_type="user",
        subject_id=str(user.id),
        context="onboarding",
        name=user.full_name,
        user_id=user.id,
        provider=_Hit(),
        now=T0,
    )
    db_session.commit()
    assert result.outcome == "match" and result.resolution == "open"
    alert = db_session.get(AmlAlert, result.alert_id)
    assert (alert.rule_code, alert.severity, alert.status, alert.shadow) == (
        "R13",
        "high",
        "new",
        False,
    )

    # A standing open match holds every outgoing payment of this user.
    d = _pay(db_session, user, cp=f"user:{uuid4()}")
    assert d.outcome == "hold"
    hold = db_session.get(TransactionHold, d.hold_id)
    assert (hold.source, hold.rule_code) == ("watchlist", "R13")


def test_provider_error_fails_open_and_is_recorded(db_session, user, _quiet):
    class _Broken:
        name = "broken"

        def screen(self, name, dob, ids):
            raise RuntimeError("down")

    result = ScreeningService.screen_subject(
        db_session,
        subject_type="user",
        subject_id=str(user.id),
        context="onboarding",
        name=user.full_name,
        user_id=user.id,
        provider=_Broken(),
        now=T0,
    )
    assert result.outcome == "error" and result.resolution is None
    assert "screening_provider_error" in _quiet
    assert _pay(db_session, user).outcome == "allow"


# ── the watch list at the gate ───────────────────────────────────────────


def test_watchlist_hit_raises_r13_and_holds(db_session, comp, user):
    _entry(db_session, comp, "account", "0123456789")

    d = _pay(db_session, user, cp=bank_key("0123456789"), name="Somebody Else")

    assert d.outcome == "hold"
    hold = db_session.get(TransactionHold, d.hold_id)
    assert (hold.source, hold.rule_code, hold.status) == ("watchlist", "R13", "pending")
    alert = db_session.query(AmlAlert).one()
    assert (alert.rule_code, alert.severity, alert.user_id) == ("R13", "high", user.id)
    row = db_session.query(ScreeningResult).one()
    assert (row.subject_type, row.context, row.outcome, row.resolution) == (
        "counterparty",
        "payment",
        "match",
        "open",
    )
    assert row.transaction_hold_id == hold.id and row.alert_id == alert.id
    # The evidence never carries the account number, only its masked form.
    assert row.matches[0]["display"].endswith("6789")
    assert "0123456789" not in str(row.matches)
    # A payment to someone else is not held.
    assert _pay(db_session, user, cp=bank_key("9999999999"), amount="10.00").outcome == "allow"


def test_watchlist_name_match_is_normalised(db_session, comp, user):
    _entry(db_session, comp, "name", "OKAFOR, John")
    assert normalize_name("john  Okafor") == normalize_name("Okáfor John") == "john okafor"
    assert _pay(db_session, user, cp=bank_key("1111111111"), name="john okafor").outcome == "hold"


def test_name_tricks_do_not_dodge_the_list(db_session, comp, user):
    _entry(db_session, comp, "name", "John Okafor")
    for tricky in ("Jo\u200bhn Okafor", "John Ok\u0430for", "JOHN  OKAFOR."):
        assert normalize_name(tricky) == "john okafor", tricky
    assert (
        _pay(db_session, user, cp=bank_key("1111111111"), name="Jo\u200bhn Ok\u0430for").outcome
        == "hold"
    )


def test_p2p_recipient_listed_by_phone_or_name_is_held(db_session, comp, user):
    friend = _user(db_session, name="Listed Friend")
    _entry(db_session, comp, "phone", friend.phone)
    assert _pay(db_session, user, cp=f"user:{friend.id}").outcome == "hold"
    other = _user(db_session, name="Ada Named Person")
    _entry(db_session, comp, "name", "Ada Named Person")
    assert _pay(db_session, user, cp=f"user:{other.id}", amount="20.00").outcome == "hold"


def test_payer_on_watchlist_is_held(db_session, comp):
    payer = _user(db_session, name="Listed Person")
    _entry(db_session, comp, "phone", payer.phone)
    d = _pay(db_session, payer, cp=bank_key("1111111111"))
    assert d.outcome == "hold"
    row = db_session.query(ScreeningResult).one()
    assert (row.subject_type, row.user_id) == ("user", payer.id)


def test_expired_entry_ignored(db_session, comp, user):
    _entry(db_session, comp, "account", "0123456789", expires_at=T0 - timedelta(minutes=1))
    _entry(db_session, comp, "name", "Gone Person", removed=True)

    assert _pay(db_session, user, cp=bank_key("0123456789"), name="Gone Person").outcome == "allow"
    assert db_session.query(ScreeningResult).count() == 0
    assert db_session.query(AmlAlert).count() == 0


def test_same_payment_resent_is_one_hold_one_alert(db_session, comp, user):
    _entry(db_session, comp, "account", "0123456789")
    first = _pay(db_session, user, cp=bank_key("0123456789"))
    again = _pay(db_session, user, cp=bank_key("0123456789"))
    assert first.hold_id == again.hold_id
    assert db_session.query(AmlAlert).count() == 1
    # A different amount to the same listed account is a new hold, same alert (one per day).
    other = _pay(db_session, user, cp=bank_key("0123456789"), amount="7000.00")
    assert other.hold_id != first.hold_id
    assert db_session.query(AmlAlert).count() == 1


def test_watchlist_read_error_fails_closed(db_session, comp, user, monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(ScreeningService, "gate_check", staticmethod(_boom))
    assert _pay(db_session, user, cp=bank_key("0123456789")).outcome == "unavailable"


def test_released_payment_passes_the_watchlist_once(db_session, comp, user):
    from app.services.payment_hold_service import PaymentHoldService

    _entry(db_session, comp, "account", "0123456789")
    d = _pay(db_session, user, cp=bank_key("0123456789"))
    hold = db_session.get(TransactionHold, d.hold_id)
    PaymentHoldService.release(db_session, actor=comp, ref=hold.reference, reason="checked", now=T0)
    db_session.commit()
    assert _pay(db_session, user, cp=bank_key("0123456789")).outcome == "allow"
    db_session.commit()
    assert _pay(db_session, user, cp=bank_key("0123456789")).outcome == "hold"


def test_payment_review_does_not_hide_a_watchlist_hit(db_session, comp, user):
    from decimal import Decimal

    from app.db.models.transaction_hold import PaymentReview
    from app.services.payment_hold_service import PaymentHoldService

    db_session.add(
        PaymentReview(
            user_id=user.id,
            min_amount=Decimal("0"),
            reason_code="fraud_suspected",
            placed_by=comp.id,
            created_at=T0 - timedelta(hours=1),
        )
    )
    db_session.commit()
    _entry(db_session, comp, "account", "0123456789")

    # The listed recipient is held as a watch list hit, not a plain review.
    d = _pay(db_session, user, cp=bank_key("0123456789"))
    hold = db_session.get(TransactionHold, d.hold_id)
    assert (hold.source, hold.rule_code) == ("watchlist", "R13")
    assert db_session.query(ScreeningResult).one().transaction_hold_id == hold.id

    # A released review hold does not skip the watch list either.
    plain = _pay(db_session, user, cp=bank_key("5555555555"), amount="10.00")
    review_hold = db_session.get(TransactionHold, plain.hold_id)
    assert review_hold.source == "payment_review"
    PaymentHoldService.release(
        db_session, actor=comp, ref=review_hold.reference, reason="checked", now=T0
    )
    db_session.commit()
    db_session.query(WatchlistEntry).update({"value_key": bank_key("5555555555")})
    db_session.commit()
    again = _pay(db_session, user, cp=bank_key("5555555555"), amount="10.00")
    assert db_session.get(TransactionHold, again.hold_id).source == "watchlist"


def test_bill_target_phone_on_the_list_is_held(db_session, comp, user):
    _entry(db_session, comp, "phone", "08031234567")
    d = TransactionGate(db_session, now=T0, step_up_policies=[], hold_rules=[]).check(
        user_id=user.id,
        rail="airtime",
        amount="500.00",
        counterparty_key="bill:" + "0" * 32,
        counterparty_phone="+2348031234567",
    )
    assert d.outcome == "hold"
    assert db_session.query(ScreeningResult).one().subject_type == "counterparty"


def test_false_positive_stops_repeat_holds_for_that_subject_only(db_session, comp, user):
    _entry(db_session, comp, "name", "Common Name")
    first = _pay(db_session, user, cp=bank_key("1111111111"), name="Common Name")
    assert first.outcome == "hold"
    row = db_session.query(ScreeningResult).one()
    resolve_screening(
        db_session,
        actor=comp,
        result_id=row.id,
        resolution="false_positive",
        note="a different person",
        now=T0,
    )
    db_session.commit()
    # Same recipient, same entry: cleared for new payments (the first hold
    # is still decided on its own), and the entry stays live for others.
    assert (
        _pay(db_session, user, cp=bank_key("1111111111"), name="Common Name", amount="8.00").outcome
        == "allow"
    )
    assert (
        _pay(db_session, user, cp=bank_key("2222222222"), name="Common Name", amount="9.00").outcome
        == "hold"
    )


def test_lost_hold_race_leaves_no_orphan_screening_row(db_session, comp, user, monkeypatch):
    from app.services.transaction_gate import GateDecision

    _entry(db_session, comp, "account", "0123456789")
    other = TransactionHold(
        reference="H-RACE",
        user_id=user.id,
        rail="bank",
        amount="1.00",
        fingerprint="other",
        source="watchlist",
        status="pending",
        created_at=T0,
    )
    db_session.add(other)
    db_session.commit()
    # Another request opened the hold first: ours finds it and stands down.
    monkeypatch.setattr(
        TransactionGate,
        "_hold",
        lambda self, **kw: GateDecision("hold", hold_id=other.id, hold_reference="H-RACE"),
    )
    d = _pay(db_session, user, cp=bank_key("0123456789"))
    assert d.hold_id == other.id
    assert db_session.query(ScreeningResult).count() == 0
    assert db_session.query(AmlAlert).count() == 0


def test_invisible_characters_do_not_dodge_the_list():
    for tricky in (
        "John\ufe0f Okafor",  # variation selector
        "Jo\u034fhn Okafor",  # combining grapheme joiner
        "John\u3164Okafor",  # Hangul filler shown as the space
        "John\u2800Okafor",  # braille blank shown as the space
        "J\u2060ohn Okafor",  # word joiner
    ):
        assert normalize_name(tricky) == "john okafor", tricky
    assert normalize_name("John Ok\u0430for") == "john okafor"
    # An unmapped letter from another script stays a letter, never a break.
    assert normalize_name("Jo\u0436n") == "jo\u0436n"


# ── approval and resolution ──────────────────────────────────────────────


def test_watchlist_edit_needs_approval(db_session, comp, boss):
    approval = AdminApprovalService.request(
        db_session,
        actor=comp,
        action_type="watchlist.add",
        payload={
            "kind": "account",
            "value": "0123456789",
            "list_type": "internal",
            "note": "mule account from a police letter",
        },
        reason="police letter 12/2026",
    )
    # Nothing is on the list until a second admin approves.
    assert db_session.query(WatchlistEntry).count() == 0
    stored = db_session.get(AdminApproval, approval.id).payload
    assert "value" not in stored and "0123456789" not in str(stored)
    assert stored["value_key"] == bank_key("0123456789")

    # The requester cannot approve their own request, and compliance cannot approve at all.
    with pytest.raises(AdminApprovalError) as exc:
        AdminApprovalService.approve(db_session, approver=comp, approval_id=approval.id)
    assert exc.value.code == "ADMIN_FORBIDDEN"

    AdminApprovalService.approve(db_session, approver=boss, approval_id=approval.id)
    entry = db_session.query(WatchlistEntry).one()
    assert (entry.kind, entry.added_by, entry.approval_id) == ("account", comp.id, approval.id)
    assert entry.display.endswith("6789")

    removal = AdminApprovalService.request(
        db_session,
        actor=comp,
        action_type="watchlist.remove",
        payload={"entry_id": str(entry.id)},
        reason="letter withdrawn",
    )
    db_session.refresh(entry)
    assert entry.removed_at is None
    # A super admin may never remove an entry alone (no break-glass on a removal).
    own = AdminApprovalService.request(
        db_session,
        actor=boss,
        action_type="watchlist.add",
        payload={"kind": "name", "value": "Other Person", "list_type": "internal", "note": "n o"},
        reason="urgent",
    )
    AdminApprovalService.approve(
        db_session,
        approver=boss,
        approval_id=own.id,
        break_glass=True,
        reason="Urgent police request, second admin unavailable today",
    )
    other = db_session.query(WatchlistEntry).filter_by(display="Other Person").one()
    solo = AdminApprovalService.request(
        db_session,
        actor=boss,
        action_type="watchlist.remove",
        payload={"entry_id": str(other.id)},
        reason="mistake",
    )
    with pytest.raises(AdminApprovalError) as exc:
        AdminApprovalService.approve(
            db_session,
            approver=boss,
            approval_id=solo.id,
            break_glass=True,
            reason="Removing my own entry without anyone else today",
        )
    assert exc.value.code == "BREAK_GLASS_NOT_ALLOWED"
    AdminApprovalService.approve(db_session, approver=boss, approval_id=removal.id)
    db_session.refresh(entry)
    assert entry.removed_at is not None and entry.removal_approval_id == removal.id


def test_watchlist_add_rejects_bad_values_and_duplicates(db_session, comp, boss):
    def ask(**over):
        payload = {
            "kind": "account",
            "value": "0123456789",
            "list_type": "internal",
            "note": "a note",
        } | over
        return AdminApprovalService.request(
            db_session, actor=comp, action_type="watchlist.add", payload=payload, reason="why not"
        )

    for bad in (
        {"value": "12"},
        {"kind": "phone", "value": "123"},
        {"list_type": "nope"},
        {"kind": "user", "value": "not-a-uuid"},
        {"note": ""},
    ):
        with pytest.raises(AdminApprovalError) as exc:
            ask(**bad)
        assert exc.value.code == "WATCHLIST_INVALID"
    first = ask()
    with pytest.raises(AdminApprovalError) as exc:
        ask()
    assert exc.value.code == "APPROVAL_ALREADY_PENDING"
    AdminApprovalService.approve(db_session, approver=boss, approval_id=first.id)
    with pytest.raises(AdminApprovalError) as exc:
        ask(note="another note")
    assert exc.value.code == "WATCHLIST_ENTRY_EXISTS"


def test_false_positive_lets_payments_through(db_session, comp, user):
    _entry(db_session, comp, "user", str(user.id))
    assert _pay(db_session, user, cp=bank_key("1111111111")).outcome == "hold"
    match = db_session.query(ScreeningResult).one()

    # Remove the entry, then clear the standing match: payments flow again.
    db_session.query(WatchlistEntry).update({"removed_at": T0})
    db_session.commit()
    assert _pay(db_session, user, cp=bank_key("2222222222")).outcome == "hold"
    resolve_screening(
        db_session,
        actor=comp,
        result_id=match.id,
        resolution="false_positive",
        note="different person",
        now=T0,
    )
    db_session.commit()
    assert _pay(db_session, user, cp=bank_key("3333333333")).outcome == "allow"

    with pytest.raises(ScreeningError) as exc:
        resolve_screening(
            db_session, actor=comp, result_id=match.id, resolution="confirmed", note="again"
        )
    assert exc.value.code == "SCREENING_NOT_OPEN"


def test_onboarding_screen_is_off_by_default_and_never_raises(db_session, user, monkeypatch):
    assert EDITABLE_SETTINGS["aml_screening_enabled"].default == "false"
    assert ScreeningService.screen_after_bvn(db_session, user) is None
    assert db_session.query(ScreeningResult).count() == 0

    monkeypatch.setattr(screening_mod, "screening_enabled", lambda db: True)
    row = ScreeningService.screen_after_bvn(db_session, user)
    assert row is not None and row.context == "onboarding" and row.outcome == "clear"

    monkeypatch.setattr(ScreeningService, "screen_subject", staticmethod(lambda *a, **k: 1 / 0))
    assert ScreeningService.screen_after_bvn(db_session, user) is None
