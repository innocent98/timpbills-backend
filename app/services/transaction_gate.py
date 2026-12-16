"""The transaction gate: one ordered checkpoint before money leaves (AML plan
Task 6b, section 4.2 "Hold before money leaves", section 4.12 shared with the
customer's own protections).

Every outbound money path calls ``TransactionGate.enforce`` after its own
spend-lock, limit and balance checks and BEFORE it writes anything (no
transaction row, no debit, no Anchor call). Order:

1. **Admin stored facts.** A fingerprint blocked in the last 24 hours is
   refused; an open hold on the same fingerprint is returned as is (a resend
   under a new idempotency key never makes a second hold, backend-gaps 20.1);
   a released hold lets exactly that fingerprint through once; otherwise an
   active ``payment_reviews`` row holds the payment; then the watch list
   (Task 10, ``aml.screening.ScreeningService.gate_check``): an open or
   confirmed screening match on the payer, or a payer or recipient on the
   watch list, holds it (``source = watchlist``, rule R13). A customer can never pass
   any of these with a step-up (``test_admin_hold_beats_customer_step_up``).
2. **The customer's own step-up policy** (Night Shield, Large amount check,
   N18, ``customer_security_settings.CustomerStepUpPolicy``, always on): answers
   ``step_up`` with a one-time challenge bound to the fingerprint (428), or
   ``step_up_locked`` (423) while 5 failed face checks lock the customer out.
   A user with no settings row has both protections off and is never asked.
3. Platform limits: already checked by the caller.
4. **AML rules whose action is ``hold``** (Task 7, ``aml.gate_rules``: R04 and
   R07, only while ``aml_engine_mode`` is ``live``). Skipped for a released
   fingerprint: the reviewer already looked at this payment.

Fail open for the rule gate, fail closed for stored restrictions (Global
Constraints): an AML rule (or a registered policy) that raises is skipped with
an ops alert, so an AML bug can never take payments down. The customer's own
protection (``fail_closed = True``, N18) is the exception: an error refuses the
payment with 503 rather than skipping the face check the customer asked for. The admin stored facts
(blocks, open holds, releases, payment reviews) fail CLOSED: if they cannot be
read, the payment is refused with 503 ``PAYMENTS_UNAVAILABLE`` and nothing
moves. Restrictions, suspensions and wallet holds are enforced elsewhere
(``raise_if_spend_locked``, ``available_balance``) and also fail closed.

Fingerprint = sha256(user, rail, amount, counterparty key). A release and a
step-up grant are bound to it server side; neither depends on the idempotency
key, so a resend after a PIN re-entry reuses them (backend-gaps 20.3), and
each is single use. The consumption is flushed, not committed, so it commits
with the caller's first commit: a payment refused before that (a rollback)
gives it back. A payment that fails AFTER the caller's first commit (a bill
whose debit then finds too little money, an Anchor transfer refused after the
row is written) has used it, and the customer needs a new release. This fails
safe: the release can never pay twice.

The step-up token comes from ``enforce(step_up_token=...)`` or, when a caller
passes none, from the request's ``X-Step-Up-Token`` header (set by
``StepUpTokenMiddleware``), so every money rail reads it.

Bank transfers pass a ``match_key`` that adds the bank code to the
fingerprint while ``counterparty_key`` stays the Task 6a account key shown to
staff; purchases pass ``transaction_facts_service.bill_key`` (recipient and
product).
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.transaction_hold import PaymentReview, StepUpGrant, TransactionHold
from app.services.wallet_service import WalletSpendLocked

RELEASE_WINDOW = timedelta(hours=24)
BLOCK_WINDOW = timedelta(hours=24)
# A challenge (the 428's ``step_up_id``) must be checked within 10 minutes;
# the token a passed check returns pays within 5 minutes of the check.
STEP_UP_TTL = timedelta(minutes=10)
STEP_UP_VERIFIED_TTL = timedelta(minutes=5)

UNDER_REVIEW_CODE = "TRANSFER_UNDER_REVIEW"
UNDER_REVIEW_MESSAGE = "This transfer is paused for a moment. Nothing has left your wallet. We will tell you when you can try again."
NOT_ALLOWED_CODE = "TRANSFER_NOT_ALLOWED"
NOT_ALLOWED_MESSAGE = "This transfer cannot be completed. Please contact support."
STEP_UP_CODE = "STEP_UP_REQUIRED"
STEP_UP_MESSAGE = "Confirm it is you to continue with this transfer."
STEP_UP_LOCKED_CODE = "STEP_UP_LOCKED"
STEP_UP_LOCKED_MESSAGE = "Too many checks did not go through. Please try again in 30 minutes."
# The same code and copy as the Anchor rail being off: nothing moved, try later.
UNAVAILABLE_CODE = "PAYMENTS_UNAVAILABLE"
UNAVAILABLE_MESSAGE = (
    "Payments are paused for a moment. No money left your account. Please try again shortly."
)


# ── refusals: subclasses of WalletSpendLocked, so every money endpoint that
# already maps a spend lock maps these too (one place: spend_locked_error) ──


class GateRefusal(WalletSpendLocked):
    status: int = 423
    code: str = ""
    message: str = ""

    def __init__(self, details: dict | None = None) -> None:
        super().__init__(self.code, reason=None)
        self.details = details or {}


class TransferUnderReview(GateRefusal):
    status, code, message = 423, UNDER_REVIEW_CODE, UNDER_REVIEW_MESSAGE


class TransferNotAllowed(GateRefusal):
    status, code, message = 422, NOT_ALLOWED_CODE, NOT_ALLOWED_MESSAGE


class StepUpRequired(GateRefusal):
    status, code, message = 428, STEP_UP_CODE, STEP_UP_MESSAGE


class StepUpLockedRefusal(GateRefusal):
    status, code, message = 423, STEP_UP_LOCKED_CODE, STEP_UP_LOCKED_MESSAGE


class GateUnavailable(GateRefusal):
    """The admin stored facts could not be read: refuse (fail closed)."""

    status, code, message = 503, UNAVAILABLE_CODE, UNAVAILABLE_MESSAGE


# ── extension points ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class StepUpNeed:
    """A policy's answer when the payment needs a check: the allowed methods
    and which protection asked (``night_shield`` or ``large_amount``)."""

    methods: list[str]
    reason: str | None = None


# When both protections ask, the 428 names Night Shield (one face check
# satisfies both).
_REASON_ORDER = ("night_shield", "large_amount")


class StepUpPolicyProvider(Protocol):
    """The customer's own protection (N18). Returns a ``StepUpNeed`` (or a
    plain list of methods) when this payment needs a step-up, else []."""

    def required(
        self, db: Session, user_id: UUID, rail: str, amount: Decimal, now: datetime
    ) -> StepUpNeed | list[str]: ...


class HoldRule(Protocol):
    """An AML rule whose action is ``hold`` (Task 7)."""

    code: str

    def should_hold(
        self,
        db: Session,
        *,
        user_id: UUID,
        rail: str,
        amount: Decimal,
        counterparty_key: str | None,
        now: datetime,
    ) -> bool: ...


_STEP_UP_POLICIES: list[StepUpPolicyProvider] = []
_HOLD_RULES: list[HoldRule] = []


def register_step_up_policy(policy: StepUpPolicyProvider) -> None:
    _STEP_UP_POLICIES.append(policy)


def _builtin_policies() -> list[StepUpPolicyProvider]:
    from app.services.customer_security_settings import (  # noqa: PLC0415
        CustomerStepUpPolicy,
    )

    return [CustomerStepUpPolicy()]


def _builtin_rules() -> list[HoldRule]:
    from app.services.aml.gate_rules import hold_rules  # noqa: PLC0415

    return list(hold_rules())


def register_hold_rule(rule: HoldRule) -> None:
    _HOLD_RULES.append(rule)


# ── decisions ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class GateDecision:
    outcome: str  # allow | hold | blocked | step_up | step_up_locked | unavailable
    hold_id: UUID | None = None
    hold_reference: str | None = None
    methods: list[str] = field(default_factory=list)
    step_up_token: str | None = None
    expires_at: datetime | None = None
    reason: str | None = None


ALLOW = GateDecision("allow")
_CLEAR = object()  # the watch list step found nothing
UNAVAILABLE = GateDecision("unavailable")


def fingerprint(user_id: UUID, rail: str, amount: Decimal, counterparty_key: str | None) -> str:
    amt = Decimal(amount).quantize(Decimal("0.01"))
    raw = f"{user_id}|{rail}|{amt}|{counterparty_key or '-'}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; every stored time is UTC."""
    if dt is None or dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=UTC)


def new_hold_reference() -> str:
    return "HLD" + secrets.token_hex(8).upper()


def hold_details(hold: TransactionHold) -> dict:
    """The 423 body's ``details``: the held payment, so the app shows it as
    pending review and keeps it (backend-gaps 20.1). Neutral: no reason."""
    return {
        "reference": hold.reference,
        "status": "under_review",
        "amount": str(Decimal(hold.amount).quantize(Decimal("0.01"))),
        "created_at": _aware(hold.created_at).isoformat(),
    }


class TransactionGate:
    def __init__(
        self,
        db: Session,
        *,
        now: datetime | None = None,
        step_up_policies: Sequence[StepUpPolicyProvider] | None = None,
        hold_rules: Sequence[HoldRule] | None = None,
    ) -> None:
        self._db = db
        self._now = now
        self._policies = list(
            [*_builtin_policies(), *_STEP_UP_POLICIES]
            if step_up_policies is None
            else step_up_policies
        )
        self._rules = list([*_builtin_rules(), *_HOLD_RULES] if hold_rules is None else hold_rules)
        self._after_commit: list[tuple] = []

    # ── public ────────────────────────────────────────────────────────────

    def check(
        self,
        *,
        user_id: UUID,
        rail: str,
        amount: Decimal,
        counterparty_key: str | None = None,
        counterparty_name: str | None = None,
        counterparty_phone: str | None = None,
        step_up_token: str | None = None,
        match_key: str | None = None,
    ) -> GateDecision:
        """Decide. Writes a hold or a step-up grant and COMMITS it (the caller
        then raises, which rolls its own work back); an ``allow`` only flushes
        the consumption of a release or a grant, so it commits with the money
        write. Call it before the money operation writes anything."""
        now = self._now or datetime.now(UTC)
        amount = Decimal(amount).quantize(Decimal("0.01"))
        if step_up_token is None:
            from app.core.step_up_context import current_step_up_token  # noqa: PLC0415

            step_up_token = current_step_up_token.get()
        try:
            with self._db.begin_nested():
                decision = self._decide(
                    user_id=user_id,
                    rail=rail,
                    amount=amount,
                    counterparty_key=counterparty_key,
                    counterparty_name=counterparty_name,
                    counterparty_phone=counterparty_phone,
                    step_up_token=step_up_token,
                    now=now,
                    match_key=match_key or counterparty_key,
                )
        except Exception as exc:  # noqa: BLE001 - stored facts fail CLOSED
            # Policies and rules already fail open inside ``_decide_once``; an
            # error here means blocks, holds or reviews could not be read.
            self._after_commit.clear()
            log.error("transaction_gate_unavailable rail=%s err=%s", rail, type(exc).__name__)
            _alert(
                "transaction_gate_unavailable",
                f"rail={rail} err={type(exc).__name__}",
                hint="Payments for this user are refused until the gate can read holds.",
            )
            return UNAVAILABLE
        if decision.outcome in ("hold", "step_up"):
            self._db.commit()
            # Only a hold this request created alerts and notifies, and only
            # once it is committed (a resend of an open hold does neither).
            for kind, detail, uid in self._after_commit:
                _alert(
                    kind,
                    detail,
                    hint="Review it in the admin console under Holds: release or block.",
                )
                _notify_user(self._db, uid, "transfer_under_review")
        self._after_commit.clear()
        return decision

    def enforce(self, **kwargs) -> None:
        """``check`` and raise the customer-facing refusal."""
        decision = self.check(**kwargs)
        if decision.outcome == "allow":
            return
        if decision.outcome == "unavailable":
            raise GateUnavailable()
        if decision.outcome == "step_up":
            now = self._now or datetime.now(UTC)
            # The one 428 contract (N18 design note item 4 and the app's
            # ``parseStepUpRequired``): the id is opaque; the app starts and
            # completes the check with it, then resends the SAME request with
            # ``X-Step-Up-Token`` and the same Idempotency-Key.
            raise StepUpRequired(
                {
                    "step_up_id": decision.step_up_token,
                    "methods": decision.methods,
                    "reason": decision.reason,
                    "expires_in": max(int((decision.expires_at - now).total_seconds()), 0),
                    "expires_at": decision.expires_at.isoformat(),
                }
            )
        if decision.outcome == "step_up_locked":
            raise StepUpLockedRefusal({"locked_until": decision.expires_at.isoformat()})
        hold = self._db.get(TransactionHold, decision.hold_id)
        if decision.outcome == "blocked":
            raise TransferNotAllowed()
        raise TransferUnderReview(hold_details(hold))

    # ── the ordered decision ──────────────────────────────────────────────

    def _decide(self, **kw) -> GateDecision:
        # A lost race on consuming a release re-runs the whole decision once:
        # the second pass sees the release used and treats the payment afresh.
        for _ in range(2):
            decision = self._decide_once(**kw)
            if decision is not None:
                return decision
        return self._decide_once(**kw, allow_release=False) or ALLOW

    def _decide_once(
        self,
        *,
        user_id,
        rail,
        amount,
        counterparty_key,
        counterparty_name,
        step_up_token,
        now,
        match_key,
        counterparty_phone=None,
        allow_release: bool = True,
    ) -> GateDecision | None:
        fp = fingerprint(user_id, rail, amount, match_key)
        q = self._db.query(TransactionHold).filter(TransactionHold.fingerprint == fp)

        # 1. admin stored facts (never skippable by the customer)
        blocked = (
            q.filter(
                TransactionHold.status == "blocked", TransactionHold.decided_at > now - BLOCK_WINDOW
            )
            .order_by(TransactionHold.decided_at.desc())
            .first()
        )
        if blocked is not None:
            return GateDecision("blocked", hold_id=blocked.id, hold_reference=blocked.reference)
        pending = q.filter(TransactionHold.status == "pending").first()
        if pending is not None:
            return GateDecision("hold", hold_id=pending.id, hold_reference=pending.reference)
        released = None
        if allow_release:
            released = (
                q.filter(
                    TransactionHold.status == "released",
                    TransactionHold.release_used_at.is_(None),
                    TransactionHold.release_expires_at > now,
                )
                .order_by(TransactionHold.decided_at.desc())
                .first()
            )
        # The watch list and open screening matches (Task 10) come before a
        # payment review, so an active review never hides a hit, and only the
        # release of a watch list hold skips them. Stored facts: a read error
        # fails CLOSED like the rest of step 1.
        if released is None or released.source != "watchlist":
            screened = self._watchlist_step(
                user_id=user_id,
                rail=rail,
                amount=amount,
                fp=fp,
                counterparty_key=counterparty_key,
                counterparty_name=counterparty_name,
                counterparty_phone=counterparty_phone,
                now=now,
            )
            if screened is not _CLEAR:
                return screened  # a hold, or None to decide again
        if released is None:
            review = self._active_review(user_id, amount, now)
            if review is not None:
                return self._hold(
                    user_id=user_id,
                    rail=rail,
                    amount=amount,
                    fp=fp,
                    counterparty_key=counterparty_key,
                    counterparty_name=counterparty_name,
                    source="payment_review",
                    review_id=review.id,
                    now=now,
                )

        # 2. the customer's own step-up policy
        methods: set[str] = set()
        reasons: set[str] = set()
        for p in self._policies:
            if getattr(p, "fail_closed", False):
                # The customer's own protection: an error refuses the payment
                # (503) through the stored-facts handler, never skips the check.
                need = p.required(self._db, user_id, rail, amount, now)
            else:
                need = self._fail_open(
                    p, lambda p=p: p.required(self._db, user_id, rail, amount, now), []
                )
            if isinstance(need, StepUpNeed):
                methods.update(need.methods)
                if need.reason:
                    reasons.add(need.reason)
            else:
                methods.update(need or [])
        if methods:
            if not self._consume_step_up(user_id, fp, step_up_token, now):
                from app.services.step_up_lockout import lock_until  # noqa: PLC0415

                until = lock_until(self._db, user_id, now)
                if until is not None:
                    return GateDecision("step_up_locked", expires_at=until)
                reason = next((r for r in _REASON_ORDER if r in reasons), None) or (
                    sorted(reasons)[0] if reasons else None
                )
                return self._issue_step_up(user_id, fp, sorted(methods), now, reason)

        # 4. AML rules with action ``hold`` (a released payment was reviewed)
        if released is None:
            for rule in self._rules:
                if self._fail_open(
                    rule,
                    lambda r=rule: r.should_hold(
                        self._db,
                        user_id=user_id,
                        rail=rail,
                        amount=amount,
                        counterparty_key=counterparty_key,
                        now=now,
                    ),
                    False,
                ):
                    return self._hold(
                        user_id=user_id,
                        rail=rail,
                        amount=amount,
                        fp=fp,
                        counterparty_key=counterparty_key,
                        counterparty_name=counterparty_name,
                        source="rule",
                        rule_code=rule.code,
                        now=now,
                    )

        if released is not None:
            used = self._db.execute(
                update(TransactionHold)
                .where(TransactionHold.id == released.id, TransactionHold.release_used_at.is_(None))
                .values(release_used_at=now)
            ).rowcount
            if used != 1:
                return None  # another request used it first: decide again
        return ALLOW

    # ── helpers ───────────────────────────────────────────────────────────

    def _fail_open(self, owner, fn, default):
        """Run one policy or rule; an error skips it (fail open) with an
        alert. Its own savepoint keeps a failed query from poisoning the
        stored-facts work around it."""
        try:
            with self._db.begin_nested():
                return fn()
        except Exception as exc:  # noqa: BLE001 - fail open (Global Constraints)
            name = getattr(owner, "code", None) or type(owner).__name__
            log.error("transaction_gate_error part=%s err=%s", name, type(exc).__name__)
            _alert("transaction_gate_error", f"part={name} err={type(exc).__name__}")
            return default

    def _active_review(self, user_id: UUID, amount: Decimal, now: datetime) -> PaymentReview | None:
        rows = (
            self._db.query(PaymentReview)
            .filter(PaymentReview.user_id == user_id, PaymentReview.ended_at.is_(None))
            .order_by(PaymentReview.created_at.desc())
            .all()
        )
        for r in rows:
            ends = _aware(r.ends_at)
            if ends is not None and ends <= now:
                continue
            if amount >= Decimal(r.min_amount or 0):
                return r
        return None

    def _watchlist_step(
        self,
        *,
        user_id,
        rail,
        amount,
        fp,
        counterparty_key,
        counterparty_name,
        counterparty_phone,
        now,
    ) -> GateDecision | None | object:
        """Run the screening gate check and hold on a hit. The screening row,
        alert and hold share one savepoint: when another request for the same
        payment opened the hold first, this request's row and alert roll back
        so no open match is left without a hold. Returns ``_CLEAR`` on no hit,
        ``None`` to decide again, or the hold decision."""
        from app.services.aml.screening import ScreeningService  # noqa: PLC0415

        sp = self._db.begin_nested()
        try:
            hit = ScreeningService.gate_check(
                self._db,
                user_id=user_id,
                counterparty_key=counterparty_key,
                counterparty_name=counterparty_name,
                counterparty_phone=counterparty_phone,
                now=now,
            )
            if hit is None:
                sp.commit()
                return _CLEAR
            queued = len(self._after_commit)
            decision = self._hold(
                user_id=user_id,
                rail=rail,
                amount=amount,
                fp=fp,
                counterparty_key=counterparty_key,
                counterparty_name=counterparty_name,
                source="watchlist",
                rule_code="R13",
                now=now,
            )
            created = len(self._after_commit) > queued
            if decision is None or not created:
                # Lost the race: the other request's hold (and its own row)
                # stand; drop ours along with its queued notice, if any.
                sp.rollback()
                del self._after_commit[queued:]
                return decision
            ScreeningService.attach_hold(self._db, hit.result_id, decision.hold_id)
            sp.commit()
            return decision
        except BaseException:
            if sp.is_active:
                sp.rollback()
            raise

    def _hold(
        self,
        *,
        user_id,
        rail,
        amount,
        fp,
        counterparty_key,
        counterparty_name,
        source,
        now,
        review_id=None,
        rule_code=None,
    ) -> GateDecision:
        hold = TransactionHold(
            reference=new_hold_reference(),
            user_id=user_id,
            rail=rail,
            amount=amount,
            counterparty_key=counterparty_key,
            counterparty_name=(counterparty_name or None),
            fingerprint=fp,
            source=source,
            rule_code=rule_code,
            payment_review_id=review_id,
            status="pending",
            created_at=now,
        )
        try:
            with self._db.begin_nested():
                self._db.add(hold)
                self._db.flush()
        except IntegrityError:
            # A concurrent request for the same payment opened it first.
            existing = (
                self._db.query(TransactionHold)
                .filter(TransactionHold.fingerprint == fp, TransactionHold.status == "pending")
                .first()
            )
            if existing is None:
                return None  # decided in between: decide again
            return GateDecision("hold", hold_id=existing.id, hold_reference=existing.reference)
        log.info("payment_held hold=%s rail=%s source=%s", hold.reference, rail, source)
        self._after_commit.append(
            (
                "payment_held",
                f"hold={hold.reference} rail={rail} source={source}"
                + (f" rule={rule_code}" if rule_code else ""),
                user_id,
            )
        )
        return GateDecision("hold", hold_id=hold.id, hold_reference=hold.reference)

    def _consume_step_up(self, user_id: UUID, fp: str, token: str | None, now: datetime) -> bool:
        if not token:
            return False
        used = self._db.execute(
            update(StepUpGrant)
            .where(
                StepUpGrant.token_hash == _token_hash(token),
                StepUpGrant.user_id == user_id,
                StepUpGrant.fingerprint == fp,
                StepUpGrant.status == "verified",
                StepUpGrant.expires_at > now,
            )
            .values(status="used", used_at=now)
        ).rowcount
        return used == 1

    def _issue_step_up(
        self, user_id: UUID, fp: str, methods: list[str], now: datetime, reason: str | None
    ) -> GateDecision:
        token = secrets.token_urlsafe(32)
        expires = now + STEP_UP_TTL
        self._db.add(
            StepUpGrant(
                user_id=user_id,
                token_hash=_token_hash(token),
                fingerprint=fp,
                methods=",".join(methods),
                status="issued",
                reason=reason,
                created_at=now,
                expires_at=expires,
            )
        )
        self._db.flush()
        return GateDecision(
            "step_up", methods=methods, step_up_token=token, expires_at=expires, reason=reason
        )


def _alert(kind: str, detail: str, **kw) -> None:
    try:
        from app.workers.tasks.aml_tasks import ops_alert  # noqa: PLC0415

        if kw:
            ops_alert(kind, detail, **kw)
        else:
            ops_alert(
                kind, detail, hint="The transaction gate errored and let the payment through."
            )
    except Exception as exc:  # noqa: BLE001 - an alert never fails a payment
        log.warning("gate alert not sent kind=%s err=%s", kind, type(exc).__name__)


def _notify_user(db: Session, user_id: UUID, event_name: str) -> None:
    from app.services.wallet_hold_service import notify_user  # noqa: PLC0415

    notify_user(db, user_id, event_name)
