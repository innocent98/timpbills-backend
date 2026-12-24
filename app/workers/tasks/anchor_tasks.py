"""Anchor account opening tasks. Arguments are ids only, never PII."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, not_, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import User
from app.db.session import SessionLocal
from app.integrations.anchor.client import shutdown_http
from app.services.anchor_account_service import (
    BACKOFF_MINUTES,
    AnchorAccountNotFound,
    AnchorAccountService,
)
from app.workers.celery_app import celery_app

_MAX_ADVANCES = 6


async def open_anchor_account_impl(db: Session, user_id: UUID, client: Any) -> str:
    """Advance the user's Anchor account until its status stops changing
    (at most `_MAX_ADVANCES` calls). Returns the final status value."""
    svc = AnchorAccountService(db, client)
    previous = None
    acct = None
    for _ in range(_MAX_ADVANCES):
        acct = await svc.advance(user_id)
        if acct.status == previous:
            break
        previous = acct.status
    assert acct is not None
    return str(acct.status.value)


async def _open_then_close(db: Session, user_id: UUID, client: Any) -> str:
    """The shared httpx client is bound to one event loop, and every task run
    gets a fresh `asyncio.run` loop, so close it before the loop ends."""
    try:
        return await open_anchor_account_impl(db, user_id, client)
    finally:
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.anchor_tasks.open_anchor_account")
def open_anchor_account(user_id: str) -> str | None:
    from app.integrations.anchor.factory import select_anchor_client

    if not settings.ANCHOR_ENABLED:
        log.info("open_anchor_account: ANCHOR_ENABLED is off, skipping user_id=%s", user_id)
        return None
    db = SessionLocal()
    try:
        return asyncio.run(_open_then_close(db, UUID(user_id), select_anchor_client()))
    except AnchorAccountNotFound:
        log.warning("open_anchor_account: no anchor account row user_id=%s", user_id)
        return None
    finally:
        db.close()


async def migrate_wallet_impl(db: Session, client: Any, redis: Any, user_id: UUID) -> str:
    """Move one user's wallet to Anchor (L10). Returns the outcome value."""
    from app.services.wallet_migration_service import WalletMigrationService

    return (await WalletMigrationService(db, client, redis).migrate(user_id)).value


async def _migrate_then_close(user_id: UUID, client: Any) -> str:
    """Own Redis connection and DB session per run: the shared ones are bound
    to another loop. The shared httpx client is closed before the loop ends."""
    from redis.asyncio import Redis

    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    db = SessionLocal()
    try:
        return await migrate_wallet_impl(db, client, redis, user_id)
    finally:
        db.close()
        await redis.aclose()
        await shutdown_http()


MIGRATE_MAX_RETRIES = 12
MIGRATE_RETRY_COUNTDOWN = 300


@celery_app.task(
    bind=True,
    name="app.workers.tasks.anchor_tasks.migrate_wallet_to_anchor",
    max_retries=MIGRATE_MAX_RETRIES,
)
def migrate_wallet_to_anchor(self, user_id: str) -> str | None:
    """Queued when an Anchor account turns active. Safe to repeat (one
    migration row per user). A retryable outcome (work in flight, lock busy,
    open Anchor rows, Anchor unreachable) retries every 5 minutes up to 12
    times; the batch script is the backstop after that."""
    from app.integrations.anchor.factory import select_anchor_client
    from app.services.wallet_migration_service import RETRYABLE, MigrationOutcome

    if not settings.ANCHOR_ENABLED:
        log.info("migrate_wallet_to_anchor: ANCHOR_ENABLED is off, skipping")
        return None
    outcome = asyncio.run(_migrate_then_close(UUID(user_id), select_anchor_client()))
    if MigrationOutcome(outcome) in RETRYABLE:
        log.info("migrate_wallet_to_anchor: outcome=%s, retrying", outcome)
        raise self.retry(countdown=MIGRATE_RETRY_COUNTDOWN)
    log.info("migrate_wallet_to_anchor: outcome=%s", outcome)
    return outcome


_SWEEP_STATUSES = (
    AnchorAccountStatus.customer_pending,
    AnchorAccountStatus.kyc_pending,
    AnchorAccountStatus.kyc_error,
    AnchorAccountStatus.account_pending,
    AnchorAccountStatus.number_pending,
    AnchorAccountStatus.phone_reverify,
)
_SWEEP_MIN_AGE_SECONDS = 60
_SWEEP_LIMIT = 50


async def sweep_anchor_accounts_impl(
    db: Session,
    session_scope: Callable[[], AbstractContextManager[Session]],
    service_for: Callable[[Session], Any],
) -> int:
    """Advance stale in-flight rows (oldest first, max 50), one session each.

    Skips rows inside their backoff (`next_attempt_at`) or held by a lease.
    Returns the number of rows advanced."""
    now = datetime.now(UTC)
    rows = (
        db.query(AnchorAccount.user_id)
        .filter(
            or_(
                AnchorAccount.status.in_(_SWEEP_STATUSES),
                # Verified but the enqueue was lost: the BVN is stored, the
                # row never left awaiting_bvn.
                and_(
                    AnchorAccount.status == AnchorAccountStatus.awaiting_bvn,
                    AnchorAccount.user_id.in_(
                        select(User.id).where(User.bvn_ciphertext.isnot(None))
                    ),
                ),
            ),
            # A row parked at the phone screen by our own precheck (no Anchor
            # reason, BVN phone known) resolves itself; any other phone_reverify
            # row waits for the user and is left alone.
            or_(
                AnchorAccount.status != AnchorAccountStatus.phone_reverify,
                and_(
                    AnchorAccount.rejection_reason.is_(None),
                    AnchorAccount.bvn_phone_ciphertext.isnot(None),
                ),
            ),
            # Permanently stuck rows (backoff used up, needs ops) and rows of
            # closed or closing users are never advanced; left in, they sit at
            # the head of the oldest-first queue forever and starve live rows.
            not_(
                and_(
                    AnchorAccount.status == AnchorAccountStatus.kyc_error,
                    AnchorAccount.attempts > len(BACKOFF_MINUTES),
                )
            ),
            AnchorAccount.user_id.in_(
                select(User.id).where(User.deleted_at.is_(None), User.anonymized_at.is_(None))
            ),
            AnchorAccount.updated_at < now - timedelta(seconds=_SWEEP_MIN_AGE_SECONDS),
            or_(AnchorAccount.next_attempt_at.is_(None), AnchorAccount.next_attempt_at <= now),
            or_(AnchorAccount.lease_until.is_(None), AnchorAccount.lease_until <= now),
        )
        .order_by(AnchorAccount.updated_at.asc())
        .limit(_SWEEP_LIMIT)
        .all()
    )
    user_ids = [r[0] for r in rows]
    db.rollback()  # end the read transaction; the loop uses its own sessions
    advanced = 0
    for user_id in user_ids:
        try:
            with session_scope() as session:
                await service_for(session).advance(user_id)
            advanced += 1
        except Exception:
            log.exception("sweep_anchor_accounts: advance failed user_id=%s", user_id)
    return advanced


async def _sweep_then_close(
    db: Session,
    session_scope: Callable[[], AbstractContextManager[Session]],
    service_for: Callable[[Session], Any],
) -> int:
    try:
        return await sweep_anchor_accounts_impl(db, session_scope, service_for)
    finally:
        await shutdown_http()


@contextmanager
def _session_scope() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@celery_app.task(name="app.workers.tasks.anchor_tasks.sweep_anchor_accounts")
def sweep_anchor_accounts() -> int:
    from app.integrations.anchor.factory import select_anchor_client

    if not settings.ANCHOR_ENABLED:
        return 0
    client = select_anchor_client()
    with _session_scope() as db:
        advanced = asyncio.run(
            _sweep_then_close(db, _session_scope, lambda s: AnchorAccountService(s, client))
        )
    try:
        asyncio.run(_alert_number_pending_then_close())
    except Exception as exc:  # noqa: BLE001
        # An alert must never fail the sweep that opens accounts. Only the
        # type is kept: a Redis or DB error text can carry connection details.
        log.error("anchor_number_stuck: check failed err=%s", type(exc).__name__)
    return advanced


_NUMBER_SINCE_KEY = "anchor:number_pending_since:{row_id}"
_NUMBER_SINCE_TTL_SECONDS = 7 * 24 * 3600
_NUMBER_ALERT_KEY = "anchor:number_pending_alert:{row_id}"
_NUMBER_ALERT_TTL_SECONDS = 3600
_NUMBER_STUCK_AFTER = timedelta(hours=1)


async def alert_number_pending_impl(
    session_scope: Callable[[], AbstractContextManager[Session]],
    redis: Any,
    now: datetime | None = None,
) -> int:
    """Log ERROR ``anchor_number_stuck`` for an account that has waited over an
    hour for its account number, at most once an hour per account.

    Anchor can accept a deposit account and still not issue its number (live,
    2026-12-24: account ACTIVE, number list empty). The row then sits in
    ``number_pending`` with no error, so nothing else flags it. The row has no
    "entered number_pending" timestamp (``updated_at`` moves with every lease),
    so the first sighting is remembered in Redis. A Redis flush only restarts
    the hour. Logs the user id and minutes only: never the Anchor account id or
    number. Returns how many accounts alerted."""
    now = now or datetime.now(UTC)
    with session_scope() as db:
        rows = (
            db.query(AnchorAccount.id, AnchorAccount.user_id)
            .filter(
                AnchorAccount.status == AnchorAccountStatus.number_pending,
                AnchorAccount.deposit_account_id.isnot(None),
                AnchorAccount.user_id.in_(
                    select(User.id).where(User.deleted_at.is_(None), User.anonymized_at.is_(None))
                ),
            )
            .all()
        )
    alerted = 0
    for row_id, user_id in rows:
        since_key = _NUMBER_SINCE_KEY.format(row_id=row_id)
        await redis.set(since_key, now.isoformat(), nx=True, ex=_NUMBER_SINCE_TTL_SECONDS)
        raw = await redis.get(since_key)
        try:
            since = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            continue
        waited = now - since
        if waited < _NUMBER_STUCK_AFTER:
            continue
        alert_key = _NUMBER_ALERT_KEY.format(row_id=row_id)
        if await redis.set(alert_key, "1", nx=True, ex=_NUMBER_ALERT_TTL_SECONDS):
            minutes = int(waited.total_seconds() // 60)
            log.error("anchor_number_stuck user_id=%s waiting_minutes=%s", user_id, minutes)
            _email_number_stuck(user_id, minutes)
            alerted += 1
    return alerted


def _email_number_stuck(user_id: UUID, minutes: int) -> None:
    """Best-effort ops email for the same alert (sent only where OPS_ALERT_EMAIL
    is set). Ids and minutes only; a failure here never stops the alert."""
    try:
        from app.workers.tasks.ops_tasks import send_ops_email

        send_ops_email.delay(
            subject="[Timpbills ops] Anchor account number not issued",
            body=(
                "An Anchor account has been waiting for its account number.\n\n"
                f"user_id: {user_id}\n"
                f"waiting_minutes: {minutes}\n\n"
                "Anchor accepted the deposit account but has not issued its number. "
                "Nothing to reset on our side: ask Anchor to issue it. This repeats "
                "once an hour until the number arrives."
            ),
        )
    except Exception as exc:  # noqa: BLE001 - the alert must never fail the sweep
        log.warning("anchor_number_stuck: ops email not queued err=%s", type(exc).__name__)


async def _alert_number_pending_then_close() -> None:
    from redis.asyncio import Redis

    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        await alert_number_pending_impl(_session_scope, redis)
    finally:
        await redis.aclose()


_REPLAY_MIN_AGE_SECONDS = 60
_REPLAY_LIMIT = 50


async def replay_anchor_events_impl(
    session_scope: Callable[[], AbstractContextManager[Session]],
) -> int:
    """Re-run stored, unprocessed money events (oldest first, max 50), each in
    its own session, from the stored scrubbed ``raw`` (the transfer id survives
    scrubbing). Returns the number of rows that became processed."""
    from app.api.v1.endpoints.webhooks import ANCHOR_MAX_ATTEMPTS, _anchor_dispatch
    from app.db.models.webhook_event import WebhookEvent
    from app.services.anchor_events import ANCHOR_MONEY_EVENT_TYPES, anchor_credit_source

    cutoff = datetime.now(UTC) - timedelta(seconds=_REPLAY_MIN_AGE_SECONDS)
    with session_scope() as db:
        ids = [
            r[0]
            for r in db.query(WebhookEvent.id)
            .filter(
                WebhookEvent.provider == "anchor",
                WebhookEvent.processed.is_(False),
                WebhookEvent.event_type.in_(ANCHOR_MONEY_EVENT_TYPES),
                WebhookEvent.created_at < cutoff,
                WebhookEvent.attempts < ANCHOR_MAX_ATTEMPTS,
            )
            .order_by(WebhookEvent.created_at.asc())
            .limit(_REPLAY_LIMIT)
            .all()
        ]
    done = 0
    for event_id in ids:
        try:
            with session_scope() as db:
                we = db.get(WebhookEvent, event_id)
                if we is None or we.processed:
                    continue
                token = anchor_credit_source.set("replay")
                try:
                    await _anchor_dispatch(db, we, str(we.event_type), dict(we.raw))
                finally:
                    anchor_credit_source.reset(token)
                db.refresh(we)
                if we.processed:
                    done += 1
        except Exception:
            log.exception("replay_anchor_events: failed event_id=%s", event_id)
    return done


async def _replay_then_close(
    session_scope: Callable[[], AbstractContextManager[Session]],
) -> int:
    try:
        return await replay_anchor_events_impl(session_scope)
    finally:
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.anchor_tasks.replay_anchor_events")
def replay_anchor_events() -> int:
    if not settings.ANCHOR_ENABLED:
        return 0
    return asyncio.run(_replay_then_close(_session_scope))


_RECONCILE_LIMIT = 100


async def reconcile_anchor_balances_impl(
    session_scope: Callable[[], AbstractContextManager[Session]],
    client: Any,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, int]:
    """Reconcile up to 100 active Anchor accounts of any wallet provider (never
    reconciled first, then oldest), each in its own session; one Anchor failure skips that
    account, never the batch. Then the Master float check. Returns counts."""
    from app.integrations.anchor.errors import AnchorError
    from app.services.anchor_reconcile_service import AnchorReconcileService

    # The hourly alert window is "first 5 minutes": decide it from the task's
    # START time and run the check first, so a slow account loop cannot push it
    # past minute 5 and lose that hour's alert.
    started = now()
    try:
        with session_scope() as db:
            await AnchorReconcileService(db, client, now=lambda: started).check_master_float()
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "reconcile_anchor_balances: master float check failed err=%s", type(exc).__name__
        )
    with session_scope() as db:
        ids = [
            r[0]
            for r in db.query(AnchorAccount.id)
            .filter(
                AnchorAccount.status == AnchorAccountStatus.active,
                AnchorAccount.deposit_account_id.isnot(None),
            )
            .order_by(AnchorAccount.reconciled_at.asc().nulls_first())
            .limit(_RECONCILE_LIMIT)
            .all()
        ]
    counts: dict[str, int] = {"failed": 0}
    for account_id in ids:
        try:
            with session_scope() as db:
                outcome = await AnchorReconcileService(db, client, now=now).reconcile_account(
                    account_id
                )
            counts[outcome.value] = counts.get(outcome.value, 0) + 1
        except AnchorError as exc:  # includes AnchorUnavailable
            counts["failed"] += 1
            log.warning(
                "reconcile_anchor_balances: anchor error account_id=%s status=%s",
                account_id,
                exc.status,
            )
        except Exception:
            counts["failed"] += 1
            log.exception("reconcile_anchor_balances: failed account_id=%s", account_id)
    return counts


async def _reconcile_then_close(
    session_scope: Callable[[], AbstractContextManager[Session]], client: Any
) -> dict[str, int]:
    try:
        return await reconcile_anchor_balances_impl(session_scope, client)
    finally:
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.anchor_tasks.reconcile_anchor_balances")
def reconcile_anchor_balances() -> dict[str, int]:
    from app.integrations.anchor.factory import select_anchor_client

    if not settings.ANCHOR_ENABLED:
        return {}
    return asyncio.run(_reconcile_then_close(_session_scope, select_anchor_client()))


async def _settle_then_close(row_id: str, client: Any) -> str:
    """Own Redis connection per run (the shared one is bound to another loop);
    the shared httpx client is closed before the loop ends."""
    from redis.asyncio import Redis

    from app.services.anchor_money_service import AnchorMoneyService

    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    db = SessionLocal()
    try:
        outcome = await AnchorMoneyService(db, client, redis).settle(UUID(row_id))
        return outcome.value
    finally:
        db.close()
        await redis.aclose()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.anchor_tasks.send_anchor_book_transfer")
def send_anchor_book_transfer(row_id: str) -> str | None:
    """Send or finish one outbox row (enqueued after the staging commit)."""
    from app.integrations.anchor.factory import select_anchor_client

    if not settings.ANCHOR_ENABLED:
        log.info("send_anchor_book_transfer: ANCHOR_ENABLED is off, skipping row=%s", row_id)
        return None
    return asyncio.run(_settle_then_close(row_id, select_anchor_client()))


_BOOK_SWEEP_LIMIT = 100
_BOOK_SWEEP_NULL_MIN_AGE = timedelta(seconds=30)


async def settle_anchor_book_transfers_impl(
    session_scope: Callable[[], AbstractContextManager[Session]],
    client: Any,
    redis: Any,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """The outbox backstop: settle open rows whose task never ran or deferred.

    Rows ``queued``/``sending`` that are due (``next_attempt_at <= now``, or
    never scheduled and older than 30 s), oldest first, max 100, each in its
    own session. ``settle`` alerts per L8 (ERROR from the 5th deferral, then at
    most hourly per row), so this sweep never alerts itself. Returns the number
    of rows it ran ``settle`` on."""
    from app.db.models._enums import BookStatus
    from app.db.models.anchor_book_transfer import AnchorBookTransfer
    from app.services.anchor_money_service import AnchorMoneyService

    current = now()
    with session_scope() as db:
        ids = [
            r[0]
            for r in db.query(AnchorBookTransfer.id)
            .filter(
                AnchorBookTransfer.status.in_((BookStatus.queued, BookStatus.sending)),
                or_(
                    AnchorBookTransfer.next_attempt_at <= current,
                    and_(
                        AnchorBookTransfer.next_attempt_at.is_(None),
                        AnchorBookTransfer.created_at < current - _BOOK_SWEEP_NULL_MIN_AGE,
                    ),
                ),
            )
            .order_by(AnchorBookTransfer.created_at.asc())
            .limit(_BOOK_SWEEP_LIMIT)
            .all()
        ]
    ran = 0
    for row_id in ids:
        try:
            with session_scope() as db:
                await AnchorMoneyService(db, client, redis, now=now).settle(row_id)
            ran += 1
        except Exception:
            log.exception("settle_anchor_book_transfers: failed row=%s", row_id)
    return ran + await _revisit_failed_purchase_debits(session_scope, client, redis, now)


async def _revisit_failed_purchase_debits(
    session_scope: Callable[[], AbstractContextManager[Session]],
    client: Any,
    redis: Any,
    now: Callable[[], datetime],
) -> int:
    """M4: purchase debits that ended ``failed`` as absent (never confirmed at
    Anchor) are looked up again for 24 h, at most every 10 minutes per row; one
    that turns out COMPLETED is booked late with its refund staged."""
    from app.db.models._enums import BookDirection, BookStatus
    from app.db.models.anchor_book_transfer import AnchorBookTransfer
    from app.services.anchor_book_events import REVISIT_WINDOW, revisit_failed_purchase_debit
    from app.services.anchor_money_service import PURCHASE_LIKE, AnchorMoneyService

    current = now()
    with session_scope() as db:
        ids = [
            r[0]
            for r in db.query(AnchorBookTransfer.id)
            .filter(
                AnchorBookTransfer.status == BookStatus.failed,
                or_(
                    and_(
                        AnchorBookTransfer.direction == BookDirection.debit,
                        AnchorBookTransfer.purpose.in_(PURCHASE_LIKE),
                    ),
                    AnchorBookTransfer.direction == BookDirection.transfer,
                ),
                AnchorBookTransfer.anchor_transfer_id.is_(None),
                AnchorBookTransfer.created_at > current - REVISIT_WINDOW,
                or_(
                    AnchorBookTransfer.next_attempt_at.is_(None),
                    AnchorBookTransfer.next_attempt_at <= current,
                ),
            )
            .order_by(AnchorBookTransfer.created_at.asc())
            .limit(_BOOK_SWEEP_LIMIT)
            .all()
        ]
    ran = 0
    for row_id in ids:
        try:
            with session_scope() as db:
                svc = AnchorMoneyService(db, client, redis, now=now)
                row = db.get(AnchorBookTransfer, row_id)
                if row is not None and row.direction == BookDirection.transfer:
                    await svc.revisit_failed_transfer(row_id, current)
                else:
                    await revisit_failed_purchase_debit(db, svc, client, redis, row_id, current)
            ran += 1
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "settle_anchor_book_transfers: revisit failed row=%s err=%s",
                row_id,
                type(exc).__name__,
            )
    return ran


_OUTBOX_PAUSED_KEY = "anchor:outbox_paused_alert"
_OUTBOX_PAUSED_TTL_SECONDS = 3600


async def alert_outbox_paused_impl(
    session_scope: Callable[[], AbstractContextManager[Session]], redis: Any
) -> int:
    """ANCHOR_ENABLED is off but credits may still be owed: count the open
    outbox rows and log ERROR ``anchor_outbox_paused`` (counts only), at most
    once an hour via a Redis key. Returns the open count."""
    from app.db.models._enums import BookStatus
    from app.db.models.anchor_book_transfer import AnchorBookTransfer

    with session_scope() as db:
        open_rows = (
            db.query(AnchorBookTransfer.id)
            .filter(AnchorBookTransfer.status.in_((BookStatus.queued, BookStatus.sending)))
            .count()
        )
    if open_rows > 0:
        if await redis.set(_OUTBOX_PAUSED_KEY, "1", nx=True, ex=_OUTBOX_PAUSED_TTL_SECONDS):
            log.error("anchor_outbox_paused open=%s", open_rows)
    return open_rows


async def _alert_outbox_paused_then_close() -> None:
    from redis.asyncio import Redis

    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        await alert_outbox_paused_impl(_session_scope, redis)
    except Exception:
        log.exception("anchor_outbox_paused: check failed")
    finally:
        await redis.aclose()


async def _book_sweep_then_close(client: Any) -> int:
    from redis.asyncio import Redis

    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        return await settle_anchor_book_transfers_impl(_session_scope, client, redis)
    finally:
        await redis.aclose()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.anchor_tasks.settle_anchor_book_transfers")
def settle_anchor_book_transfers() -> int:
    from app.integrations.anchor.factory import select_anchor_client

    if not settings.ANCHOR_ENABLED:
        asyncio.run(_alert_outbox_paused_then_close())
        return 0
    return asyncio.run(_book_sweep_then_close(select_anchor_client()))


_NIP_SWEEP_LIMIT = 100


async def settle_anchor_nip_transfers_impl(
    session_scope: Callable[[], AbstractContextManager[Session]],
    client: Any,
    redis: Any,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """L18, R6-p6: the NIP backstop. ``sending`` rows older than 2 minutes get a
    lookup by reference (never a create); ``pending`` rows that are due get
    ``verify_transfer``; orphan bank transfers without a NIP row are failed.
    Each row runs in its own session. Returns the number of rows touched."""
    from app.db.models._enums import NipStatus
    from app.db.models.anchor_nip_transfer import AnchorNipTransfer
    from app.services.anchor_money_service import PURCHASE_GRACE, AnchorMoneyService

    current = now()
    with session_scope() as db:
        ids = [
            r[0]
            for r in db.query(AnchorNipTransfer.id)
            .filter(
                or_(
                    and_(
                        AnchorNipTransfer.status == NipStatus.sending,
                        AnchorNipTransfer.created_at < current - PURCHASE_GRACE,
                    ),
                    and_(
                        AnchorNipTransfer.status == NipStatus.pending,
                        or_(
                            AnchorNipTransfer.next_check_at.is_(None),
                            AnchorNipTransfer.next_check_at <= current,
                        ),
                    ),
                    # S1: rows failed as absent are looked up for 24 hours
                    and_(
                        AnchorNipTransfer.status == NipStatus.failed,
                        AnchorNipTransfer.failure_reason == "absent",
                        AnchorNipTransfer.anchor_transfer_id.is_(None),
                        AnchorNipTransfer.created_at > current - timedelta(hours=24),
                        or_(
                            AnchorNipTransfer.next_check_at.is_(None),
                            AnchorNipTransfer.next_check_at <= current,
                        ),
                    ),
                )
            )
            .order_by(AnchorNipTransfer.created_at.asc())
            .limit(_NIP_SWEEP_LIMIT)
            .all()
        ]
    ran = 0
    for row_id in ids:
        try:
            with session_scope() as db:
                svc = AnchorMoneyService(db, client, redis, now=now)
                row = db.get(AnchorNipTransfer, row_id)
                if row is not None and row.status == NipStatus.failed:
                    await svc.revisit_nip_absent(row_id)
                else:
                    await svc.sweep_nip_row(row_id)
            ran += 1
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "settle_anchor_nip_transfers: failed row=%s err=%s", row_id, type(exc).__name__
            )
    try:
        with session_scope() as db:
            ran += await AnchorMoneyService(db, client, redis, now=now).sweep_nip_orphans()
    except Exception as exc:  # noqa: BLE001
        log.warning("settle_anchor_nip_transfers: orphan sweep failed err=%s", type(exc).__name__)
    return ran


async def _nip_sweep_then_close(client: Any) -> int:
    from redis.asyncio import Redis

    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        return await settle_anchor_nip_transfers_impl(_session_scope, client, redis)
    finally:
        await redis.aclose()
        await shutdown_http()


@celery_app.task(name="app.workers.tasks.anchor_tasks.settle_anchor_nip_transfers")
def settle_anchor_nip_transfers() -> int:
    from app.integrations.anchor.factory import select_anchor_client

    if not settings.ANCHOR_ENABLED:
        return 0
    return asyncio.run(_nip_sweep_then_close(select_anchor_client()))


@celery_app.task(name="app.workers.tasks.anchor_tasks.anchor_migration_summary")
def anchor_migration_summary() -> dict[str, int]:
    """Daily migration report (L19): one INFO line with counts and kobo, and an
    ERROR once the DVA window has passed while a Paystack wallet holds money."""
    from app.services.anchor_migration_report import log_migration_summary

    if not settings.ANCHOR_ENABLED:
        return {}
    with _session_scope() as db:
        return log_migration_summary(db)
