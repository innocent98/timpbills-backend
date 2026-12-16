"""Card freezes, the compliance converge and closing a card (virtual cards
plan Task C6, Review Focus 3)."""

import re
import uuid
from decimal import Decimal

import pytest

from app.core.security import hash_password
from app.db.models._enums import UserAccessState
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.card import Card
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.errors import AnchorUnavailable
from app.services import card_errors
from app.services import card_freeze_service as cfz
from app.services import card_terminate_service as cts
from app.services import user_access_service as uas
from app.services.account_deletion_service import CARD_DELETION_ERRORS, AccountDeletionService
from app.services.card_errors import (
    CardNotActive,
    CardUnavailable,
    CardUnfreezeRefused,
)
from app.services.card_freeze_service import CardFreezeService
from app.services.card_service import UNAVAILABLE_MESSAGE, USER_STATUS
from app.services.card_terminate_service import CardTerminateService, sweep_terminating_cards
from app.services.user_access_service import UserAccessService
from tests.services.test_card_funding import _env_with_card, _rows
from tests.services.test_card_service import _env  # noqa: F401
from tests.services.test_card_service import _wallet


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    """No pushes, no queued tasks; record alerts."""
    from app.services import card_funding_service as cfs
    from app.services import card_service as cs

    monkeypatch.setattr(cs, "_notify", lambda *a, **k: None)
    monkeypatch.setattr(cfs, "_notify", lambda *a, **k: None)
    queued: list = []
    monkeypatch.setattr(cts, "enqueue_step", lambda cid: queued.append(("step", cid)))
    monkeypatch.setattr(cfz, "enqueue_sync", lambda uid: queued.append(("sync", uid)))
    return queued


@pytest.fixture
def alerts(monkeypatch):
    seen: list = []
    for mod in (cfz, cts):
        monkeypatch.setattr(mod, "card_alert", lambda kind, detail, **kw: seen.append(kind))
    return seen


async def _setup(db, **kw):
    e = await _env_with_card(db, **kw)
    e.freezes = CardFreezeService(db, card_client=e.fake, now=e.clock)
    e.closer = CardTerminateService(db, card_client=e.fake, funding=e.funding, now=e.clock)
    return e


def _card(db, e) -> Card:
    db.expire_all()
    return db.get(Card, e.card_id)


def _anchor_status(e) -> str:
    return e.fake._cards[e.anchor_card_id].status


def _set_state(db, e, state: UserAccessState) -> None:
    e.user.access_state = state
    db.commit()


# ── the user's own switch ───────────────────────────────────────────────


async def test_user_freeze_and_unfreeze(db_session):
    db = db_session
    e = await _setup(db)
    card = await e.freezes.freeze(e.user, e.card_id)
    assert card.status == "frozen" and card.user_frozen_at is not None
    assert _anchor_status(e) == "INACTIVE"
    # A second tap changes nothing and calls Anchor once only.
    await e.freezes.freeze(e.user, e.card_id)
    assert [c for c in e.fake.card_calls if c[0] == "freeze_card"] == [
        ("freeze_card", e.anchor_card_id)
    ]
    card = await e.freezes.unfreeze(e.user, e.card_id)
    assert card.status == "active" and card.user_frozen_at is None
    assert _anchor_status(e) == "ACTIVE"


async def test_unfreeze_not_eligible_reported(db_session, alerts):
    db = db_session
    e = await _setup(db)
    await e.freezes.freeze(e.user, e.card_id)
    e.fake.card_refuse_unfreeze(e.anchor_card_id)
    with pytest.raises(CardUnfreezeRefused):
        await e.freezes.unfreeze(e.user, e.card_id)
    card = _card(db, e)
    assert card.status == "frozen" and card.user_frozen_at is not None
    assert "card_unfreeze_refused" in alerts


async def test_freeze_anchor_down_changes_nothing(db_session):
    db = db_session
    e = await _setup(db)
    e.fake.card_fail_next(503)
    with pytest.raises(card_errors.CardProviderUnavailable):
        await e.freezes.freeze(e.user, e.card_id)
    card = _card(db, e)
    assert card.status == "active" and card.user_frozen_at is None


# ── Review Focus 3: compliance freezes ──────────────────────────────────


@pytest.mark.parametrize("state", [UserAccessState.restricted, UserAccessState.suspended])
async def test_restrict_and_suspend_freeze_card(db_session, state):
    db = db_session
    e = await _setup(db)
    _set_state(db, e, state)
    assert await e.freezes.converge(e.user.id) == "frozen"
    card = _card(db, e)
    assert card.status == "compliance_frozen" and card.compliance_frozen_at is not None
    assert _anchor_status(e) == "INACTIVE"
    # Repeats are no ops.
    assert await e.freezes.converge(e.user.id) == "unchanged"


async def test_user_cannot_lift_compliance_freeze(db_session):
    db = db_session
    e = await _setup(db)
    _set_state(db, e, UserAccessState.restricted)
    await e.freezes.converge(e.user.id)
    with pytest.raises(CardUnavailable):
        await e.freezes.unfreeze(e.user, e.card_id)
    with pytest.raises(CardUnavailable):
        await e.freezes.freeze(e.user, e.card_id)
    with pytest.raises(CardUnavailable):
        e.closer.request_close(e.user, e.card_id)
    assert _card(db, e).status == "compliance_frozen"
    assert _anchor_status(e) == "INACTIVE"


async def test_user_cannot_unfreeze_before_the_converge_runs(db_session):
    """Restricted, converge not run yet: the user's unfreeze fails closed."""
    db = db_session
    e = await _setup(db)
    await e.freezes.freeze(e.user, e.card_id)
    _set_state(db, e, UserAccessState.restricted)
    with pytest.raises(CardUnavailable):
        await e.freezes.unfreeze(e.user, e.card_id)
    assert _anchor_status(e) == "INACTIVE"


async def test_reactivate_lifts_only_our_compliance_freeze(db_session):
    db = db_session
    e = await _setup(db)
    # Nothing of ours to lift: no Anchor call.
    assert await e.freezes.converge(e.user.id) == "unchanged"
    assert not [c for c in e.fake.card_calls if c[0] == "unfreeze_card"]
    _set_state(db, e, UserAccessState.suspended)
    await e.freezes.converge(e.user.id)
    _set_state(db, e, UserAccessState.active)
    assert await e.freezes.converge(e.user.id) == "unfrozen"
    card = _card(db, e)
    assert card.status == "active" and card.compliance_frozen_at is None
    assert _anchor_status(e) == "ACTIVE"


async def test_reactivate_keeps_user_freeze(db_session):
    db = db_session
    e = await _setup(db)
    await e.freezes.freeze(e.user, e.card_id)
    _set_state(db, e, UserAccessState.restricted)
    assert await e.freezes.converge(e.user.id) == "frozen"
    # The user's freeze already held it at Anchor: no second freeze call.
    assert len([c for c in e.fake.card_calls if c[0] == "freeze_card"]) == 1
    _set_state(db, e, UserAccessState.active)
    assert await e.freezes.converge(e.user.id) == "unfrozen"
    card = _card(db, e)
    assert card.status == "frozen" and card.user_frozen_at is not None
    assert card.compliance_frozen_at is None
    assert _anchor_status(e) == "INACTIVE"  # still frozen: the user froze it
    assert not [c for c in e.fake.card_calls if c[0] == "unfreeze_card"]


async def test_freeze_failure_does_not_undo_restriction(db_session, alerts):
    db = db_session
    e = await _setup(db)
    _set_state(db, e, UserAccessState.restricted)
    e.fake.card_fail_next(503)
    assert await e.freezes.converge(e.user.id) == "failed"
    db.expire_all()
    assert e.user.access_state == UserAccessState.restricted
    card = _card(db, e)
    # Blocked on our side at once; the error waits for the reconcile.
    assert card.status == "compliance_frozen"
    assert card.compliance_freeze_error and "503" in card.compliance_freeze_error
    assert _anchor_status(e) == "ACTIVE"
    assert "card_compliance_freeze_failed" in alerts
    counts = await cfz.reconcile(e.freezes)
    assert counts == {"repaired": 1}
    card = _card(db, e)
    assert card.compliance_freeze_error is None and _anchor_status(e) == "INACTIVE"


async def test_failed_lift_keeps_card_blocked(db_session, alerts):
    db = db_session
    e = await _setup(db)
    _set_state(db, e, UserAccessState.suspended)
    await e.freezes.converge(e.user.id)
    _set_state(db, e, UserAccessState.active)
    e.fake.card_refuse_unfreeze(e.anchor_card_id)
    assert await e.freezes.converge(e.user.id) == "failed"
    card = _card(db, e)
    assert card.status == "compliance_frozen" and card.compliance_freeze_error
    assert "card_compliance_unfreeze_failed" in alerts
    e.fake._card_unfreeze_refused.clear()
    assert await cfz.reconcile(e.freezes) == {"unfrozen": 1}
    assert _card(db, e).status == "active"


async def test_reconcile_refreezes_a_card_unfrozen_elsewhere(db_session, alerts):
    db = db_session
    e = await _setup(db)
    _set_state(db, e, UserAccessState.restricted)
    await e.freezes.converge(e.user.id)
    await e.fake.unfreeze_card(e.anchor_card_id)  # someone unfroze it at Anchor
    assert await cfz.reconcile(e.freezes) == {"repaired": 1}
    assert _anchor_status(e) == "INACTIVE"
    assert "card_freeze_mismatch" in alerts


async def test_compliance_frozen_card_cannot_be_funded(db_session):
    db = db_session
    e = await _setup(db)
    _set_state(db, e, UserAccessState.restricted)
    await e.freezes.converge(e.user.id)
    _set_state(db, e, UserAccessState.active)  # converge not yet run for the lift
    with pytest.raises(CardUnavailable):
        await e.funding.fund(e.user, e.card_id, "500")
    with pytest.raises(CardUnavailable):
        await e.funding.unfund(e.user, e.card_id, "500")


async def test_access_changes_queue_the_card_converge(db_session, monkeypatch):
    db = db_session
    e = await _setup(db)
    synced: list = []
    monkeypatch.setattr(uas, "enqueue_card_freeze_sync", synced.append)
    monkeypatch.setattr(uas, "enqueue_anchor_freeze_sync", lambda uid: None)
    actor = AdminUser(
        email=f"comp-{uuid.uuid4().hex[:6]}@x.co",
        password_hash=hash_password("pw"),
        full_name="Comp",
        role=AdminRole.compliance,
    )
    db.add(actor)
    db.commit()
    monkeypatch.setattr(uas, "notify_access_change", lambda *a: None)
    UserAccessService.restrict(db, actor=actor, user_id=e.user.id, reason_code="aml_alert")
    assert synced == [e.user.id]


# ── closing a card (plan 4.3 path 5) ───────────────────────────────────


async def test_terminate_unfunds_then_cancels(db_session):
    db = db_session
    e = await _setup(db)
    await e.funding.fund(e.user, e.card_id, "4000")
    assert _wallet(db, e.user) == Decimal("16000.00")
    card = e.closer.request_close(e.user, e.card_id)
    assert card.status == "terminating" and card.terminate_reason == "user_request"
    assert await e.closer.step(e.card_id) == "unfunded"
    assert _wallet(db, e.user) == Decimal("20000.00")
    assert not [c for c in e.fake.card_calls if c[0] == "cancel_card"]  # money first
    assert await e.closer.step(e.card_id) == "terminated"
    card = _card(db, e)
    assert card.status == "terminated" and card.terminated_at is not None
    assert ("cancel_card", e.anchor_card_id) in e.fake.card_calls
    unfunds = [r for r in _rows(db, e.user) if r.direction == "unfund"]
    assert len(unfunds) == 1 and unfunds[0].amount_kobo == 400_000
    # A closed card is gone for good; a repeat step does nothing.
    assert await e.closer.step(e.card_id) == "skipped"


async def test_terminate_waits_for_open_moves_and_held_payments(db_session, alerts):
    db = db_session
    e = await _setup(db)
    e.fake.card_transfer_outcome("PENDING")
    row = await e.funding.fund(e.user, e.card_id, "1000")
    e.closer.request_close(e.user, e.card_id)
    assert await e.closer.step(e.card_id) == "waiting_transfer"
    e.fake.settle_card_transfer(row.reference, "COMPLETED")
    await e.funding.on_transfer_event(row.anchor_transfer_id)
    e.fake.card_transfer_outcome("COMPLETED")
    # ₦600 of the ₦1,000 is held by an unsettled payment.
    e.fake.set_card_balance(e.anchor_card_id, 40_000)
    real_get = e.fake.get_card

    async def held_get(cid):
        ac = await real_get(cid)
        return ac.model_copy(update={"ledger_kobo": 100_000})

    e.fake.get_card = held_get
    assert await e.closer.step(e.card_id) == "unfunded"
    assert await e.closer.step(e.card_id) == "waiting_settlement"
    card = _card(db, e)
    assert card.status == "terminating" and card.last_error == "held_by_payments"
    # 30 days later: ops is told once.
    e.clock.advance(days=31)
    assert await e.closer.step(e.card_id) == "waiting_settlement"
    assert await e.closer.step(e.card_id) == "waiting_settlement"
    assert alerts.count("card_terminate_overdue") == 1
    e.fake.get_card = real_get  # Anchor settled or voided it
    e.fake.set_card_balance(e.anchor_card_id, 0)
    assert await e.closer.step(e.card_id) == "terminated"


async def test_terminate_sweeper_claims_due_cards(db_session):
    db = db_session
    e = await _setup(db)
    e.closer.request_close(e.user, e.card_id)
    counts = await sweep_terminating_cards(e.closer)
    assert counts == {"terminated": 1}
    assert await sweep_terminating_cards(e.closer) == {}


async def test_closed_account_freezes_then_terminates(db_session, quiet):
    db = db_session
    e = await _setup(db)
    await e.funding.fund(e.user, e.card_id, "2000")
    _set_state(db, e, UserAccessState.closed)
    assert await e.freezes.converge(e.user.id) == "frozen_closing"
    card = _card(db, e)
    assert card.status == "terminating" and card.terminate_reason == "account_closed"
    assert card.compliance_frozen_at is not None and _anchor_status(e) == "INACTIVE"
    assert ("step", e.card_id) in quiet
    assert await e.closer.step(e.card_id) == "unfunded"
    assert await e.closer.step(e.card_id) == "terminated"
    assert _wallet(db, e.user) == Decimal("20000.00")


async def test_user_close_refused_while_creating(db_session):
    db = db_session
    e = await _setup(db)
    db.query(Card).filter(Card.id == e.card_id).update({"status": "creating"})
    db.commit()
    with pytest.raises(CardNotActive):
        e.closer.request_close(e.user, e.card_id)


# ── account deletion (plan 4.5) ─────────────────────────────────────────


class _Tokens:
    async def revoke_all(self, *, user_id):
        return None


def _empty_wallet(db, e):
    db.query(Wallet).filter(Wallet.user_id == e.user.id).update({"balance": Decimal("0")})
    db.commit()


async def test_account_deletion_terminates_card(db_session, quiet, monkeypatch):
    db = db_session
    e = await _setup(db)
    _empty_wallet(db, e)
    from app.services import account_deletion_service as ads

    monkeypatch.setattr(ads, "dispatch_delay", lambda **kw: None)
    monkeypatch.setattr(cts, "_card_client", lambda: e.fake)
    monkeypatch.setattr(ads, "enqueue_card_close", lambda cid: quiet.append(("step", cid)))
    await AccountDeletionService(db=db, token_store=_Tokens()).request_deletion(user=e.user)
    card = _card(db, e)
    assert card.status == "terminating" and card.terminate_reason == "account_deletion"
    assert ("step", e.card_id) in quiet
    assert await e.closer.step(e.card_id) == "terminated"


async def test_account_deletion_refuses_while_card_holds_money(db_session, monkeypatch):
    db = db_session
    e = await _setup(db)
    await e.funding.fund(e.user, e.card_id, "1500")
    _empty_wallet(db, e)
    from app.services import account_deletion_service as ads

    monkeypatch.setattr(ads, "dispatch_delay", lambda **kw: None)
    monkeypatch.setattr(cts, "_card_client", lambda: e.fake)
    svc = AccountDeletionService(db=db, token_store=_Tokens())
    with pytest.raises(ValueError, match="CARD_NOT_EMPTY"):
        await svc.request_deletion(user=e.user)
    db.rollback()
    db.expire_all()
    assert e.user.deleted_at is None and _card(db, e).status == "active"
    # Closing with money still on it: busy.
    e.closer.request_close(e.user, e.card_id)
    with pytest.raises(ValueError, match="CARD_BUSY"):
        await svc.request_deletion(user=e.user)


# ── tipping off ─────────────────────────────────────────────────────────

_AML_WORDS = re.compile(
    r"compliance|aml|launder|fraud|suspicious|sanction|restrict|suspend|investigat|police",
    re.IGNORECASE,
)


def test_customer_text_has_no_aml_words():
    texts = [
        cls.message
        for cls in vars(card_errors).values()
        if isinstance(cls, type) and issubclass(cls, card_errors.CardError)
    ]
    texts += [UNAVAILABLE_MESSAGE, *USER_STATUS.values(), *CARD_DELETION_ERRORS.values()]
    for text in texts:
        assert not _AML_WORDS.search(text), text
        assert "—" not in text and "–" not in text and " - " not in text, text


# ── Opus review findings (C6) ───────────────────────────────────────────


async def test_close_never_cancels_on_an_unknown_balance(db_session):
    db = db_session
    e = await _setup(db)
    await e.funding.fund(e.user, e.card_id, "1000")
    e.closer.request_close(e.user, e.card_id)
    real_get = e.fake.get_card

    async def no_balance(cid):
        ac = await real_get(cid)
        return ac.model_copy(update={"available_kobo": None, "ledger_kobo": None})

    e.fake.get_card = no_balance
    assert await e.closer.step(e.card_id) == "balance_unknown"
    assert not [c for c in e.fake.card_calls if c[0] == "cancel_card"]
    assert _card(db, e).status == "terminating"


async def test_stale_converge_cannot_lift_a_current_restriction(db_session):
    """The access state is read under the card lock, never before it."""
    db = db_session
    e = await _setup(db)
    _set_state(db, e, UserAccessState.restricted)
    await e.freezes.converge(e.user.id)
    real_card_for = e.freezes._card_for

    def card_for_then_restrict(user_id):
        # A converge that started while the user was active reaches the lock
        # only after a new restriction committed.
        card = real_card_for(user_id)
        db.execute(
            User.__table__.update()
            .where(User.id == user_id)
            .values(access_state=UserAccessState.restricted)
        )
        return card

    e.user.access_state = UserAccessState.active
    db.commit()
    e.freezes._card_for = card_for_then_restrict
    assert await e.freezes.converge(e.user.id) == "unchanged"
    assert _card(db, e).status == "compliance_frozen" and _anchor_status(e) == "INACTIVE"


async def test_account_deletion_reads_the_card_at_anchor(db_session, monkeypatch):
    db = db_session
    e = await _setup(db)
    _empty_wallet(db, e)
    from app.services import account_deletion_service as ads

    monkeypatch.setattr(ads, "dispatch_delay", lambda **kw: None)
    monkeypatch.setattr(cts, "_card_client", lambda: e.fake)
    svc = AccountDeletionService(db=db, token_store=_Tokens())
    # A merchant refund landed at Anchor; our cached balance still says zero.
    e.fake.set_card_balance(e.anchor_card_id, 50_000)
    assert _card(db, e).balance_cached == 0
    with pytest.raises(ValueError, match="CARD_NOT_EMPTY"):
        await svc.request_deletion(user=e.user)
    db.rollback()
    # Anchor unreadable: refuse, never guess.
    e.fake.set_card_balance(e.anchor_card_id, 0)
    e.fake.card_fail_next(503)
    with pytest.raises(ValueError, match="CARD_BUSY"):
        await svc.request_deletion(user=e.user)
    db.rollback()
    db.expire_all()
    assert e.user.deleted_at is None


async def test_lost_unfreeze_answer_is_read_back(db_session):
    db = db_session
    e = await _setup(db)
    await e.freezes.freeze(e.user, e.card_id)
    real = e.fake.unfreeze_card

    async def applied_then_timeout(cid):
        await real(cid)
        raise AnchorUnavailable(504, "timeout")

    e.fake.unfreeze_card = applied_then_timeout
    card = await e.freezes.unfreeze(e.user, e.card_id)
    assert card.status == "active" and card.user_frozen_at is None


async def test_restricted_user_cannot_close_before_the_converge(db_session):
    db = db_session
    e = await _setup(db)
    await e.funding.fund(e.user, e.card_id, "1000")
    _set_state(db, e, UserAccessState.restricted)
    with pytest.raises(CardUnavailable):
        e.closer.request_close(e.user, e.card_id)
    assert _card(db, e).status == "active"


async def test_deletion_rechecks_access_after_the_card_read(db_session, monkeypatch):
    """A restriction that commits while the card is read at Anchor still wins."""
    db = db_session
    e = await _setup(db)
    _empty_wallet(db, e)
    from app.services import account_deletion_service as ads

    monkeypatch.setattr(ads, "dispatch_delay", lambda **kw: None)
    real_check = ads.check_card_for_deletion

    async def restricted_meanwhile(sess, uid):
        await real_check(sess, uid)
        sess.execute(
            User.__table__.update()
            .where(User.id == uid)
            .values(access_state=UserAccessState.restricted)
        )
        sess.commit()

    monkeypatch.setattr(ads, "check_card_for_deletion", restricted_meanwhile)
    monkeypatch.setattr(cts, "_card_client", lambda: e.fake)
    with pytest.raises(ValueError, match="ACCOUNT_RESTRICTED"):
        await AccountDeletionService(db=db, token_store=_Tokens()).request_deletion(user=e.user)
    db.rollback()
    assert _card(db, e).status == "active"
