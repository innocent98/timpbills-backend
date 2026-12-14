"""Delivers approved broadcasts in small batches (spec section 6).

Each batch is two short transactions around the network calls:

1. claim: lock the broadcast, take pending recipients, re-check each one, write
   the inbox entry and mark the row ``sending``;
2. record: after the pushes, mark ``sent`` / ``failed``.

So the inbox entry is written exactly once and a push is sent at most once. A
crash between the two leaves rows ``sending``; they are later counted as failed,
never sent again.
"""

import asyncio
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from google.auth.exceptions import GoogleAuthError
from sqlalchemy import case, func, insert, literal, or_, select, text
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.broadcast import Broadcast, BroadcastRecipient
from app.db.models.inbox_notification import InboxNotification
from app.db.models.notification_preference import NotificationPreference
from app.db.models.push_token import PushToken
from app.db.models.user import User
from app.integrations.push.base import BasePushClient
from app.integrations.push.fcm import DeadFCMToken, PushTemporaryFailure
from app.services import broadcast_audience as audience
from app.services.admin_audit_service import AdminAuditService
from app.services.broadcast_rules import in_promotion_window

BATCH_SIZE = 100
CONCURRENT_SENDS = 20
# A batch this large with nothing accepted means FCM, not the devices (C7).
OUTAGE_THRESHOLD = 5
# Outage retries per person, one a minute. Then the row is marked failed.
MAX_ATTEMPTS = 10
STALE_AFTER = timedelta(minutes=10)
# One claim at a time across workers, so the weekly cap cannot be overshot.
_PROMOTION_LOCK_KEY = 7_201_214_001
# Only FCM's own UNREGISTERED means the registration is gone (C6). A bare
# NOT_FOUND is also what a wrong FCM project id returns, for every token.
_GONE = re.compile(r"fcm \d{3} UNREGISTERED\b")

_MORE, _DONE, _BLOCKED = "more", "done", "blocked"


def _never_delivered(exc: Exception) -> bool:
    """True only when the message certainly did not reach the device, so sending
    it again cannot show it twice (C5). A read or write timeout may have."""
    if isinstance(exc, PushTemporaryFailure):
        # No cause means FCM answered with a 5xx.
        return exc.__cause__ is None or isinstance(exc.__cause__, httpx.ConnectError)
    # RuntimeError: FCM answered and refused. The rest failed before sending.
    return isinstance(
        exc,
        (
            RuntimeError,
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
            GoogleAuthError,
        ),
    )


def push_data(broadcast: Broadcast) -> dict[str, str]:
    data = {"event": broadcast.type, "reference": str(broadcast.id)}
    if broadcast.destination:
        data["destination"] = broadcast.destination
    return data


def inbox_row(broadcast: Broadcast, user_id: UUID) -> InboxNotification:
    return InboxNotification(
        user_id=user_id,
        event=broadcast.type,
        title=broadcast.title,
        body=broadcast.body,
        reference=str(broadcast.id),
        destination=broadcast.destination,
    )


class BroadcastSender:
    def __init__(
        self,
        db: Session,
        push: BasePushClient,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        batch_size: int = BATCH_SIZE,
    ) -> None:
        self._db = db
        self._push = push
        self._clock = clock
        self._batch_size = batch_size

    async def run(self, *, deadline_seconds: float = 50) -> int:
        """Send what is due, for at most about ``deadline_seconds``. Returns the
        number of recipients handled. The next beat tick carries on."""
        stop_at = time.monotonic() + deadline_seconds
        handled = 0
        for broadcast_id in self._due():
            state = _MORE
            while state == _MORE and time.monotonic() < stop_at:
                state, count = await self._batch(broadcast_id)
                handled += count
        return handled

    def _due(self) -> list[UUID]:
        now = self._clock()
        rows = (
            self._db.query(Broadcast.id, Broadcast.type, Broadcast.status)
            .filter(
                or_(
                    Broadcast.status == "sending",
                    (Broadcast.status == "scheduled")
                    & or_(Broadcast.scheduled_at.is_(None), Broadcast.scheduled_at <= now),
                )
            )
            .order_by(func.coalesce(Broadcast.scheduled_at, Broadcast.approved_at), Broadcast.id)
            .all()
        )
        self._db.commit()
        due = []
        for broadcast_id, type_, status in rows:
            if type_ == "promotion" and not in_promotion_window(now):
                continue
            if status == "scheduled":
                self._start(broadcast_id)
            due.append(broadcast_id)
        return due

    def _locked(self, broadcast_id: UUID) -> Broadcast:
        return (
            self._db.query(Broadcast)
            .filter(Broadcast.id == broadcast_id)
            .with_for_update()
            .populate_existing()
            .one()
        )

    def _start(self, broadcast_id: UUID) -> None:
        """Freeze the audience. Users who join later do not receive it."""
        try:
            broadcast = self._locked(broadcast_id)
            if broadcast.status != "scheduled":
                self._db.commit()
                return
            filters = list(audience.eligible())
            if broadcast.type == "promotion":
                filters.append(audience.opted_in_to_promotions())
            self._db.execute(
                insert(BroadcastRecipient).from_select(
                    ["broadcast_id", "user_id", "status"],
                    select(
                        literal(broadcast.id, BroadcastRecipient.broadcast_id.type),
                        User.id,
                        literal("pending"),
                    ).where(*filters),
                    include_defaults=False,
                )
            )
            broadcast.status = "sending"
            broadcast.started_at = self._clock()
            AdminAuditService.record(
                self._db,
                actor=None,
                action="broadcast.send_started",
                target_type="broadcast",
                target_id=str(broadcast.id),
            )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise

    async def _batch(self, broadcast_id: UUID) -> tuple[str, int]:
        try:
            state, jobs, count = self._claim(broadcast_id)
        except Exception:
            self._db.rollback()
            raise
        if not jobs:
            return state, count
        outcomes = await self._send(jobs)
        return self._record(broadcast_id, jobs, outcomes), count

    def _claim(self, broadcast_id: UUID) -> tuple[str, list[dict], int]:
        now = self._clock()
        db = self._db
        broadcast = self._locked(broadcast_id)
        if broadcast.status != "sending" or (
            broadcast.type == "promotion" and not in_promotion_window(now)
        ):
            db.commit()
            return _BLOCKED, [], 0
        if broadcast.type == "promotion" and db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _PROMOTION_LOCK_KEY})
        db.query(BroadcastRecipient).filter(
            BroadcastRecipient.broadcast_id == broadcast_id,
            BroadcastRecipient.status == "sending",
            BroadcastRecipient.claimed_at < now - STALE_AFTER,
        ).update({"status": "failed"}, synchronize_session=False)
        rows = (
            db.query(BroadcastRecipient)
            .filter(
                BroadcastRecipient.broadcast_id == broadcast_id,
                BroadcastRecipient.status == "pending",
            )
            .order_by(BroadcastRecipient.user_id)
            .limit(self._batch_size)
            .with_for_update(skip_locked=True)
            .populate_existing()
            .all()
        )
        if not rows:
            return self._finish(broadcast, now), [], 0

        ids = [row.user_id for row in rows]
        users = {u.id: u for u in db.query(User).filter(User.id.in_(ids)).populate_existing()}
        prefs = {
            p.user_id: p
            for p in db.query(NotificationPreference)
            .filter(NotificationPreference.user_id.in_(ids))
            .populate_existing()
        }
        tokens: dict[UUID, list[str]] = {}
        for user_id, token in db.query(PushToken.user_id, PushToken.fcm_token).filter(
            PushToken.user_id.in_(ids)
        ):
            tokens.setdefault(user_id, []).append(token)
        capped: set[UUID] = set()
        if broadcast.type == "promotion":
            query = audience.at_weekly_limit(now, excluding=broadcast_id).where(
                BroadcastRecipient.user_id.in_(ids)
            )
            capped = set(db.execute(query).scalars())

        jobs = []
        for row in rows:
            pref = prefs.get(row.user_id)
            promotion = broadcast.type == "promotion"
            if not audience.is_eligible(users.get(row.user_id)) or (
                promotion and not (pref is not None and pref.promotions)
            ):
                row.status = "skipped"
                continue
            # A row put back after an outage already has its inbox entry.
            if row.claimed_at is None:
                if row.user_id in capped:
                    row.status = "skipped_limit"
                    continue
                db.add(inbox_row(broadcast, row.user_id))
                row.claimed_at = now
            if not promotion and pref is not None and not pref.announcements:
                row.status = "push_off"
            elif not tokens.get(row.user_id):
                row.status = "no_device"
            else:
                row.status = "sending"
                jobs.append(
                    {
                        "user_id": row.user_id,
                        "tokens": tokens[row.user_id],
                        "title": broadcast.title,
                        "body": broadcast.body,
                        "data": push_data(broadcast),
                    }
                )
        db.commit()
        return _MORE, jobs, len(rows)

    def _finish(self, broadcast: Broadcast, now: datetime) -> str:
        in_flight = (
            self._db.query(func.count())
            .select_from(BroadcastRecipient)
            .filter(
                BroadcastRecipient.broadcast_id == broadcast.id,
                BroadcastRecipient.status == "sending",
            )
            .scalar()
        )
        if not in_flight:
            broadcast.status = "sent"
            broadcast.completed_at = now
            AdminAuditService.record(
                self._db,
                actor=None,
                action="broadcast.sent",
                target_type="broadcast",
                target_id=str(broadcast.id),
            )
        self._db.commit()
        return _DONE

    async def _send(self, jobs: list[dict]) -> list[dict]:
        limit = asyncio.Semaphore(CONCURRENT_SENDS)

        async def one(job: dict) -> dict:
            outcome = {"ok": 0, "gone": [], "unsure": False}
            for token in job["tokens"]:
                async with limit:
                    try:
                        await self._push.send(
                            user_id=str(job["user_id"]),
                            fcm_token=token,
                            title=job["title"],
                            body=job["body"],
                            data=job["data"],
                        )
                        outcome["ok"] += 1
                    except DeadFCMToken as exc:
                        if _GONE.match(str(exc)):
                            outcome["gone"].append(token)
                        else:
                            log.warning("broadcast: push refused user=%s", job["user_id"])
                    except Exception as exc:  # noqa: BLE001 - one device never stops the batch
                        outcome["unsure"] |= not _never_delivered(exc)
                        log.warning(
                            "broadcast: push failed user=%s err=%s",
                            job["user_id"],
                            type(exc).__name__,
                        )
            return outcome

        return await asyncio.gather(*(one(job) for job in jobs))

    def _record(self, broadcast_id: UUID, jobs: list[dict], outcomes: list[dict]) -> str:
        outage = len(jobs) >= OUTAGE_THRESHOLD and not any(o["ok"] or o["gone"] for o in outcomes)
        results: dict[str, list[UUID]] = {}
        for job, outcome in zip(jobs, outcomes, strict=True):
            if outcome["ok"]:
                status = "sent"
            elif outage and not outcome["unsure"]:
                status = "retry"
            else:
                status = "failed"
            results.setdefault(status, []).append(job["user_id"])
        retry = results.pop("retry", [])
        rows = self._db.query(BroadcastRecipient).filter(
            BroadcastRecipient.broadcast_id == broadcast_id
        )
        try:
            # Broadcast first, then its rows: the same lock order as cancel.
            cancelled = self._locked(broadcast_id).status == "cancelled"
            for status, user_ids in results.items():
                rows.filter(BroadcastRecipient.user_id.in_(user_ids)).update(
                    {"status": status}, synchronize_session=False
                )
            if retry:
                again = case(
                    (BroadcastRecipient.attempts + 1 >= MAX_ATTEMPTS, "failed"), else_="pending"
                )
                rows.filter(BroadcastRecipient.user_id.in_(retry)).update(
                    {
                        "status": "skipped" if cancelled else again,
                        "attempts": BroadcastRecipient.attempts + 1,
                    },
                    synchronize_session=False,
                )
            gone = [token for o in outcomes for token in o["gone"]]
            if gone:
                self._db.query(PushToken).filter(PushToken.fcm_token.in_(gone)).delete(
                    synchronize_session=False
                )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        if retry:
            log.error(
                "broadcast: nothing accepted by FCM, will retry broadcast=%s batch=%s",
                broadcast_id,
                len(retry),
            )
            return _BLOCKED
        return _MORE
