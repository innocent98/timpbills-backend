"""Admin control of a user's access state (AML plan 4.1, Task 5a).

States: ``active``, ``restricted`` (signs in, receives money, cannot send or
pay), ``suspended`` (cannot sign in, every session revoked), ``closed``
(terminal). Where each state is enforced:

* sign-in and every token: ``user_access_errors.ensure_can_sign_in`` (login,
  refresh, PIN login, biometric login, OTP and PIN-setup token mints) and
  ``deps.get_current_user``;
* money out: ``WalletService.raise_if_spend_locked`` (bills, gift cards,
  betting, P2P, bank), read from ``users.access_state`` and never written into
  the wallet's own lock, so a KYC upgrade cannot clear it and lifting it never
  touches an ``over_cap`` lock (Review Focus 2);
* P2P: a suspended or closed user cannot be found or paid;
* account deletion refused while the state is not ``active``.

Rules here: stopping harm is immediate (restrict and suspend need only
``users.restrict``); lifting a state whose reason is an AML-class code needs a
second admin (``user.reactivate`` approval, N8); closing always needs one
(``user.close``). Every change writes a ``user_access_events`` row and an
audit row in the same transaction, and a customer notification after commit
unless switched off with a written reason (N5).
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import UserAccessState
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.user import User
from app.db.models.user_access_event import UserAccessEvent
from app.services.admin_audit_service import AdminAuditService
from app.services.anchor_freeze_service import enqueue_sync as enqueue_anchor_freeze_sync
from app.services.biometric_revocation import delete_biometric_key
from app.services.business_freeze_service import enqueue_sync as enqueue_business_freeze_sync
from app.services.card_freeze_service import enqueue_sync as enqueue_card_freeze_sync

ACCESS_REASON_CODES = (
    "fraud_suspected",
    "aml_alert",
    "mule_activity",
    "account_takeover",
    "sanctions_match",
    "law_enforcement_request",
    "anchor_request",
    "kyc_failure",
    "customer_request",
    "other",
)
# A state set for one of these may be lifted by one admin; every other code
# (including ``other``, fail safe) needs a second admin's approval (N8).
DIRECT_LIFT_REASONS = frozenset({"kyc_failure", "customer_request"})

NOTE_MAX = 1000
NOTIFY_OFF_REASON_MIN = 10

_A, _R, _S, _C = (
    UserAccessState.active,
    UserAccessState.restricted,
    UserAccessState.suspended,
    UserAccessState.closed,
)
# Allowed "from" states per action. ``closed`` is terminal; suspended to
# restricted is a partial lift, so it goes through reactivate.
_FROM = {
    "restrict": frozenset({_A}),
    "suspend": frozenset({_A, _R}),
    "reactivate": frozenset({_R, _S}),
    "close": frozenset({_A, _R, _S}),
}


class UserAccessError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(code)
        self.code, self.status, self.message, self.details = code, status, message, details


def _clean_note(note: str | None, *, required: bool) -> str | None:
    note = (note or "").strip() or None
    if note is not None and len(note) > NOTE_MAX:
        raise UserAccessError("ACCESS_NOTE_TOO_LONG", 422, f"Keep the note under {NOTE_MAX} characters.")
    if required and (note is None or len(note) < 3):
        raise UserAccessError("ACCESS_NOTE_REQUIRED", 422, "A note of at least 3 characters is required.")
    return note


def _clean_notify(notify: bool, notify_off_reason: str | None) -> str | None:
    """N5: switching the customer message off needs a written reason."""
    if notify:
        return None
    off = (notify_off_reason or "").strip()
    if len(off) < NOTIFY_OFF_REASON_MIN:
        raise UserAccessError(
            "NOTIFY_OFF_REASON_REQUIRED", 422,
            f"Say why the customer is not told (at least {NOTIFY_OFF_REASON_MIN} characters).",
        )
    if len(off) > NOTE_MAX:
        raise UserAccessError("ACCESS_NOTE_TOO_LONG", 422, f"Keep the reason under {NOTE_MAX} characters.")
    return off


def _clean_inputs(
    reason_code: str, note: str | None, notify: bool, notify_off_reason: str | None
) -> tuple[str, str | None, str | None]:
    if reason_code not in ACCESS_REASON_CODES:
        raise UserAccessError(
            "ACCESS_REASON_INVALID", 422, "Pick a reason from the list.",
            {"allowed": list(ACCESS_REASON_CODES)},
        )
    note = _clean_note(note, required=(reason_code == "other"))
    return reason_code, note, _clean_notify(notify, notify_off_reason)


def _audit_reason(reason_code: str, note: str | None) -> str:
    return f"{reason_code}: {note}" if note else reason_code


def _locked_user(db: Session, user_id: UUID) -> User:
    user = (
        db.query(User)
        .filter(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
        .first()
    )
    if user is None:
        raise UserAccessError("USER_NOT_FOUND", 404, "User not found")
    return user


def _check_from(user: User, action: str) -> None:
    if user.access_state not in _FROM[action]:
        raise UserAccessError(
            "ACCESS_TRANSITION_NOT_ALLOWED", 409,
            f"Cannot {action} a user who is {user.access_state.value}.",
            {"access_state": user.access_state.value},
        )


def access_summary(user: User, *, with_reason: bool) -> dict:
    """The access block on admin user views. The reason code is internal and
    shown only to roles that hold ``users.restrict`` (need to know)."""
    out: dict[str, Any] = {
        "access_state": user.access_state.value if user.access_state else _A.value,
        "access_changed_at": (
            user.access_changed_at.isoformat() if user.access_changed_at else None
        ),
    }
    if with_reason:
        out["access_reason_code"] = user.access_reason_code
        out["access_changed_by"] = str(user.access_changed_by) if user.access_changed_by else None
    return out


def notify_access_change(user: User, to_state: UserAccessState) -> None:
    """Queue the neutral push and email. Never raises."""
    from app.services.notification_service import (  # noqa: PLC0415
        NotificationEvent,
        _dispatch_safely,
    )

    event = {
        _R: NotificationEvent.account_restricted,
        _S: NotificationEvent.account_suspended,
        # Closing has no copy of its own in plan 4.9: the same neutral "on hold".
        _C: NotificationEvent.account_suspended,
        _A: NotificationEvent.account_reactivated,
    }.get(to_state)
    if event is None:
        return
    try:
        _dispatch_safely(
            user.id, user.email if user.email_verified else None, event, {}
        )
    except Exception as exc:  # noqa: BLE001 - a queue failure never undoes the change
        log.warning("access notify failed event=%s err=%s", event.value, type(exc).__name__)


class UserAccessService:
    # ----- shared write ----------------------------------------------------
    @staticmethod
    def _apply(
        db: Session, *, actor: AdminUser, user: User, action: str, to_state: UserAccessState,
        reason_code: str, note: str | None, notify: bool, notify_off_reason: str | None,
        case_id: UUID | None = None, approval_id: UUID | None = None, request: Any = None,
        revoke: bool = False,
    ) -> UserAccessEvent:
        """Change the state, write the event and the audit row. Flushes, does
        NOT commit (the caller owns the transaction)."""
        now = datetime.now(UTC)
        before = {"access_state": user.access_state.value, "reason_code": user.access_reason_code}
        event = UserAccessEvent(
            user_id=user.id, from_state=user.access_state, to_state=to_state,
            reason_code=reason_code, note=note, notify=notify,
            notify_off_reason=notify_off_reason, actor_admin_id=actor.id,
            approval_id=approval_id, case_id=case_id, created_at=now,
        )
        user.access_state = to_state
        user.access_reason_code = None if to_state is _A else reason_code
        user.access_changed_at = now
        user.access_changed_by = actor.id
        if revoke:
            # Every access token issued before now dies at get_current_user;
            # tokens minted later are refused by the state itself. The caller
            # also clears the Redis refresh tokens after commit.
            user.tokens_revoked_at = now
            delete_biometric_key(db, user.id)
        db.add(event)
        db.flush()
        AdminAuditService.record(
            db, actor=actor, action=f"user.{action}", target_type="user", target_id=str(user.id),
            before=before,
            after={
                "access_state": to_state.value, "reason_code": reason_code,
                "notify": notify, "sessions_revoked": revoke,
                "case_id": str(case_id) if case_id else None,
            },
            reason=_audit_reason(reason_code, note), approval_id=approval_id, request=request,
        )
        return event

    @classmethod
    def _immediate(
        cls, db: Session, *, actor: AdminUser, user_id: UUID, action: str,
        to_state: UserAccessState, reason_code: str, note: str | None, notify: bool,
        notify_off_reason: str | None, case_id: UUID | None, request: Any, revoke: bool,
    ) -> UserAccessEvent:
        reason_code, note, notify_off_reason = _clean_inputs(
            reason_code, note, notify, notify_off_reason
        )
        try:
            user = _locked_user(db, user_id)
            _check_from(user, action)
            event = cls._apply(
                db, actor=actor, user=user, action=action, to_state=to_state,
                reason_code=reason_code, note=note, notify=notify,
                notify_off_reason=notify_off_reason, case_id=case_id, request=request,
                revoke=revoke,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        enqueue_anchor_freeze_sync(user.id)
        enqueue_card_freeze_sync(user.id)
        enqueue_business_freeze_sync(user.id)
        if notify:
            notify_access_change(user, to_state)
        return event

    # ----- immediate actions ------------------------------------------------
    @classmethod
    def restrict(
        cls, db: Session, *, actor: AdminUser, user_id: UUID, reason_code: str,
        note: str | None = None, notify: bool = True, notify_off_reason: str | None = None,
        case_id: UUID | None = None, request: Any = None,
    ) -> UserAccessEvent:
        """Money out blocked, sign-in and money in kept. Immediate."""
        return cls._immediate(
            db, actor=actor, user_id=user_id, action="restrict", to_state=_R,
            reason_code=reason_code, note=note, notify=notify,
            notify_off_reason=notify_off_reason, case_id=case_id, request=request, revoke=False,
        )

    @classmethod
    def suspend(
        cls, db: Session, *, actor: AdminUser, user_id: UUID, reason_code: str,
        note: str | None = None, notify: bool = True, notify_off_reason: str | None = None,
        case_id: UUID | None = None, request: Any = None,
    ) -> UserAccessEvent:
        """No sign-in, every session revoked now, money out blocked. Immediate.
        The caller must also ``await token_store.revoke_all`` after this returns."""
        return cls._immediate(
            db, actor=actor, user_id=user_id, action="suspend", to_state=_S,
            reason_code=reason_code, note=note, notify=notify,
            notify_off_reason=notify_off_reason, case_id=case_id, request=request, revoke=True,
        )

    @classmethod
    def reactivate(
        cls, db: Session, *, actor: AdminUser, user_id: UUID, note: str | None = None,
        notify: bool = True, notify_off_reason: str | None = None, request: Any = None,
    ) -> UserAccessEvent:
        """Direct lift, only for a state set for a non-AML reason. An AML-class
        reason raises ``REACTIVATION_NEEDS_APPROVAL``: use ``request_reactivation``."""
        note = _clean_note(note, required=True)
        notify_off_reason = _clean_notify(notify, notify_off_reason)
        try:
            user = _locked_user(db, user_id)
            _check_from(user, "reactivate")
            if cls.needs_approval_to_lift(db, user):
                raise UserAccessError(
                    "REACTIVATION_NEEDS_APPROVAL", 409,
                    "A second admin must approve lifting this. Send it for approval.",
                )
            event = cls._apply(
                db, actor=actor, user=user, action="reactivate", to_state=_A,
                reason_code=user.access_reason_code, note=note, notify=notify,
                notify_off_reason=notify_off_reason, request=request,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        enqueue_anchor_freeze_sync(user.id)
        enqueue_card_freeze_sync(user.id)
        enqueue_business_freeze_sync(user.id)
        if notify:
            notify_access_change(user, _A)
        return event

    @staticmethod
    def needs_approval_to_lift(db: Session, user: User) -> bool:
        """Sticky over the whole stretch since the user was last active: if ANY
        change in that stretch used an AML-class reason, lifting needs a second
        admin, whatever the current reason. Stops a one-person lift by
        re-suspending an AML-restricted user with ``customer_request``."""
        if user.access_reason_code not in DIRECT_LIFT_REASONS:
            return True
        last_active = (
            db.query(func.max(UserAccessEvent.created_at))
            .filter(UserAccessEvent.user_id == user.id, UserAccessEvent.to_state == _A)
            .scalar()
        )
        q = db.query(UserAccessEvent.reason_code).filter(
            UserAccessEvent.user_id == user.id,
            UserAccessEvent.to_state != _A,
            UserAccessEvent.reason_code.notin_(DIRECT_LIFT_REASONS),
        )
        if last_active is not None:
            q = q.filter(UserAccessEvent.created_at > last_active)
        return q.first() is not None

    @classmethod
    def revoke_sessions(
        cls, db: Session, *, actor: AdminUser, user_id: UUID, reason: str, request: Any = None,
    ) -> None:
        """Sign the user out everywhere without changing their state. The caller
        must also ``await token_store.revoke_all`` after this returns."""
        reason = (reason or "").strip()
        if len(reason) < 3:
            raise UserAccessError("REASON_REQUIRED", 422, "A reason of at least 3 characters is required.")
        try:
            user = _locked_user(db, user_id)
            now = datetime.now(UTC)
            user.tokens_revoked_at = now
            delete_biometric_key(db, user.id)
            AdminAuditService.record(
                db, actor=actor, action="user.revoke_sessions", target_type="user",
                target_id=str(user.id), after={"sessions_revoked": True}, reason=reason,
                request=request,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise

    # ----- approval actions -------------------------------------------------
    @staticmethod
    def request_change(
        db: Session, *, actor: AdminUser, user_id: UUID, action: str, note: str | None,
        notify: bool, notify_off_reason: str | None, reason: str, request: Any = None,
        close_reason: str | None = None,
    ) -> AdminApproval:
        """Open a ``user.reactivate`` or ``user.close`` approval. The payload
        freezes the state being lifted, so a change in between makes it stale."""
        from app.services.admin_approval_service import AdminApprovalService  # noqa: PLC0415

        user = db.get(User, user_id)
        if user is None:
            raise UserAccessError("USER_NOT_FOUND", 404, "User not found")
        payload = {
            "user_id": str(user.id),
            "from_state": user.access_state.value,
            "reason_code": user.access_reason_code,
            "changed_at": user.access_changed_at.isoformat() if user.access_changed_at else None,
            "note": note,
            "notify": bool(notify),
            "notify_off_reason": notify_off_reason,
        }
        if action == "close":
            # Why the account is being closed, recorded on the event and in the
            # audit log (not the reason the account was held, if it was).
            payload["close_reason"] = close_reason
        return AdminApprovalService.request(
            db, actor=actor, action_type=f"user.{action}", payload=payload, reason=reason,
            request=request,
        )

    @staticmethod
    def validate_payload(db: Session, payload: dict, action: str) -> dict:
        allowed = {"user_id", "from_state", "reason_code", "changed_at", "note", "notify",
                   "notify_off_reason"}
        if action == "close":
            allowed.add("close_reason")
        extra = set(payload) - allowed
        if extra:
            raise UserAccessError("APPROVAL_PAYLOAD_INVALID", 422, "Unexpected fields.",
                                  {"fields": sorted(extra)})
        try:
            user = db.get(User, UUID(str(payload.get("user_id"))))
        except (TypeError, ValueError):
            user = None
        if user is None:
            raise UserAccessError("USER_NOT_FOUND", 404, "User not found")
        _check_from(user, action)
        notify = bool(payload.get("notify", True))
        note = _clean_note(payload.get("note"), required=True)
        off = _clean_notify(notify, payload.get("notify_off_reason"))
        extra_fields: dict = {}
        if action == "close":
            close_reason = payload.get("close_reason")
            if close_reason not in ACCESS_REASON_CODES:
                raise UserAccessError(
                    "INVALID_REASON_CODE", 422, "Choose a reason from the list.",
                    {"allowed": list(ACCESS_REASON_CODES)},
                )
            extra_fields["close_reason"] = close_reason
        return {
            "user_id": str(user.id),
            "from_state": user.access_state.value,
            "reason_code": user.access_reason_code,
            "changed_at": user.access_changed_at.isoformat() if user.access_changed_at else None,
            "note": note,
            "notify": notify,
            "notify_off_reason": off,
            **extra_fields,
        }

    @classmethod
    def execute_approved(
        cls, db: Session, *, approval: AdminApproval, approver: AdminUser, action: str,
        request: Any = None, after_commit: list | None = None,
    ) -> None:
        """Run an approved ``user.reactivate`` or ``user.close`` inside the
        approval's transaction. Refuses a stale request (the state changed
        since it was asked)."""
        p = approval.payload
        user = _locked_user(db, UUID(p["user_id"]))
        changed_at = user.access_changed_at.isoformat() if user.access_changed_at else None
        if (
            user.access_state.value != p["from_state"]
            or user.access_reason_code != p["reason_code"]
            or changed_at != p["changed_at"]
        ):
            raise UserAccessError(
                "APPROVAL_STALE", 409, "The user's access changed since the request. Ask again."
            )
        _check_from(user, action)
        to_state = _A if action == "reactivate" else _C
        cls._apply(
            db, actor=approver, user=user, action=action, to_state=to_state,
            reason_code=(
                p["close_reason"] if action == "close" else p["reason_code"] or "customer_request"
            ),
            note=p.get("note"),
            notify=bool(p["notify"]), notify_off_reason=p.get("notify_off_reason"),
            approval_id=approval.id, request=request, revoke=(to_state is _C),
        )
        if after_commit is not None:
            uid = user.id
            after_commit.append(lambda: enqueue_anchor_freeze_sync(uid))
            after_commit.append(lambda: enqueue_card_freeze_sync(uid))
            after_commit.append(lambda: enqueue_business_freeze_sync(uid))
            if p["notify"]:
                after_commit.append(lambda: notify_access_change(user, to_state))
