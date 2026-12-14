"""Compose, preview, test and cancel broadcasts (spec 2026-12-14).

Submitting and approving live in ``admin_approval_actions`` (``broadcast.send``);
delivering lives in ``broadcast_sender``.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminUser
from app.db.models.broadcast import Broadcast, BroadcastRecipient
from app.db.models.push_token import PushToken
from app.db.models.user import User
from app.integrations.push.base import BasePushClient
from app.integrations.push.fcm import DeadFCMToken
from app.services import broadcast_audience as audience
from app.services import broadcast_rules as rules
from app.services.admin_approval_service import AdminApprovalError, AdminApprovalService
from app.services.admin_audit_service import AdminAuditService
from app.services.broadcast_rules import BroadcastError
from app.services.broadcast_sender import inbox_row, push_data

STATUSES = ("draft", "pending_approval", "scheduled", "sending", "sent", "cancelled")
_NOT_SENT_YET = ("draft", "pending_approval", "scheduled")
_CANCELLABLE = (*_NOT_SENT_YET, "sending")
_EDITABLE = ("type", "title", "body", "destination", "scheduled_at")
_COUNT_KEYS = (
    "sent",
    "failed",
    "no_device",
    "push_off",
    "skipped_limit",
    "skipped",
    "pending",
)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return _aware(value).isoformat() if value else None


def locked(db: Session, broadcast_id: UUID) -> Broadcast:
    broadcast = (
        db.query(Broadcast)
        .filter(Broadcast.id == broadcast_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if broadcast is None:
        raise BroadcastError("BROADCAST_NOT_FOUND", 404, "Broadcast not found.")
    return broadcast


def frozen_payload(broadcast: Broadcast) -> dict:
    """What the approver approves: exactly what goes out."""
    return {
        "broadcast_id": str(broadcast.id),
        "type": broadcast.type,
        "title": broadcast.title,
        "body": broadcast.body,
        "destination": broadcast.destination,
        "scheduled_at": _iso(broadcast.scheduled_at),
    }


def _clean(fields: dict, *, now: datetime) -> dict:
    if fields["type"] not in rules.TYPES:
        raise BroadcastError("BROADCAST_COPY_INVALID", 422, "Unknown type.", {"field": "type"})
    title, body = rules.clean_copy(fields["title"], fields["body"])
    return {
        "type": fields["type"],
        "title": title,
        "body": body,
        "destination": rules.clean_destination(fields.get("destination")),
        "scheduled_at": rules.clean_schedule(fields.get("scheduled_at"), fields["type"], now),
    }


class BroadcastService:
    def __init__(self, db: Session) -> None:
        self._db = db

    # ----- write -----------------------------------------------------------
    def create(
        self, *, actor: AdminUser, fields: dict, request: Any = None, now: datetime | None = None
    ) -> Broadcast:
        clean = _clean(fields, now=now or datetime.now(UTC))
        broadcast = Broadcast(**clean, status="draft", created_by=actor.id)
        self._db.add(broadcast)
        self._db.flush()
        self._audit(actor, "broadcast.created", broadcast, request, after=_content(broadcast))
        self._db.commit()
        return broadcast

    def update(
        self,
        *,
        actor: AdminUser,
        broadcast_id: UUID,
        changes: dict,
        request: Any = None,
        now: datetime | None = None,
    ) -> Broadcast:
        broadcast = locked(self._db, broadcast_id)
        if broadcast.status != "draft":
            raise BroadcastError(
                "BROADCAST_NOT_DRAFT",
                409,
                "Only a draft can be changed. Cancel it and start again.",
            )
        before = _content(broadcast)
        fields = {name: getattr(broadcast, name) for name in _EDITABLE}
        fields["scheduled_at"] = _aware(fields["scheduled_at"])
        fields.update({k: v for k, v in changes.items() if k in _EDITABLE})
        for name, value in _clean(fields, now=now or datetime.now(UTC)).items():
            setattr(broadcast, name, value)
        # What was tested is no longer what would be sent.
        broadcast.test_sent_at = None
        self._audit(
            actor,
            "broadcast.updated",
            broadcast,
            request,
            before=before,
            after=_content(broadcast),
        )
        self._db.commit()
        return broadcast

    def cancel(
        self, *, actor: AdminUser, broadcast_id: UUID, reason: str, request: Any = None
    ) -> Broadcast:
        """Stop a broadcast that has not finished. Delivered messages stay."""
        reason = (reason or "").strip()
        if len(reason) < rules.REASON_MIN:
            raise BroadcastError("REASON_REQUIRED", 422, "Say why, in at least 3 characters.")
        broadcast = locked(self._db, broadcast_id)
        # A waiting request is closed first, so nobody can approve a cancelled
        # message. Approval then broadcast is the lock order everywhere, so let
        # go of the row, reject, and look again (it may have been resubmitted).
        for _ in range(3):
            if broadcast.status != "pending_approval" or not broadcast.approval_id:
                break
            approval_id = broadcast.approval_id
            self._db.commit()
            try:
                AdminApprovalService.reject(
                    self._db,
                    actor=actor,
                    approval_id=approval_id,
                    reason=reason,
                    request=request,
                )
            except AdminApprovalError as exc:
                if exc.code != "APPROVAL_NOT_PENDING":
                    raise
            broadcast = locked(self._db, broadcast_id)
        if broadcast.status not in _CANCELLABLE:
            raise _not_cancellable(broadcast)
        before = {"status": broadcast.status}
        broadcast.status = "cancelled"
        broadcast.cancelled_at = datetime.now(UTC)
        broadcast.cancelled_by = actor.id
        broadcast.cancel_reason = reason[:500]
        # Nothing is left waiting. A batch already in flight records its own result.
        self._db.query(BroadcastRecipient).filter(
            BroadcastRecipient.broadcast_id == broadcast_id,
            BroadcastRecipient.status.in_(("pending", "sending")),
        ).update({"status": "skipped"}, synchronize_session=False)
        self._audit(
            actor,
            "broadcast.cancelled",
            broadcast,
            request,
            before=before,
            after={"status": "cancelled"},
            reason=reason,
        )
        self._db.commit()
        return broadcast

    async def send_test(
        self, *, actor: AdminUser, broadcast_id: UUID, push: BasePushClient, request: Any = None
    ) -> dict:
        """Send it to the app account that uses the admin's own verified email."""
        broadcast = self.get(broadcast_id)
        if broadcast.status not in _NOT_SENT_YET:
            raise BroadcastError(
                "BROADCAST_NOT_DRAFT", 409, "Test a broadcast before it starts sending."
            )
        user = (
            self._db.query(User)
            .filter(
                func.lower(User.email) == actor.email.lower(),
                User.email_verified.is_(True),
                *audience.eligible(),
            )
            .first()
        )
        if user is None:
            raise BroadcastError(
                "BROADCAST_NO_TEST_ACCOUNT",
                409,
                "No app account with a verified email matches your admin email. "
                "Sign up in the app with that email and verify it, then try again.",
            )
        tokens = [
            token
            for (token,) in self._db.query(PushToken.fcm_token).filter(PushToken.user_id == user.id)
        ]
        row = inbox_row(broadcast, user.id)
        message = {"title": broadcast.title, "body": broadcast.body, "data": push_data(broadcast)}
        self._db.add(row)
        self._db.commit()
        delivered = 0
        for token in tokens:
            try:
                await push.send(user_id=str(user.id), fcm_token=token, **message)
                delivered += 1
            except DeadFCMToken:
                log.info("broadcast test: device not registered admin=%s", actor.id)
            except Exception as exc:  # noqa: BLE001
                log.warning("broadcast test: push failed err=%s", type(exc).__name__)
        broadcast = locked(self._db, broadcast_id)
        broadcast.test_sent_at = datetime.now(UTC)
        self._audit(
            actor,
            "broadcast.tested",
            broadcast,
            request,
            after={"devices": len(tokens), "delivered": delivered},
        )
        self._db.commit()
        return {"devices": len(tokens), "delivered": delivered}

    # ----- read ------------------------------------------------------------
    def get(self, broadcast_id: UUID) -> Broadcast:
        broadcast = self._db.get(Broadcast, broadcast_id)
        if broadcast is None:
            raise BroadcastError("BROADCAST_NOT_FOUND", 404, "Broadcast not found.")
        return broadcast

    def list_page(self, *, status: str | None, limit: int, offset: int) -> tuple[list[Broadcast], int]:
        query = self._db.query(Broadcast)
        if status:
            query = query.filter(Broadcast.status == status)
        total = query.count()
        rows = (
            query.order_by(Broadcast.created_at.desc(), Broadcast.id)
            .offset(offset)
            .limit(limit)
            .all()
        )
        return rows, total

    def serialize_many(
        self, broadcasts: list[Broadcast], viewer: AdminUser, *, with_reach: bool = False
    ) -> list[dict]:
        if not broadcasts:
            return []
        ids = [b.id for b in broadcasts]
        counts: dict[UUID, dict[str, int]] = {
            i: {"recipients": 0, **dict.fromkeys(_COUNT_KEYS, 0)} for i in ids
        }
        grouped = (
            self._db.query(BroadcastRecipient.broadcast_id, BroadcastRecipient.status, func.count())
            .filter(BroadcastRecipient.broadcast_id.in_(ids))
            .group_by(BroadcastRecipient.broadcast_id, BroadcastRecipient.status)
        )
        for broadcast_id, status, number in grouped:
            # A row mid-send is still "pending" to the reader.
            counts[broadcast_id]["pending" if status == "sending" else status] += number
            counts[broadcast_id]["recipients"] += number
        admin_ids = {
            i for b in broadcasts for i in (b.created_by, b.approved_by, b.cancelled_by) if i
        }
        people = {
            a.id: {"id": str(a.id), "email": a.email, "full_name": a.full_name}
            for a in self._db.query(AdminUser).filter(AdminUser.id.in_(admin_ids))
        }
        approval_ids = [b.approval_id for b in broadcasts if b.approval_id]
        approvals = (
            {
                a.id: AdminApprovalService.serialize(self._db, a, viewer)
                for a in self._db.query(AdminApproval).filter(AdminApproval.id.in_(approval_ids))
            }
            if approval_ids
            else {}
        )
        now = datetime.now(UTC)
        return [
            {
                "id": str(b.id),
                "type": b.type,
                "title": b.title,
                "body": b.body,
                "destination": b.destination,
                "status": b.status,
                "scheduled_at": _iso(b.scheduled_at),
                "created_at": _iso(b.created_at),
                "created_by": people.get(b.created_by),
                "approved_by": people.get(b.approved_by),
                "approved_at": _iso(b.approved_at),
                "test_sent_at": _iso(b.test_sent_at),
                "started_at": _iso(b.started_at),
                "completed_at": _iso(b.completed_at),
                "cancelled_at": _iso(b.cancelled_at),
                "cancelled_by": people.get(b.cancelled_by),
                "cancel_reason": b.cancel_reason,
                "counts": counts[b.id],
                "approval": approvals.get(b.approval_id),
                "reach": (
                    audience.reach(self._db, b.type, now=now)
                    if with_reach and b.status in _NOT_SENT_YET
                    else None
                ),
            }
            for b in broadcasts
        ]

    def _audit(
        self,
        actor: AdminUser,
        action: str,
        broadcast: Broadcast,
        request: Any,
        *,
        before: dict | None = None,
        after: dict | None = None,
        reason: str | None = None,
    ) -> None:
        AdminAuditService.record(
            self._db,
            actor=actor,
            action=action,
            target_type="broadcast",
            target_id=str(broadcast.id),
            before=before,
            after=after,
            reason=reason,
            request=request,
        )


def _content(broadcast: Broadcast) -> dict:
    content = frozen_payload(broadcast)
    content.pop("broadcast_id")
    return content


def _not_cancellable(broadcast: Broadcast) -> BroadcastError:
    return BroadcastError(
        "BROADCAST_NOT_CANCELLABLE", 409, f"This broadcast is already {broadcast.status}."
    )
