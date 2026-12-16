"""Customer step-up (N18): the Dojah face check that answers a 428.

A check passes ONLY when Dojah says liveness passed AND the live capture
matches THIS user's own BVN photo (the BVN bound at KYC, compared by blind
index) at ``DOJAH_FACE_MATCH_THRESHOLD`` or more. The backend fetches the
result from Dojah by the reference it minted for this challenge; anything else
fails closed. The four tests the ledger requires are marked REQUIRED.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.pii_crypto import blind_index
from app.db.models.customer_security import SecurityEvent, StepUpAttempt
from app.db.models.transaction_hold import StepUpGrant
from app.db.models.user import KycLevel, User
from app.integrations.dojah.step_up import StepUpCheckResult
from app.services import transaction_gate as gate_mod
from app.services.customer_step_up_service import (
    StepUpFailed,
    StepUpLocked,
    StepUpNeedsBvn,
    StepUpNotFound,
    StepUpPending,
    StepUpService,
    StepUpUnavailable,
)
from app.services.step_up_lockout import lock_until
from app.services.transaction_gate import StepUpNeed, TransactionGate

T0 = datetime(2026, 12, 10, 21, 0, tzinfo=UTC)
CP = "user:00000000-0000-0000-0000-0000000000cc"


def _digits(seed: int) -> str:
    # Built at runtime: an 11-digit test value, never a literal in the file.
    return str(10**10 + seed * 7919)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(gate_mod, "_alert", lambda *a, **k: None)
    monkeypatch.setattr(gate_mod, "_notify_user", lambda *a, **k: None)
    monkeypatch.setattr(settings, "DOJAH_STEP_UP_WIDGET_ID", "widget-step-up-test")
    monkeypatch.setattr(settings, "DOJAH_APP_ID", "app-test")
    monkeypatch.setattr(settings, "DOJAH_PUBLIC_KEY", "pub-test")
    monkeypatch.setattr(settings, "DOJAH_FACE_MATCH_THRESHOLD", 70)
    # A neutral marker built at runtime, not a secret-looking literal.
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "-".join(["blind", "index", "marker"]) * 3)


def _user(db, seed: int) -> User:
    u = User(
        email=f"{uuid4().hex[:6]}@example.com",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Step User",
        password_hash="x",
        kyc_level=KycLevel.tier_2,
        bvn_bidx=blind_index(_digits(seed)),
    )
    db.add(u)
    db.commit()
    u._test_bvn = _digits(seed)
    return u


@pytest.fixture
def user(db_session):
    return _user(db_session, 1)


@pytest.fixture
def other(db_session):
    return _user(db_session, 2)


class _Policy:
    def required(self, db, user_id, rail, amount, now):
        return StepUpNeed(["dojah_liveness"], "large_amount")


class _Provider:
    """Answers Dojah's result for a reference from a programmed table."""

    def __init__(self):
        self.results: dict[str, StepUpCheckResult] = {}
        self.calls: list[str] = []
        self.error: Exception | None = None

    async def fetch_step_up(self, *, reference_id: str) -> StepUpCheckResult:
        self.calls.append(reference_id)
        if self.error is not None:
            raise self.error
        return self.results[reference_id]


def _result(ref, bvn, *, liveness=True, score=92.0, status="success", vt="bvn"):
    return StepUpCheckResult(
        reference_id=ref,
        status=status,
        verification_type=vt,
        liveness_passed=liveness,
        match_score=score,
        id_number=SecretStr(bvn) if bvn else None,
        id_verified=True,
    )


def _challenge(db, user, amount="250000.00", now=T0) -> str:
    """A payment asks for a step-up: returns the ``step_up_id`` of the 428."""
    d = TransactionGate(db, now=now, step_up_policies=[_Policy()]).check(
        user_id=user.id, rail="p2p", amount=Decimal(amount), counterparty_key=CP
    )
    assert d.outcome == "step_up", d
    return d.step_up_token


def _pay(db, user, token, amount="250000.00", now=T0):
    return TransactionGate(db, now=now, step_up_policies=[_Policy()]).check(
        user_id=user.id,
        rail="p2p",
        amount=Decimal(amount),
        counterparty_key=CP,
        step_up_token=token,
    )


def _svc(db, provider, now=T0):
    return StepUpService(db, provider=provider, now=now)


async def _pass(db, user, provider, sid, now=T0) -> str:
    cfg = _svc(db, provider, now).start(user, sid)
    provider.results[cfg["reference_id"]] = _result(cfg["reference_id"], user._test_bvn)
    return await _svc(db, provider, now).complete(user, sid, cfg["reference_id"])


# ── the happy path ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_start_returns_the_widget_config_and_a_fresh_reference(db_session, user):
    sid = _challenge(db_session, user)
    cfg = _svc(db_session, _Provider()).start(user, sid)
    assert cfg["app_id"] == "app-test"
    assert cfg["public_key"] == "pub-test"
    assert cfg["widget_id"] == "widget-step-up-test"
    assert cfg["reference_id"].startswith("STEPUP-")
    assert cfg["step_up_id"] == sid
    assert cfg["expires_at"].endswith("+00:00")
    grant = db_session.query(StepUpGrant).one()
    assert grant.provider_reference == cfg["reference_id"]


@pytest.mark.asyncio
async def test_pass_returns_a_new_single_use_token_that_pays_once(db_session, user):
    provider = _Provider()
    sid = _challenge(db_session, user)
    token = await _pass(db_session, user, provider, sid)
    assert token and token != sid  # rotated: the 428 id itself never pays
    assert _pay(db_session, user, sid).outcome == "step_up"
    db_session.rollback()
    assert _pay(db_session, user, token).outcome == "allow"
    db_session.commit()
    assert _pay(db_session, user, token).outcome == "step_up"  # used once
    attempt = db_session.query(StepUpAttempt).one()
    assert attempt.outcome == "passed"


@pytest.mark.asyncio
async def test_backend_fetches_by_the_reference_it_minted(db_session, user):
    provider = _Provider()
    sid = _challenge(db_session, user)
    await _pass(db_session, user, provider, sid)
    grant = db_session.query(StepUpGrant).one()
    assert provider.calls == [grant.provider_reference]


# ── REQUIRED 1: a different person's live face fails ───────────────────────


@pytest.mark.asyncio
async def test_required_different_persons_face_fails(db_session, user):
    provider = _Provider()
    sid = _challenge(db_session, user)
    cfg = _svc(db_session, provider).start(user, sid)
    ref = cfg["reference_id"]
    # Liveness passed, but the live face scores below the threshold against
    # this user's BVN photo.
    provider.results[ref] = _result(ref, user._test_bvn, score=41.0)
    with pytest.raises(StepUpFailed):
        await _svc(db_session, provider).complete(user, sid, ref)
    assert db_session.query(StepUpGrant).one().status == "issued"


@pytest.mark.asyncio
async def test_required_different_persons_bvn_fails_even_with_a_high_score(db_session, user):
    """A face that matches SOME BVN photo (one the widget or app supplied) is
    not this user's: the BVN must be the one bound at KYC."""
    provider = _Provider()
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    provider.results[ref] = _result(ref, _digits(99), score=99.0)
    with pytest.raises(StepUpFailed):
        await _svc(db_session, provider).complete(user, sid, ref)


@pytest.mark.asyncio
async def test_score_exactly_at_threshold_passes_and_missing_score_fails_closed(db_session, user):
    """No score is provider trouble (503), not the customer's failure: it
    fails closed without counting toward the lockout (review M1)."""
    provider = _Provider()
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    provider.results[ref] = _result(ref, user._test_bvn, score=None)
    with pytest.raises(StepUpUnavailable):
        await _svc(db_session, provider).complete(user, sid, ref)
    assert db_session.query(StepUpAttempt).count() == 0
    assert db_session.query(StepUpGrant).one().status == "issued"
    ref2 = _svc(db_session, provider).start(user, sid)["reference_id"]
    provider.results[ref2] = _result(ref2, user._test_bvn, score=70.0)
    assert await _svc(db_session, provider).complete(user, sid, ref2)


# ── REQUIRED 2: a photo or replay fails liveness ───────────────────────────


@pytest.mark.asyncio
async def test_required_photo_or_replay_fails_liveness(db_session, user):
    provider = _Provider()
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    # A printed photo of the right person: the face matches, liveness fails.
    provider.results[ref] = _result(ref, user._test_bvn, liveness=False, score=97.0)
    with pytest.raises(StepUpFailed):
        await _svc(db_session, provider).complete(user, sid, ref)
    attempt = db_session.query(StepUpAttempt).one()
    assert (attempt.outcome, attempt.failure_reason) == ("failed", "liveness_failed")


# ── REQUIRED 3: a result reused for a second payment fails ─────────────────


@pytest.mark.asyncio
async def test_required_result_reused_for_a_second_payment_fails(db_session, user):
    provider = _Provider()
    first = _challenge(db_session, user)
    await _pass(db_session, user, provider, first)
    passed_ref = db_session.query(StepUpGrant).one().provider_reference
    # A second payment asks again; the passed result is offered for it.
    second = _challenge(db_session, user, amount="300000.00")
    _svc(db_session, provider).start(user, second)
    with pytest.raises(StepUpFailed):
        await _svc(db_session, provider).complete(user, second, passed_ref)
    # The same result cannot verify the first challenge twice either.
    with pytest.raises((StepUpFailed, StepUpNotFound)):
        await _svc(db_session, provider).complete(user, first, passed_ref)
    grants = {g.fingerprint: g.status for g in db_session.query(StepUpGrant).all()}
    assert sorted(grants.values()) == ["issued", "verified"]


# ── REQUIRED 4: a result from another user's session fails ─────────────────


@pytest.mark.asyncio
async def test_required_result_from_another_users_session_fails(db_session, user, other):
    provider = _Provider()
    theirs = _challenge(db_session, other)
    other_ref = _svc(db_session, provider).start(other, theirs)["reference_id"]
    provider.results[other_ref] = _result(other_ref, other._test_bvn)
    mine = _challenge(db_session, user)
    _svc(db_session, provider).start(user, mine)
    with pytest.raises(StepUpFailed):
        await _svc(db_session, provider).complete(user, mine, other_ref)
    # And the other user's 428 id is not mine to start or complete.
    with pytest.raises(StepUpNotFound):
        _svc(db_session, provider).start(user, theirs)
    with pytest.raises(StepUpNotFound):
        await _svc(db_session, provider).complete(user, theirs, other_ref)
    assert provider.calls == []  # nothing was fetched for a foreign reference


@pytest.mark.asyncio
async def test_dojah_result_for_another_reference_fails(db_session, user):
    """Dojah answering with a different reference than asked is not ours."""
    provider = _Provider()
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    provider.results[ref] = _result("STEPUP-somebody-else", user._test_bvn)
    with pytest.raises(StepUpFailed):
        await _svc(db_session, provider).complete(user, sid, ref)


# ── fail closed ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_widget_id_fails_closed(db_session, user, monkeypatch):
    monkeypatch.setattr(settings, "DOJAH_STEP_UP_WIDGET_ID", None)
    sid = _challenge(db_session, user)
    with pytest.raises(StepUpUnavailable):
        _svc(db_session, _Provider()).start(user, sid)


@pytest.mark.asyncio
async def test_user_without_a_bvn_fails_closed(db_session, user):
    user.bvn_bidx = None
    db_session.commit()
    sid = _challenge(db_session, user)
    with pytest.raises(StepUpNeedsBvn):
        _svc(db_session, _Provider()).start(user, sid)


@pytest.mark.asyncio
async def test_dojah_down_fails_closed_and_is_not_counted(db_session, user):
    provider = _Provider()
    provider.error = RuntimeError("dojah down")
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    with pytest.raises(StepUpUnavailable):
        await _svc(db_session, provider).complete(user, sid, ref)
    assert db_session.query(StepUpAttempt).count() == 0
    assert db_session.query(StepUpGrant).one().status == "issued"


@pytest.mark.asyncio
async def test_pending_result_asks_to_retry_and_is_not_counted(db_session, user):
    provider = _Provider()
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    provider.results[ref] = _result(ref, user._test_bvn, status="pending")
    with pytest.raises(StepUpPending):
        await _svc(db_session, provider).complete(user, sid, ref)
    assert db_session.query(StepUpAttempt).count() == 0
    provider.results[ref] = _result(ref, user._test_bvn)
    assert await _svc(db_session, provider).complete(user, sid, ref)


@pytest.mark.asyncio
async def test_expired_challenge_cannot_be_started_or_completed(db_session, user):
    provider = _Provider()
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    later = T0 + timedelta(minutes=11)
    with pytest.raises(StepUpNotFound):
        _svc(db_session, provider, now=later).start(user, sid)
    provider.results[ref] = _result(ref, user._test_bvn)
    with pytest.raises(StepUpNotFound):
        await _svc(db_session, provider, now=later).complete(user, sid, ref)


@pytest.mark.asyncio
async def test_passed_token_expires_five_minutes_after_the_check(db_session, user):
    provider = _Provider()
    sid = _challenge(db_session, user)
    token = await _pass(db_session, user, provider, sid)
    assert _pay(db_session, user, token, now=T0 + timedelta(minutes=6)).outcome == "step_up"


# ── lockout: 5 failures in 15 minutes lock step-up for 30 minutes ──────────


async def _fail_once(db, user, provider, now):
    sid = _challenge(db, user, now=now)
    ref = _svc(db, provider, now).start(user, sid)["reference_id"]
    provider.results[ref] = _result(ref, user._test_bvn, score=10.0)
    await _svc(db, provider, now).complete(user, sid, ref)


@pytest.mark.asyncio
async def test_five_failures_in_15_minutes_lock_for_30_minutes(db_session, user):
    provider = _Provider()
    for i in range(4):
        with pytest.raises(StepUpFailed) as exc:
            await _fail_once(db_session, user, provider, T0 + timedelta(minutes=i * 3))
        assert exc.value.attempts_left == 4 - i
    with pytest.raises(StepUpLocked) as locked:
        await _fail_once(db_session, user, provider, T0 + timedelta(minutes=12))
    until = T0 + timedelta(minutes=42)
    assert locked.value.locked_until == until
    assert lock_until(db_session, user.id, T0 + timedelta(minutes=41)) == until
    assert lock_until(db_session, user.id, until) is None
    kinds = [e.kind for e in db_session.query(SecurityEvent).all()]
    assert kinds.count("step_up_failed") == 5 and kinds.count("step_up_locked") == 1


@pytest.mark.asyncio
async def test_locked_user_cannot_start_and_payment_answers_423(db_session, user):
    provider = _Provider()
    for i in range(5):
        with pytest.raises((StepUpFailed, StepUpLocked)):
            await _fail_once(db_session, user, provider, T0 + timedelta(minutes=i))
    now = T0 + timedelta(minutes=10)
    d = TransactionGate(db_session, now=now, step_up_policies=[_Policy()]).check(
        user_id=user.id, rail="p2p", amount=Decimal("250000.00"), counterparty_key=CP
    )
    assert d.outcome == "step_up_locked"
    assert d.expires_at == T0 + timedelta(minutes=34)
    with pytest.raises(gate_mod.StepUpLockedRefusal) as exc:
        TransactionGate(db_session, now=now, step_up_policies=[_Policy()]).enforce(
            user_id=user.id, rail="p2p", amount=Decimal("250000.00"), counterparty_key=CP
        )
    assert exc.value.status == 423 and exc.value.code == "STEP_UP_LOCKED"
    assert exc.value.details["locked_until"].endswith("+00:00")


@pytest.mark.asyncio
async def test_failures_spread_over_more_than_15_minutes_do_not_lock(db_session, user):
    provider = _Provider()
    for i in range(5):
        with pytest.raises(StepUpFailed):
            await _fail_once(db_session, user, provider, T0 + timedelta(minutes=i * 5))
    assert lock_until(db_session, user.id, T0 + timedelta(minutes=21)) is None


@pytest.mark.asyncio
async def test_unverified_government_record_fails(db_session, user):
    provider = _Provider()
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    r = _result(ref, user._test_bvn)
    provider.results[ref] = StepUpCheckResult(**{**r.__dict__, "id_verified": False})
    with pytest.raises(StepUpFailed):
        await _svc(db_session, provider).complete(user, sid, ref)


@pytest.mark.asyncio
async def test_result_from_another_widget_fails(db_session, user):
    provider = _Provider()
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    r = _result(ref, user._test_bvn)
    provider.results[ref] = StepUpCheckResult(**{**r.__dict__, "widget_id": "kyc-widget"})
    with pytest.raises(StepUpFailed):
        await _svc(db_session, provider).complete(user, sid, ref)
    ref2 = _svc(db_session, provider).start(user, sid)["reference_id"]
    r2 = _result(ref2, user._test_bvn)
    provider.results[ref2] = StepUpCheckResult(
        **{**r2.__dict__, "widget_id": "widget-step-up-test"}
    )
    assert await _svc(db_session, provider).complete(user, sid, ref2)


@pytest.mark.asyncio
async def test_double_tap_on_complete_is_not_counted_as_a_failure(db_session, user):
    """Review L6: the second of two completes with the user's own reference
    for the same check is not a failure against the honest user."""
    provider = _Provider()
    sid = _challenge(db_session, user)
    ref = _svc(db_session, provider).start(user, sid)["reference_id"]
    provider.results[ref] = _result(ref, user._test_bvn)
    # The first complete wins; simulate the second arriving after it judged.
    grant = db_session.query(StepUpGrant).one()
    svc = _svc(db_session, provider)
    assert await svc.complete(user, sid, ref)
    grant_id = grant.id
    with pytest.raises(StepUpNotFound):
        svc._pass(user.id, grant_id, ref, T0, provider.results[ref])
    assert db_session.query(StepUpAttempt).filter_by(outcome="failed").count() == 0


def test_the_old_unrotated_verify_helper_is_gone():
    """Review L3: nothing may mark a grant verified without the Dojah check
    and the token rotation."""
    assert not hasattr(gate_mod, "verify_step_up_grant")


def test_a_broken_customer_policy_fails_closed(db_session, user):
    """Review M2: the customer's own protection is not skipped on an error."""

    class _Broken:
        fail_closed = True

        def required(self, *a):
            raise RuntimeError("settings unreadable")

    d = TransactionGate(db_session, now=T0, step_up_policies=[_Broken()]).check(
        user_id=user.id, rail="p2p", amount=Decimal("250000.00"), counterparty_key=CP
    )
    assert d.outcome == "unavailable"


def test_the_builtin_customer_policy_is_fail_closed():
    from app.services.customer_security_settings import CustomerStepUpPolicy

    assert CustomerStepUpPolicy.fail_closed is True
