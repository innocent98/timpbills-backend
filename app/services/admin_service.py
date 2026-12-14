"""Read-side queries for the admin dashboard. Endpoints stay thin; all
aggregation + listing logic lives here. Computes ONLY metrics backed by
real data — no avg-processing-time (not persisted), no flight metrics."""

import csv
import io
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from app.db.models.admin_user import AdminUser
    from app.integrations.paystack.base import PaymentProvider
    from app.integrations.vtpass.base import BillProvider
    from app.services.token_store import TokenStore

from app.core.logger import log
from app.db.models._enums import (
    POCKET_TX_TYPES,
    BookDirection,
    BookStatus,
    MigrationStatus,
    NipStatus,
    TransactionStatus,
    TransactionType,
    TransferReportStatus,
    UserAccessState,
    WalletProvider,
)
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_balance_drift import AnchorBalanceDrift, DriftStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.anchor_wallet_migration import AnchorWalletMigration
from app.db.models.notification_log import (
    NotificationChannel,
    NotificationLog,
    NotificationLogStatus,
)
from app.db.models.payment import Payment
from app.db.models.transaction import Transaction
from app.db.models.transaction_event import TransactionEvent
from app.db.models.transaction_fact import TransactionFact
from app.db.models.transaction_flag import TransactionFlag
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.services.admin_audit_service import AdminAuditService
from app.services.biometric_revocation import delete_biometric_key
from app.services.card_funding_guard import (
    flag_card_funding_on_anchor,
    is_card_funding_on_anchor,
)
from app.services.earn_service import EarnService
from app.services.wallet_hold_service import notify_user
from app.utils.email import normalize_email
from app.utils.masking import mask_tx_meta
from app.utils.phone import InvalidPhoneFormat, normalize_to_e164

_SUCCESS = TransactionStatus.success
# Left out of dashboard counts and volume: the balance migration (bookkeeping)
# and savings pocket moves (no money entered or left any account).
_NOT_MONEY = (TransactionType.migration, *sorted(POCKET_TX_TYPES, key=lambda t: t.value))
_AWAITING = (TransactionStatus.refund_pending, TransactionStatus.refund_failed)
_PENDING = (TransactionStatus.pending, TransactionStatus.processing)

# A spreadsheet runs a cell that starts with one of these as a formula.
_CSV_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value) -> str:
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(_CSV_FORMULA_START) else text


def _utc_iso(value: datetime | None) -> str | None:
    """ISO with an offset (SQLite hands back naive UTC)."""
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _sla_overdue(report, now: datetime) -> bool:
    """Answered late, or still unanswered past its response time."""
    due = report.sla_due_at
    if due is None:
        return False
    due = due if due.tzinfo else due.replace(tzinfo=UTC)
    answered = report.first_response_at
    if answered is None:
        return report.status is not TransferReportStatus.resolved and now > due
    return (answered if answered.tzinfo else answered.replace(tzinfo=UTC)) > due


@dataclass(frozen=True)
class TxSearch:
    """Every admin transaction filter (AML Task 6a adds the facts filters)."""

    type_: TransactionType | None = None
    exclude_type: TransactionType | None = None
    status: TransactionStatus | None = None
    date_from: datetime | None = None
    date_to: datetime | None = None
    user_id: str | None = None
    q: str | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    direction: str | None = None
    counterparty_key: str | None = None
    device_id: str | None = None
    ip_address: str | None = None
    references: tuple[str, ...] = ()
    flagged: bool | None = None  # AML Task 6b: has (True) or lacks (False) an active flag


def _active_flag_exists():
    return (
        select(TransactionFlag.id)
        .where(TransactionFlag.transaction_id == Transaction.id,
               TransactionFlag.cleared_at.is_(None))
        .exists()
    )


def _flag_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def flag_dict(f: TransactionFlag) -> dict:
    return {
        "id": str(f.id),
        "flag_type": f.flag_type,
        "reason": f.reason,
        "set_by": str(f.set_by),
        "created_at": _flag_iso(f.created_at),
        "cleared_at": _flag_iso(f.cleared_at),
        "cleared_by": str(f.cleared_by) if f.cleared_by else None,
        "clear_reason": f.clear_reason,
    }



class AdminService:
    def __init__(self, *, db: Session) -> None:
        self._db = db

    def _window_metrics(self, start: datetime, end: datetime) -> dict:
        """Aggregate count/volume/refund metrics for a half-open [start, end) window."""
        # A balance migration is a bookkeeping move, not money in or a purchase.
        base = self._db.query(Transaction).filter(
            Transaction.created_at >= start,
            Transaction.created_at < end,
            Transaction.type.notin_(_NOT_MONEY),
        )
        total = base.count()
        success_count = base.filter(Transaction.status == _SUCCESS).count()
        volume = (
            self._db.query(func.coalesce(func.sum(Transaction.amount), 0))
            .filter(
                Transaction.created_at >= start,
                Transaction.created_at < end,
                Transaction.status == _SUCCESS,
                Transaction.type.notin_(_NOT_MONEY),
            )
            .scalar()
        )
        refund_q = base.filter(Transaction.type == TransactionType.refund)
        refund_count = refund_q.count()
        refund_total = (
            self._db.query(func.coalesce(func.sum(Transaction.amount), 0))
            .filter(
                Transaction.created_at >= start,
                Transaction.created_at < end,
                Transaction.type == TransactionType.refund,
            )
            .scalar()
        )
        return {
            "transaction_count": total,
            "success_count": success_count,
            "volume": Decimal(volume),
            "refund_total": Decimal(refund_total),
            "refund_count": refund_count,
        }

    @staticmethod
    def _rel_delta(cur: Decimal, prior: Decimal) -> float | None:
        """Relative change (cur-prior)/prior as a float, or None when prior is 0."""
        if prior == 0:
            return None
        return float((cur - prior) / prior)

    def overview(self, *, days: int = 7) -> dict:
        now = datetime.now(UTC)
        since = now - timedelta(days=days)

        cur = self._window_metrics(since, now)
        prior = self._window_metrics(since - timedelta(days=days), since)

        total = cur["transaction_count"]
        success_rate = round(cur["success_count"] / total, 4) if total else 0.0
        volume = cur["volume"]
        refund_count = cur["refund_count"]
        refund_total = cur["refund_total"]

        prior_rate = (
            prior["success_count"] / prior["transaction_count"]
            if prior["transaction_count"]
            else None
        )
        deltas = {
            "success_rate_pp": (
                round((success_rate - prior_rate) * 100, 1) if prior_rate is not None else None
            ),
            "volume_pct": self._rel_delta(cur["volume"], prior["volume"]),
            "refund_total_pct": self._rel_delta(cur["refund_total"], prior["refund_total"]),
        }

        # service mix + daily_volume still scan the current window directly.
        q = self._db.query(Transaction).filter(
            Transaction.created_at >= since, Transaction.type.notin_(_NOT_MONEY)
        )

        # service mix — share of successful transaction COUNT by type
        # (not naira volume; the dashboard renders this as a count-share bar).
        mix_rows = (
            self._db.query(Transaction.type, func.count(Transaction.id))
            .filter(
                Transaction.created_at >= since,
                Transaction.status == _SUCCESS,
                Transaction.type.notin_(_NOT_MONEY),
            )
            .group_by(Transaction.type)
            .all()
        )
        mix_total = sum(c for _, c in mix_rows) or 1
        service_mix = [{"type": t.value, "pct": round(c / mix_total, 4)} for t, c in mix_rows]

        # daily success/failed transaction COUNTS for the dashboard chart
        # ("Transaction volume · Successful vs failed · daily").
        # NOTE: this pulls every in-window row into Python to bucket by day.
        # Fine at current volume; convert to a DB-side GROUP BY on
        # func.date(created_at) if a wide window ever becomes a hot path.
        daily: dict[str, dict[str, int]] = {}
        for tx in q.with_entities(Transaction.created_at, Transaction.status).all():
            day = tx.created_at.date().isoformat()
            bucket = daily.setdefault(day, {"success": 0, "failed": 0})
            if tx.status == _SUCCESS:
                bucket["success"] += 1
            elif tx.status == TransactionStatus.failed:
                bucket["failed"] += 1
        daily_volume = [
            {"date": d, "success": v["success"], "failed": v["failed"]}
            for d, v in sorted(daily.items())
        ]

        refunds_awaiting = (
            self._db.query(Transaction).filter(Transaction.status.in_(_AWAITING)).count()
        )
        pending_over_5min = (
            self._db.query(Transaction)
            .filter(
                Transaction.status.in_(_PENDING),
                Transaction.created_at < now - timedelta(minutes=5),
            )
            .count()
        )

        return {
            "range_days": days,
            "volume_ngn": f"{Decimal(volume):.2f}",
            "transaction_count": total,
            "success_rate": success_rate,
            "refund_count": refund_count,
            "refund_total_ngn": f"{Decimal(refund_total):.2f}",
            "deltas": deltas,
            "service_mix": service_mix,
            "daily_volume": daily_volume,
            "needs_attention": {
                "refunds_awaiting": refunds_awaiting,
                "transactions_pending_over_5min": pending_over_5min,
            },
            # Earn (C3): this Lagos month's cashback against the commission it
            # is funded from, and marketing money against its budget.
            "earn": EarnService(self._db).month_summary(),
        }

    def _transactions_query(self, search: TxSearch):
        """The filtered (Transaction, User, TransactionFact | None) query shared by
        the list and the CSV export. Facts filters need a facts row (older rows
        get one from the backfill); without them a missing row is just null."""
        query = (
            self._db.query(Transaction, User, TransactionFact)
            .join(User, User.id == Transaction.user_id)
            .outerjoin(TransactionFact, TransactionFact.transaction_id == Transaction.id)
        )
        if search.type_:
            query = query.filter(Transaction.type == search.type_)
        if search.exclude_type:
            query = query.filter(Transaction.type != search.exclude_type)
        if search.status:
            query = query.filter(Transaction.status == search.status)
        if search.date_from:
            query = query.filter(Transaction.created_at >= search.date_from)
        if search.date_to:
            query = query.filter(Transaction.created_at < search.date_to)
        if search.user_id:
            query = query.filter(Transaction.user_id == search.user_id)
        if search.q:
            like = f"%{search.q}%"
            query = query.filter((Transaction.reference.ilike(like)) | (User.full_name.ilike(like)))
        if search.amount_min is not None:
            query = query.filter(Transaction.amount >= search.amount_min)
        if search.amount_max is not None:
            query = query.filter(Transaction.amount <= search.amount_max)
        if search.references:
            query = query.filter(Transaction.reference.in_(search.references))
        if search.direction:
            query = query.filter(TransactionFact.direction == search.direction)
        if search.counterparty_key:
            query = query.filter(TransactionFact.counterparty_key == search.counterparty_key)
        if search.device_id:
            query = query.filter(TransactionFact.device_id == search.device_id)
        if search.ip_address:
            query = query.filter(TransactionFact.ip_address == search.ip_address)
        if search.flagged is True:
            query = query.filter(_active_flag_exists())
        elif search.flagged is False:
            query = query.filter(~_active_flag_exists())
        return query

    def _flagged_ids(self, tx_ids: list) -> set:
        if not tx_ids:
            return set()
        return {
            r[0]
            for r in self._db.query(TransactionFlag.transaction_id)
            .filter(TransactionFlag.transaction_id.in_(tx_ids),
                    TransactionFlag.cleared_at.is_(None))
            .all()
        }

    def list_transactions(
        self,
        *,
        limit: int,
        offset: int,
        type_: TransactionType | None = None,
        exclude_type: TransactionType | None = None,
        status: TransactionStatus | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        user_id: str | None = None,
        q: str | None = None,
        search: TxSearch | None = None,
    ) -> dict:
        """Filterable, paginated transaction list for the ops dashboard.

        Joins User so each row carries the customer name without an N+1
        per-row lookup. Newest-first. ``total`` is the pre-pagination
        count so the dashboard can render page controls.

        ``type_``/``status`` are already-parsed enum members (the endpoint
        validates the raw query strings into 400s); ``date_from`` is
        inclusive, ``date_to`` exclusive.
        """
        search = search or TxSearch()
        search = replace(
            search,
            type_=type_ or search.type_,
            exclude_type=exclude_type or search.exclude_type,
            status=status or search.status,
            date_from=date_from or search.date_from,
            date_to=date_to or search.date_to,
            user_id=user_id or search.user_id,
            q=q or search.q,
        )
        query = self._transactions_query(search)
        total = query.count()
        rows = query.order_by(Transaction.created_at.desc()).limit(limit).offset(offset).all()
        flagged = self._flagged_ids([tx.id for tx, _u, _f in rows])
        items = [
            {
                "reference": tx.reference,
                "type": tx.type.value,
                "status": tx.status.value,
                "amount": f"{tx.amount:.2f}",
                "customer_name": user.full_name,
                "created_at": tx.created_at.isoformat(),
                # AML Task 6a facts; null for a row the backfill has not reached.
                "direction": fact.direction if fact else None,
                "counterparty_name": fact.counterparty_name if fact else None,
                "counterparty_mask": fact.counterparty_mask if fact else None,
                # AML Task 6b: an admin flag is active on the row.
                "flagged": tx.id in flagged,
            }
            for tx, user, fact in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    EXPORT_COLUMNS = (
        "reference",
        "created_at",
        "type",
        "status",
        "amount",
        "fee",
        "direction",
        "customer_id",
        "customer_name",
        "counterparty_name",
        "counterparty_mask",
        "counterparty_key",
    )

    def export_transactions(self, search: TxSearch, *, max_rows: int) -> tuple[int, str | None]:
        """CSV text for every matching row, newest first: ``(count, csv)``, or
        ``(count, None)`` when the match exceeds ``max_rows``. No contact
        columns (email, phone), no device or ip, no full account numbers."""
        query = self._transactions_query(search)
        total = query.count()
        if total > max_rows:
            return total, None
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(self.EXPORT_COLUMNS)
        for tx, user, fact in query.order_by(Transaction.created_at.desc()).all():
            writer.writerow(
                [
                    _csv_cell(v)
                    for v in (
                        tx.reference,
                        tx.created_at.isoformat(),
                        tx.type.value,
                        tx.status.value,
                        f"{tx.amount:.2f}",
                        f"{tx.fee:.2f}",
                        fact.direction if fact else "",
                        str(user.id),
                        user.full_name,
                        fact.counterparty_name if fact else "",
                        fact.counterparty_mask if fact else "",
                        fact.counterparty_key if fact else "",
                    )
                ]
            )
        return total, buf.getvalue()

    # UI status vocabulary → which refund-row DB statuses map onto it.
    # A refund Transaction is born with status=success (money credited) in
    # TransactionService.create_refund, so success → "processed". The
    # refund_failed/failed states (a refund that itself didn't land) →
    # "failed". Anything still in motion (pending/processing/refund_pending)
    # → "pending". The original tx's refund_pending→refunded walk lives on
    # the ORIGINAL row, not the refund row, so it's irrelevant here.
    _REFUND_STATUS_MAP: dict[str, tuple[TransactionStatus, ...]] = {
        "processed": (TransactionStatus.success, TransactionStatus.refunded),
        "failed": (TransactionStatus.failed, TransactionStatus.refund_failed),
        "pending": (
            TransactionStatus.pending,
            TransactionStatus.processing,
            TransactionStatus.refund_pending,
        ),
    }

    @classmethod
    def _ui_refund_status(cls, db_status: TransactionStatus) -> str:
        for ui, members in cls._REFUND_STATUS_MAP.items():
            if db_status in members:
                return ui
        return "pending"

    def list_refunds(
        self,
        *,
        limit: int,
        offset: int,
        status: str | None = None,
    ) -> dict:
        """Filterable, paginated refund list for the platform-admin refunds page.

        Refunds are ``Transaction`` rows with ``type=refund`` (separate rows,
        not a column/state on the original). Each links to its originating tx
        via ``meta["original_reference"]`` and carries ``meta["original_type"]``.

        The UI status (``pending``/``processed``/``failed``) is DERIVED from the
        refund row's own DB status (see ``_REFUND_STATUS_MAP``), so the optional
        ``status`` filter takes that UI vocabulary — the endpoint validates it
        into a 400 ``INVALID_FILTER`` before calling here; we map it to the set
        of underlying DB enum values for the WHERE clause.

        ``reason`` and the manual/auto signal live on the ``TransactionEvent``
        attached to the refund row (an admin-triggered refund's event reason is
        prefixed ``admin_manual_refund``). We batch-load those events for the
        page in one query to avoid an N+1.
        """
        query = (
            self._db.query(Transaction, User)
            .join(User, User.id == Transaction.user_id)
            .filter(Transaction.type == TransactionType.refund)
        )
        if status:
            query = query.filter(Transaction.status.in_(self._REFUND_STATUS_MAP[status]))
        total = query.count()
        rows = query.order_by(Transaction.created_at.desc()).limit(limit).offset(offset).all()

        # Batch-load the earliest event per refund for reason + manual signal.
        refund_ids = [tx.id for tx, _ in rows]
        events_by_tx: dict[object, TransactionEvent] = {}
        if refund_ids:
            for row_ev in (
                self._db.query(TransactionEvent)
                .filter(TransactionEvent.transaction_id.in_(refund_ids))
                .order_by(TransactionEvent.created_at.asc())
                .all()
            ):
                events_by_tx.setdefault(row_ev.transaction_id, row_ev)

        items = []
        for tx, user in rows:
            ev: TransactionEvent | None = events_by_tx.get(tx.id)
            reason = ev.reason if ev else None
            manual = bool(reason and reason.startswith("admin_manual_refund"))
            original_ref = (tx.meta or {}).get("original_reference")
            original_type = (tx.meta or {}).get("original_type")
            items.append(
                {
                    "reference": tx.reference,
                    "original_reference": original_ref,
                    "type": original_type or tx.type.value,
                    "amount": f"{tx.amount:.2f}",
                    "customer_name": user.full_name,
                    "reason": reason,
                    "status": self._ui_refund_status(tx.status),
                    "created_at": tx.created_at.isoformat(),
                    "manual": manual,
                }
            )
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def list_notifications(
        self,
        *,
        limit: int,
        offset: int,
        channel: NotificationChannel | None = None,
        status: NotificationLogStatus | None = None,
        event: str | None = None,
        user_id: str | None = None,
    ) -> dict:
        """Filterable, paginated notification-log list for the admin dashboard.

        Read-only view over the delivery audit trail (``notification_logs``).
        Newest-first; ``total`` is the pre-pagination count for page controls.
        ``channel``/``status`` are already-parsed enum members (the endpoint
        validates the raw query strings into 400 ``INVALID_FILTER``), matching
        the ``list_transactions(type_, status)`` convention; ``event``/
        ``user_id`` are exact-match free-text filters.
        """
        query = self._db.query(NotificationLog)
        if channel is not None:
            query = query.filter(NotificationLog.channel == channel)
        if status is not None:
            query = query.filter(NotificationLog.status == status)
        if event:
            query = query.filter(NotificationLog.event == event)
        if user_id:
            query = query.filter(NotificationLog.user_id == user_id)
        total = query.count()
        rows = query.order_by(NotificationLog.created_at.desc()).limit(limit).offset(offset).all()
        items = [
            {
                "id": str(r.id),
                "user_id": str(r.user_id) if r.user_id else None,
                "event": r.event,
                "channel": r.channel.value,
                "status": r.status.value,
                "provider": r.provider,
                "provider_reference": r.provider_reference,
                "error": r.error,
                "created_at": r.created_at.isoformat(),
                "sent_at": r.sent_at.isoformat() if r.sent_at else None,
            }
            for r in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def _flags(self, tx_id) -> list[dict]:
        rows = (
            self._db.query(TransactionFlag)
            .filter(TransactionFlag.transaction_id == tx_id)
            .order_by(TransactionFlag.created_at.desc())
            .all()
        )
        return [flag_dict(f) for f in rows]

    def get_transaction_detail(self, *, reference: str, show_device: bool = True) -> dict | None:
        """Full investigation payload for one transaction.

        Returns None when the reference is unknown so the endpoint can map
        it to a 404. PII (email/phone) is returned in FULL — the admin
        surface is trusted and ops needs it to investigate.
        """
        tx = self._db.query(Transaction).filter(Transaction.reference == reference).first()
        if tx is None:
            return None
        user = self._db.query(User).filter(User.id == tx.user_id).first()
        events = (
            self._db.query(TransactionEvent)
            .filter(TransactionEvent.transaction_id == tx.id)
            .order_by(TransactionEvent.created_at.asc())
            .all()
        )
        payment = self._db.query(Payment).filter(Payment.transaction_id == tx.id).first()
        wallet = self._db.query(Wallet).filter(Wallet.user_id == tx.user_id).first()
        refund_row = None
        if tx.type != TransactionType.refund:
            refund_candidates = (
                self._db.query(Transaction)
                .filter(
                    Transaction.user_id == tx.user_id,
                    Transaction.type == TransactionType.refund,
                )
                .all()
            )
            refund_row = next(
                (
                    c
                    for c in refund_candidates
                    if c.meta and c.meta.get("original_reference") == tx.reference
                ),
                None,
            )
        fact = self._db.get(TransactionFact, tx.id)
        return {
            "reference": tx.reference,
            "type": tx.type.value,
            "status": tx.status.value,
            "amount": f"{tx.amount:.2f}",
            "fee": f"{tx.fee:.2f}",
            "meta": mask_tx_meta(tx.meta),
            # AML Task 6a: monitoring facts (null until the backfill reaches an
            # old row). ``counterparty_key`` is opaque: filter the list with it.
            "facts": None
            if fact is None
            else {
                "direction": fact.direction,
                "counterparty_key": fact.counterparty_key,
                "counterparty_name": fact.counterparty_name,
                "counterparty_mask": fact.counterparty_mask,
                # Personal data: null for a role without users.view.
                "device_id": fact.device_id if show_device else None,
                "ip_address": fact.ip_address if show_device else None,
                "app_build": fact.app_build,
                "app_platform": fact.app_platform,
                "source": fact.source,
            },
            # AML Task 6b: admin flags, newest first (cleared ones included).
            "flags": self._flags(tx.id),
            "created_at": tx.created_at.isoformat(),
            "user": None
            if user is None
            else {
                "id": str(user.id),
                "full_name": user.full_name,
                "email": user.email,
                "phone": user.phone,
                "kyc_tier": user.kyc_level.numeric,
                "wallet_balance": f"{(wallet.balance if wallet else 0):.2f}",
                "created_at": user.created_at.isoformat(),
            },
            "payment": None
            if payment is None
            else {
                "provider": payment.provider,
                "provider_reference": payment.provider_reference,
                "status": payment.status.value,
                "method": payment.method,
                "last4": payment.last4,
                "bank_name": payment.bank_name,
            },
            "refund": None
            if refund_row is None
            else {
                "reference": refund_row.reference,
                "amount": f"{refund_row.amount:.2f}",
                "status": refund_row.status.value,
                "created_at": refund_row.created_at.isoformat(),
            },
            "events": [
                {
                    "from_status": e.from_status.value if e.from_status else None,
                    "to_status": e.to_status.value if e.to_status else None,
                    "reason": e.reason,
                    "context": e.context,
                    "created_at": e.created_at.isoformat(),
                }
                for e in events
            ],
        }

    def list_users(
        self,
        *,
        limit: int,
        offset: int,
        q: str | None = None,
        tier: KycLevel | None = None,
        status: str | None = None,
        access_state: UserAccessState | None = None,
    ) -> dict:
        """Filterable, paginated user list for the admin dashboard.

        Outer-joins Wallet so each row carries the balance without an N+1
        per-row lookup (a user may have no wallet row yet). ``q`` matches
        name/email/phone (ILIKE). ``status`` is a free-text active/deleted
        filter, not an enum. Newest-first; ``total`` is the pre-pagination
        count. PII (email/phone) is returned in FULL — trusted surface.
        """
        query = self._db.query(User, Wallet).outerjoin(Wallet, Wallet.user_id == User.id)
        if q:
            like = f"%{q}%"
            query = query.filter(
                User.full_name.ilike(like) | User.email.ilike(like) | User.phone.ilike(like)
            )
        if tier is not None:
            query = query.filter(User.kyc_level == tier)
        if access_state is not None:
            query = query.filter(User.access_state == access_state)
        if status == "active":
            query = query.filter(User.is_active.is_(True), User.deleted_at.is_(None))
        elif status == "deleted":
            query = query.filter(User.deleted_at.isnot(None))
        elif status == "disabled":
            query = query.filter(User.is_active.is_(False), User.deleted_at.is_(None))
        total = query.count()
        rows = query.order_by(User.created_at.desc()).limit(limit).offset(offset).all()
        items = [
            {
                "id": str(u.id),
                "full_name": u.full_name,
                "email": u.email,
                "phone": u.phone,
                "kyc_tier": u.kyc_level.numeric,
                "wallet_balance": f"{(w.balance if w else 0):.2f}",
                "status": "deleted" if u.deleted_at else ("active" if u.is_active else "disabled"),
                "access_state": u.access_state.value,
                "created_at": u.created_at.isoformat(),
            }
            for u, w in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @staticmethod
    def _anchor_block(u: User) -> dict | None:
        """Anchor account state for the admin user detail. Never carries a
        full BVN, NIN or BVN-record phone: ``bvn_masked`` only."""
        from app.core.pii_access import PiiMissing, read_bvn
        from app.core.pii_crypto import PiiCryptoNotConfigured

        a = u.anchor_account
        if a is None:
            return None
        try:
            bvn = read_bvn(u, purpose="admin_view")
            masked = "*********" + bvn[-2:]
        except PiiMissing:
            masked = None
        except (ValueError, PiiCryptoNotConfigured):
            # Undecryptable ciphertext (rotated key, bad token, keys unset)
            # must not take the whole user page down. Never log the value.
            log.warning("anchor_bvn_mask_failed user_id=%s", u.id)
            masked = None
        from sqlalchemy.orm import object_session

        sess = object_session(u)
        w = sess.query(Wallet).filter(Wallet.user_id == u.id).first() if sess else None
        open_drift = (
            AdminService._naira(drift.diff_kobo)
            if (drift := AdminService._open_drift_for(u)) is not None
            else None
        )
        return {
            "wallet_provider": w.provider.value if w is not None else None,
            "open_drift": open_drift,
            "in_flight_transfers": (
                sess.query(AnchorBookTransfer)
                .filter(
                    or_(
                        AnchorBookTransfer.user_id == u.id,
                        AnchorBookTransfer.counterparty_user_id == u.id,
                    ),
                    AnchorBookTransfer.status.in_((BookStatus.queued, BookStatus.sending)),
                )
                .count()
                if sess
                else 0
            ),
            "status": a.status.value,
            "customer_id": a.customer_id,
            "deposit_account_id": a.deposit_account_id,
            "account_number": a.account_number,
            "bank_name": a.bank_name,
            "rejection_reason": a.rejection_reason,
            "attempts": a.attempts,
            "bvn_masked": masked,
        }

    @staticmethod
    def _naira(kobo: int | None) -> str | None:
        if kobo is None:
            return None
        return f"{Decimal(kobo) / 100:.2f}"

    @staticmethod
    def _open_drift_for(u: User) -> AnchorBalanceDrift | None:
        from sqlalchemy.orm import object_session

        db = object_session(u)
        if db is None:
            return None
        return (
            db.query(AnchorBalanceDrift)
            .filter(
                AnchorBalanceDrift.user_id == u.id,
                AnchorBalanceDrift.status == DriftStatus.open,
            )
            .order_by(AnchorBalanceDrift.first_seen_at.desc())
            .first()
        )

    def list_anchor_drifts(self, *, limit: int, offset: int, status: DriftStatus) -> dict:
        """Balance drifts found by the reconciler, newest sighting first.
        Money as naira strings (``diff`` is Anchor minus mirror)."""
        query = (
            self._db.query(AnchorBalanceDrift, User.email)
            .join(User, User.id == AnchorBalanceDrift.user_id)
            .filter(AnchorBalanceDrift.status == status)
        )
        total = query.count()
        rows = (
            query.order_by(AnchorBalanceDrift.last_seen_at.desc(), AnchorBalanceDrift.id.desc())
            .limit(limit)
            .offset(offset)
            .all()
        )
        items = [
            {
                "id": str(d.id),
                "user_id": str(d.user_id),
                "user_email": email,
                "status": d.status.value,
                "anchor_available": self._naira(d.anchor_available_kobo),
                "mirror": self._naira(d.mirror_kobo),
                "diff": self._naira(d.diff_kobo),
                "first_seen_at": d.first_seen_at.isoformat(),
                "last_seen_at": d.last_seen_at.isoformat(),
                "passes": d.passes,
                "note": d.note,
            }
            for d, email in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def list_anchor_book_transfers(
        self,
        *,
        limit: int,
        offset: int,
        status: BookStatus | None = None,
        min_attempts: int = 0,
    ) -> dict:
        """Outbox rows, newest first. Money as naira strings. Never carries
        account numbers, Anchor ids or response bodies."""
        query = self._db.query(AnchorBookTransfer, User.email).join(
            User, User.id == AnchorBookTransfer.user_id
        )
        if status is not None:
            query = query.filter(AnchorBookTransfer.status == status)
        if min_attempts > 0:
            query = query.filter(AnchorBookTransfer.last_attempt >= min_attempts)
        total = query.count()
        rows = (
            query.order_by(AnchorBookTransfer.created_at.desc(), AnchorBookTransfer.id.desc())
            .limit(limit)
            .offset(offset)
            .all()
        )

        def _iso(v: datetime | None) -> str | None:
            return v.isoformat() if v is not None else None

        items = [
            {
                "id": str(b.id),
                "user_id": str(b.user_id),
                "user_email": email,
                "counterparty_user_id": (
                    str(b.counterparty_user_id) if b.counterparty_user_id else None
                ),
                "transaction_id": str(b.transaction_id),
                "direction": b.direction.value,
                "purpose": b.purpose.value,
                "status": b.status.value,
                "amount": self._naira(b.amount_kobo),
                "attempts": b.last_attempt,
                "failure_reason": b.failure_reason,
                "last_error": b.last_error,
                "next_attempt_at": _iso(b.next_attempt_at),
                "alerted_at": _iso(b.alerted_at),
                "completed_at": _iso(b.completed_at),
                "created_at": _iso(b.created_at),
            }
            for b, email in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def list_anchor_nip_transfers(
        self, *, limit: int, offset: int, status: NipStatus | None = None
    ) -> dict:
        """NIP (bank transfer) outbox rows, newest first. Ids, kobo amounts,
        status, age and the outcome code only: never names, account numbers,
        narrations, Anchor ids or response bodies."""
        query = self._db.query(AnchorNipTransfer)
        if status is not None:
            query = query.filter(AnchorNipTransfer.status == status)
        total = query.count()
        rows = (
            query.order_by(AnchorNipTransfer.created_at.desc(), AnchorNipTransfer.id.desc())
            .limit(limit)
            .offset(offset)
            .all()
        )
        now = datetime.now(UTC)

        def _aware(v: datetime | None) -> datetime | None:
            if v is not None and v.tzinfo is None:
                return v.replace(tzinfo=UTC)
            return v

        def _iso(v: datetime | None) -> str | None:
            v = _aware(v)
            return v.isoformat() if v is not None else None

        items = [
            {
                "id": str(r.id),
                "user_id": str(r.user_id),
                "transaction_id": str(r.transaction_id),
                "status": r.status.value,
                "amount_kobo": int(r.amount_kobo),
                "fee_kobo": int(r.fee_kobo),
                "levy_kobo": int(r.levy_kobo),
                "age_seconds": max(int((now - _aware(r.created_at)).total_seconds()), 0)
                if r.created_at is not None
                else None,
                "checks": r.checks,
                "failure_reason": r.failure_reason,
                "next_check_at": _iso(r.next_check_at),
                "stuck_alerted_at": _iso(r.stuck_alerted_at),
                "settled_at": _iso(r.settled_at),
                "created_at": _iso(r.created_at),
            }
            for r in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def list_anchor_migrations(
        self, *, limit: int, offset: int, status: MigrationStatus | None = None
    ) -> dict:
        """Wallet migration rows (phase 7, L20), newest first. Ids, kobo, status
        (staged, retrying, needs_ops, completed), failed-check attempts, age and
        completion time only: never names, emails, phones or account numbers."""
        query = self._db.query(AnchorWalletMigration)
        if status is not None:
            query = query.filter(AnchorWalletMigration.status == status)
        total = query.count()
        rows = (
            query.order_by(AnchorWalletMigration.created_at.desc(), AnchorWalletMigration.id.desc())
            .limit(limit)
            .offset(offset)
            .all()
        )
        now = datetime.now(UTC)

        def _aware(v: datetime | None) -> datetime | None:
            if v is not None and v.tzinfo is None:
                return v.replace(tzinfo=UTC)
            return v

        def _iso(v: datetime | None) -> str | None:
            v = _aware(v)
            return v.isoformat() if v is not None else None

        items = [
            {
                "id": str(r.id),
                "user_id": str(r.user_id),
                "amount_kobo": int(r.amount_kobo),
                "status": r.status.value,
                "attempts": r.attempts,
                "age_seconds": max(int((now - _aware(r.created_at)).total_seconds()), 0)
                if r.created_at is not None
                else None,
                "created_at": _iso(r.created_at),
                "completed_at": _iso(r.completed_at),
            }
            for r in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def _migration_block(self, user_id) -> dict | None:
        r = (
            self._db.query(AnchorWalletMigration)
            .filter(AnchorWalletMigration.user_id == user_id)
            .first()
        )
        if r is None:
            return None
        completed = r.completed_at
        if completed is not None and completed.tzinfo is None:
            completed = completed.replace(tzinfo=UTC)
        return {
            "status": r.status.value,
            "amount_kobo": int(r.amount_kobo),
            "attempts": r.attempts,
            "completed_at": completed.isoformat() if completed is not None else None,
        }

    def retry_anchor_book_transfer(
        self, *, transfer_id: str, admin: "AdminUser", request=None
    ) -> dict:
        """Make a stuck CREDIT row due now so the sweep picks it up on its next
        tick. Moves no money itself. Raises ValueError
        ``BOOK_TRANSFER_NOT_FOUND`` / ``BOOK_TRANSFER_NOT_RETRYABLE``."""
        import uuid

        try:
            tid = uuid.UUID(transfer_id)
        except (TypeError, ValueError):
            raise ValueError("BOOK_TRANSFER_NOT_FOUND") from None
        b = (
            self._db.query(AnchorBookTransfer)
            .filter(AnchorBookTransfer.id == tid)
            .with_for_update()
            .first()
        )
        if b is None:
            raise ValueError("BOOK_TRANSFER_NOT_FOUND")
        if b.direction is not BookDirection.credit or b.status not in (
            BookStatus.queued,
            BookStatus.sending,
        ):
            raise ValueError("BOOK_TRANSFER_NOT_RETRYABLE")
        prior_next = b.next_attempt_at
        b.next_attempt_at = datetime.now(UTC)
        try:
            AdminAuditService.record(
                self._db,
                actor=admin,
                action="anchor.book_transfer_retry",
                target_type="book_transfer",
                target_id=str(b.id),
                before={"status": b.status.value, "next_attempt_at": prior_next},
                after={"status": b.status.value, "next_attempt_at": b.next_attempt_at},
                request=request,
            )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        log.info("anchor_book_transfer_retry id=%s admin_id=%s", b.id, admin.id)
        return {
            "id": str(b.id),
            "status": b.status.value,
            "next_attempt_at": b.next_attempt_at.isoformat(),
        }

    def acknowledge_anchor_drift(
        self, *, drift_id: str, note: str, admin: "AdminUser", request=None
    ) -> dict:
        """Mark an ``open`` drift acknowledged. Changes no money. Raises
        ValueError ``DRIFT_NOT_FOUND`` / ``DRIFT_NOT_OPEN``."""
        import uuid

        try:
            did = uuid.UUID(drift_id)
        except (TypeError, ValueError):
            raise ValueError("DRIFT_NOT_FOUND") from None
        d = (
            self._db.query(AnchorBalanceDrift)
            .filter(AnchorBalanceDrift.id == did)
            .with_for_update()
            .first()
        )
        if d is None:
            raise ValueError("DRIFT_NOT_FOUND")
        if d.status is not DriftStatus.open:
            raise ValueError("DRIFT_NOT_OPEN")
        status_before = d.status.value
        d.status = DriftStatus.acknowledged
        d.acknowledged_by = admin.id
        d.acknowledged_at = datetime.now(UTC)
        d.note = note
        try:
            AdminAuditService.record(
                self._db,
                actor=admin,
                action="anchor.drift_acknowledge",
                target_type="balance_drift",
                target_id=str(d.id),
                before={"status": status_before},
                after={"status": d.status.value},
                reason=note,
                request=request,
            )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        log.info("anchor_drift_acknowledged drift_id=%s admin_id=%s", d.id, admin.id)
        return {
            "id": str(d.id),
            "status": d.status.value,
            "acknowledged_by": str(d.acknowledged_by),
            "acknowledged_at": d.acknowledged_at.isoformat(),
            "note": d.note,
        }

    def list_transfer_reports(
        self,
        *,
        limit: int,
        offset: int,
        status: TransferReportStatus | None = None,
        overdue: bool = False,
        show_recall: bool = False,
    ) -> dict:
        """P2P transfer and money request reports, newest first. Carries the
        reporter and counterparty ids, never names; the note is admin only."""
        from app.db.models.transfer_report import TransferReport

        query = self._db.query(TransferReport)
        if status is not None:
            query = query.filter(TransferReport.status == status)
        if overdue:
            query = query.filter(
                or_(
                    and_(
                        TransferReport.first_response_at.is_(None),
                        TransferReport.status != TransferReportStatus.resolved,
                        TransferReport.sla_due_at < datetime.now(UTC),
                    ),
                    TransferReport.first_response_at > TransferReport.sla_due_at,
                )
            )
        total = query.count()
        rows = (
            query.order_by(TransferReport.created_at.desc(), TransferReport.id.desc())
            .limit(limit)
            .offset(offset)
            .all()
        )
        items = self.transfer_report_items(rows, show_recall=show_recall)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def transfer_report_items(self, rows: list, *, show_recall: bool) -> list[dict]:
        """One list item per report. ``show_recall`` (``recall.decide``) adds
        the case and hold ids and the disputed amount (only a hold sets it);
        support never sees them."""
        from app.db.models.money_request import MoneyRequest

        now = datetime.now(UTC)
        tx_ids = [r.transaction_id for r in rows if r.transaction_id is not None]
        req_ids = [r.money_request_id for r in rows if r.money_request_id is not None]
        txs = (
            {t.id: t for t in self._db.query(Transaction).filter(Transaction.id.in_(tx_ids))}
            if tx_ids
            else {}
        )
        other_refs = [
            (t.meta or {}).get("counterparty_reference")
            for t in txs.values()
            if (t.meta or {}).get("counterparty_reference")
        ]
        owner_by_ref = (
            dict(
                self._db.query(Transaction.reference, Transaction.user_id).filter(
                    Transaction.reference.in_(other_refs)
                )
            )
            if other_refs
            else {}
        )
        requesters = (
            dict(
                self._db.query(MoneyRequest.id, MoneyRequest.requester_id).filter(
                    MoneyRequest.id.in_(req_ids)
                )
            )
            if req_ids
            else {}
        )
        items = []
        for r in rows:
            reference = None
            counterparty_id = None
            if r.transaction_id is not None:
                tx = txs.get(r.transaction_id)
                if tx is not None:
                    reference = tx.reference
                    other_ref = (tx.meta or {}).get("counterparty_reference")
                    counterparty_id = owner_by_ref.get(other_ref) if other_ref else None
            elif r.money_request_id is not None:
                counterparty_id = requesters.get(r.money_request_id)
            items.append(
                {
                    "id": str(r.id),
                    "status": r.status.value,
                    "reason": r.reason.value,
                    "note": r.note,
                    "reporter_user_id": str(r.reporter_user_id),
                    "counterparty_user_id": str(counterparty_id) if counterparty_id else None,
                    "transaction_reference": reference,
                    "money_request_id": str(r.money_request_id) if r.money_request_id else None,
                    "created_at": r.created_at.isoformat(),
                    "resolved_at": r.resolved_at.isoformat() if r.resolved_at else None,
                    "resolved_by": str(r.resolved_by) if r.resolved_by else None,
                    "resolution_note": r.resolution_note,
                    "assigned_to": str(r.assigned_to) if r.assigned_to else None,
                    "sla_due_at": _utc_iso(r.sla_due_at),
                    "sla_overdue": _sla_overdue(r, now),
                    "first_response_at": _utc_iso(r.first_response_at),
                    "resolution_code": r.resolution_code,
                    "hold_id": str(r.hold_id) if show_recall and r.hold_id else None,
                    "case_id": str(r.case_id) if show_recall and r.case_id else None,
                }
            )
            if show_recall:
                items[-1]["disputed_amount"] = (
                    str(Decimal(r.disputed_amount).quantize(Decimal("0.01")))
                    if r.disputed_amount is not None
                    else None
                )
        return items

    def resolve_transfer_report(
        self, *, report_id: str, resolution_note: str, admin: "AdminUser", request=None
    ) -> dict:
        """Close an open report with a note. Moves no money. Raises ValueError
        ``REPORT_NOT_FOUND`` / ``REPORT_NOT_OPEN``."""
        import uuid

        from app.db.models.transfer_report import TransferReport

        try:
            rid = uuid.UUID(report_id)
        except (TypeError, ValueError):
            raise ValueError("REPORT_NOT_FOUND") from None
        r = (
            self._db.query(TransferReport)
            .filter(TransferReport.id == rid)
            .with_for_update()
            .first()
        )
        if r is None:
            raise ValueError("REPORT_NOT_FOUND")
        if r.status is TransferReportStatus.resolved:
            raise ValueError("REPORT_NOT_OPEN")
        from app.services.recall_service import check_plain_resolve  # noqa: PLC0415

        check_plain_resolve(self._db, r, datetime.now(UTC))
        status_before = r.status.value
        r.status = TransferReportStatus.resolved
        r.resolved_by = admin.id
        r.resolved_at = datetime.now(UTC)
        r.resolution_note = resolution_note
        r.first_response_at = r.first_response_at or r.resolved_at
        try:
            AdminAuditService.record(
                self._db,
                actor=admin,
                action="transfer_report.resolve",
                target_type="transfer_report",
                target_id=str(r.id),
                before={"status": status_before},
                after={"status": r.status.value},
                reason=resolution_note,
                request=request,
            )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        log.info("transfer_report_resolved report_id=%s admin_id=%s", r.id, admin.id)
        notify_user(self._db, r.reporter_user_id, "transfer_report_resolved")
        return {
            "id": str(r.id),
            "status": r.status.value,
            "resolved_by": str(r.resolved_by),
            "resolved_at": r.resolved_at.isoformat(),
            "resolution_note": r.resolution_note,
        }

    def list_anchor_review(
        self, *, limit: int, offset: int, status: AnchorAccountStatus | None = None
    ) -> dict:
        """Anchor accounts needing attention (KYC rejected / error / phone
        re-verify), newest first. No decryption: rows carry no BVN data."""
        statuses = (
            [status]
            if status
            else [
                AnchorAccountStatus.kyc_rejected,
                AnchorAccountStatus.kyc_error,
                AnchorAccountStatus.phone_reverify,
            ]
        )
        query = self._db.query(AnchorAccount).filter(AnchorAccount.status.in_(statuses))
        total = query.count()
        rows = (
            query.order_by(AnchorAccount.updated_at.desc(), AnchorAccount.id.desc())
            .limit(limit)
            .offset(offset)
            .all()
        )
        items = [
            {
                "user_id": str(a.user_id),
                "status": a.status.value,
                "customer_id": a.customer_id,
                "rejection_reason": a.rejection_reason,
                "last_error": a.last_error,
                "attempts": a.attempts,
                "updated_at": a.updated_at.isoformat() if a.updated_at else None,
            }
            for a in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def get_user_detail(self, *, user_id: str) -> dict | None:
        """Full profile payload for one user — profile + wallet + referral
        + the 10 most-recent transactions.

        Returns None when the id is unknown OR not a valid UUID so the
        endpoint maps both to a clean 404 (never a 500). PII is returned in
        FULL — admin is a trusted surface.
        """
        import uuid

        from app.services.wallet_service import live_cap_value as _live_cap

        try:
            uid = uuid.UUID(user_id)
        except (TypeError, ValueError):
            return None
        u = self._db.query(User).filter(User.id == uid).first()
        if u is None:
            return None
        w = self._db.query(Wallet).filter(Wallet.user_id == uid).first()
        recent = (
            self._db.query(Transaction)
            .filter(Transaction.user_id == uid)
            .order_by(Transaction.created_at.desc())
            .limit(10)
            .all()
        )
        referred_count = self._db.query(User).filter(User.referred_by_user_id == uid).count()
        return {
            "id": str(u.id),
            "full_name": u.full_name,
            "email": u.email,
            "phone": u.phone,
            "anchor": self._anchor_block(u),
            "migration": self._migration_block(uid),
            "kyc_tier": u.kyc_level.numeric,
            "email_verified": u.email_verified,
            "phone_verified": u.is_phone_verified,
            "status": "deleted" if u.deleted_at else ("active" if u.is_active else "disabled"),
            # AML Task 5a: the state only; the internal reason and history are
            # on GET /admin/users/{id}/access (users.restrict, need to know).
            "access_state": u.access_state.value,
            "access_changed_at": (
                u.access_changed_at.isoformat() if u.access_changed_at else None
            ),
            "created_at": u.created_at.isoformat(),
            "wallet_balance": f"{(w.balance if w else 0):.2f}",
            # The tier's cap now; the stored column lags until a credit lands.
            "wallet_cap": f"{_live_cap(u.kyc_level):.2f}",
            "referral": {"code": u.referral_code, "referred_count": referred_count},
            "recent_transactions": [
                {
                    "reference": t.reference,
                    "type": t.type.value,
                    "status": t.status.value,
                    "amount": f"{t.amount:.2f}",
                    "created_at": t.created_at.isoformat(),
                }
                for t in recent
            ],
        }

    async def update_user(
        self,
        *,
        user_id: str,
        patch: dict,
        actor: "AdminUser",
        token_store: "TokenStore",
        request=None,
    ) -> dict:
        """Edit a user's basic identity fields (name / email / phone).

        Trusted admin surface, so email/phone changes apply WITHOUT the OTP
        step the self-service flows require. Side effects mirror the user's
        own verified-change paths:

          * ``email`` change -> ``email_verified = False`` (must re-verify).
          * ``phone`` change -> ``is_phone_verified = False`` + stamp
            ``tokens_revoked_at`` + ``token_store.revoke_all`` so every
            outstanding access/refresh token for that user dies. The user is
            effectively signed out (mirrors ``confirm_phone_change``).

        Raises ``ValueError`` with a stable code the endpoint maps to HTTP:
          NO_FIELDS -> 400, USER_NOT_FOUND -> 404,
          EMAIL_ALREADY_IN_USE / PHONE_ALREADY_IN_USE -> 409,
          INVALID_PHONE -> 422.

        Returns the fresh ``get_user_detail`` dict (same shape as
        ``GET /admin/users/{id}``) so the FE can replace its state directly.

        Audit: emits one structured ``log.info`` line with the actor id/email,
        the target id, and the LIST OF CHANGED FIELD NAMES only — never the
        new email/phone VALUES (PII stays out of the ops log stream).
        """
        import uuid

        _editable = ("full_name", "email", "phone")
        if not any(patch.get(f) is not None for f in _editable):
            raise ValueError("NO_FIELDS")

        try:
            uid = uuid.UUID(user_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("USER_NOT_FOUND") from exc
        user = self._db.query(User).filter(User.id == uid).first()
        if user is None:
            raise ValueError("USER_NOT_FOUND")

        changed: list[str] = []
        revoke_tokens = False
        audit_before: dict = {}
        audit_after: dict = {}

        if patch.get("full_name") is not None:
            new_name = patch["full_name"].strip()
            if new_name != user.full_name:
                audit_before["full_name"], audit_after["full_name"] = user.full_name, new_name
                user.full_name = new_name
                changed.append("full_name")

        if patch.get("email") is not None:
            new_email = normalize_email(patch["email"])
            if new_email != user.email:
                collision = (
                    self._db.query(User).filter(User.email == new_email, User.id != user.id).first()
                )
                if collision is not None:
                    raise ValueError("EMAIL_ALREADY_IN_USE")
                audit_before["email"], audit_after["email"] = user.email, new_email
                user.email = new_email
                user.email_verified = False
                # The email is the account's identity anchor for biometric
                # sign in: a changed email must not keep a device key.
                delete_biometric_key(self._db, user.id)
                changed.append("email")

        if patch.get("phone") is not None:
            try:
                new_phone = normalize_to_e164(patch["phone"])
            except InvalidPhoneFormat as exc:
                raise ValueError("INVALID_PHONE") from exc
            if new_phone != user.phone:
                collision = (
                    self._db.query(User).filter(User.phone == new_phone, User.id != user.id).first()
                )
                if collision is not None:
                    raise ValueError("PHONE_ALREADY_IN_USE")
                audit_before["phone"], audit_after["phone"] = user.phone, new_phone
                user.phone = new_phone
                user.is_phone_verified = False
                # Rotating the phone invalidates every live session: stamp the
                # access-token gate and nuke the refresh keyspace (below, after
                # commit) exactly as confirm_phone_change does.
                user.tokens_revoked_at = datetime.now(UTC)
                delete_biometric_key(self._db, user.id)
                revoke_tokens = True
                changed.append("phone")

        # PII values are masked (plus a short hash) by the audit service.
        try:
            AdminAuditService.record(
                self._db,
                actor=actor,
                action="user.update",
                target_type="user",
                target_id=str(user.id),
                before=audit_before,
                after=audit_after,
                reason=patch.get("reason"),
                request=request,
            )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise

        # Refresh-token revocation is a Redis side effect — run it AFTER the
        # DB commit so a rollback never leaves tokens killed for an un-applied
        # change (same ordering as AuthService.confirm_phone_change).
        if revoke_tokens:
            await token_store.revoke_all(user_id=str(user.id))

        # Audit: field NAMES only, never the new email/phone values (PII).
        log.info(
            "admin_user_update actor_id=%s actor_email=%s target_user_id=%s changed_fields=%s",
            actor.id,
            actor.email,
            str(user.id),
            changed,
        )

        return self.get_user_detail(user_id=str(user.id))

    async def requery_transaction(
        self,
        *,
        reference: str,
        actor_admin_id,
        bill_provider: "BillProvider",
        payment_provider: "PaymentProvider",
        actor: "AdminUser | None" = None,
        request=None,
    ) -> dict | None:
        """On-demand provider re-poll for a STUCK transaction — the ops
        counterpart of the periodic reconcile sweep.

        Returns a small dict the endpoint serializes:
        ``{"reference", "status", "requeried"}``; ``None`` when the
        reference is unknown (endpoint maps to 404).

        Behaviour mirrors the reconcile tasks EXACTLY:

          * Terminal tx (success/failed/refund_*) → no-op, ``requeried=False``,
            provider NOT called. (Same final-state set the reconcile sweeps
            skip — there's nothing to re-poll.)
          * Bill tx (airtime/data/electricity/cable/flight) → ``BillProvider.
            requery(request_id=reference)`` then re-lock the row and apply via
            ``BillService.apply_provider_result`` — the same call
            ``_reconcile_bills`` makes. delivered→success(+partial refund),
            failed→refund+credit+failed, pending→unchanged.
          * wallet_funding tx → Paystack ``verify`` on the linked Payment +
            ``_claim_payment``-style lock + wallet credit + transition, exactly
            as ``_reconcile``. No refund on failure: a declined card never took
            money (wallet_funding is intentionally OUT of REFUNDABLE_ON_FAILURE).

        We deliberately OMIT the batch-only bookkeeping (defer counters,
        permanent-attempts escalation, the abandoned→leave-pending sweep
        cadence): those only make sense across a periodic loop. The state
        transitions and refund path are identical to the sweep.

        Every call writes one audit ``TransactionEvent`` (``reason=
        "admin_requery"``, ``context={"actor_admin_user_id": ...}``) — even
        the terminal no-op and the still-pending paths — so ops can see
        "an admin re-polled this and here's what happened".
        """
        # Lazy imports: keep the admin_service import graph lean (these pull
        # the bill/wallet/tx service stack + redis types) and avoid a circular
        # import with app.api.deps (which imports AdminService transitively).
        from app.api.deps import get_redis
        from app.db.models._enums import TransactionType as _TxType
        from app.db.models.payment import PaymentStatus as _PayStatus
        from app.services.bill_service import BillService
        from app.services.transaction_service import TransactionService
        from app.services.wallet_service import WalletService

        tx = self._db.query(Transaction).filter(Transaction.reference == reference).first()
        if tx is None:
            return None

        actor_ctx = {"actor_admin_user_id": str(actor_admin_id)}

        # Terminal states — nothing to re-poll. No-op (matches the
        # _TX_FINAL_STATES skip in both reconcile tasks). We still audit.
        if tx.status not in _PENDING:
            self._write_audit(
                tx,
                reason="admin_requery",
                context={
                    **actor_ctx,
                    "requeried": False,
                    "status": tx.status.value,
                },
            )
            self._audit_requery(
                actor, request, tx, status_before=tx.status.value,
                status_after=tx.status.value, requeried=False,
            )
            return {
                "reference": tx.reference,
                "status": tx.status.value,
                "requeried": False,
            }

        status_before = tx.status.value
        # Audit FIRST and commit before any provider call or money move (nothing
        # is locked yet, so the chain lock is held only for this insert): a
        # requery can never happen without a record. The outcome row below
        # follows in the final commit.
        try:
            if actor is not None:
                AdminAuditService.record(
                    self._db,
                    actor=actor,
                    action="transaction.requery",
                    target_type="transaction",
                    target_id=tx.reference,
                    before={"status": status_before},
                    after={"requeried": True},
                    request=request,
                )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise
        tx_svc = TransactionService(db=self._db)
        wallet_svc = WalletService(db=self._db)

        if tx.type == _TxType.wallet_funding:
            new_status = await self._requery_funding(
                tx=tx,
                payment_provider=payment_provider,
                tx_svc=tx_svc,
                wallet_svc=wallet_svc,
                pay_status=_PayStatus,
            )
        else:
            bill_svc = BillService(
                db=self._db,
                tx_svc=tx_svc,
                wallet_svc=wallet_svc,
                provider=bill_provider,
                redis=get_redis(),
            )
            new_status = await self._requery_bill(
                tx=tx,
                bill_provider=bill_provider,
                bill_svc=bill_svc,
            )

        self._write_audit(
            tx,
            reason="admin_requery",
            context={
                **actor_ctx,
                "requeried": True,
                "status": new_status,
            },
        )
        self._audit_requery(
            actor, request, tx, status_before=status_before,
            status_after=new_status, requeried=True, action="transaction.requery_result",
        )
        return {
            "reference": tx.reference,
            "status": new_status,
            "requeried": True,
        }

    def _audit_requery(
        self, actor, request, tx: Transaction, *, status_before: str,
        status_after: str, requeried: bool, action: str = "transaction.requery",
    ) -> None:
        """Final commit of a requery, carrying the admin audit row. The provider
        outcome itself is applied (and committed) by the shared reconcile path
        before this point; this row is the record that an admin triggered it."""
        try:
            if actor is not None:
                AdminAuditService.record(
                    self._db,
                    actor=actor,
                    action=action,
                    target_type="transaction",
                    target_id=tx.reference,
                    before={"status": status_before},
                    after={"status": status_after, "requeried": requeried},
                    request=request,
                )
            self._db.commit()
        except Exception:
            self._db.rollback()
            raise

    async def _requery_bill(self, *, tx: Transaction, bill_provider, bill_svc) -> str:
        """Mirror of _reconcile_bills for a single tx: requery → re-lock →
        skip-if-terminal → apply_provider_result. Returns the resulting
        status string."""
        from app.db.models._enums import TransactionType as _TxType
        from app.services.bill_service import _TX_FINAL_STATES

        if tx.type is _TxType.gift_card:
            return await self._requery_gift_card(tx=tx, bill_svc=bill_svc)
        if tx.type in (_TxType.betting_funding, _TxType.epin):
            return await self._requery_gift_card(tx=tx, bill_svc=bill_svc, bills=True)

        result = await bill_provider.requery(request_id=tx.reference)

        # Re-fetch under a row-lock. A webhook / sweep may have finalized the
        # tx between our SELECT and now — applying blind would race them or
        # raise InvalidStateTransition. Same guard the sweep uses.
        self._db.expire(tx)
        locked = self._db.execute(
            select(Transaction)
            .where(Transaction.id == tx.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        if locked.status in _TX_FINAL_STATES:
            return locked.status.value

        bill_svc.apply_provider_result(tx=locked, amount=locked.amount, result=result)
        return locked.status.value

    async def _requery_gift_card(self, *, tx: Transaction, bill_svc, bills: bool = False) -> str:
        """Ask Sogo and apply the answer. Read-only on 404 (never replay or
        refund from the admin path: spec 5.7). ``bills=True`` for betting and
        ePIN orders: looked up through the bills transaction endpoint and
        finalised by ``SogoBillFinaliser`` (no gift card codes to fetch)."""
        from app.core.logger import log
        from app.integrations.sogo.errors import (
            SogoNotFound,
            SogoPermanentError,
            SogoTemporaryError,
        )
        from app.integrations.sogo.factory import select_sogo_client
        from app.services.bill_service import _TX_FINAL_STATES
        from app.services.gift_card_service import GiftCardFinaliser
        from app.services.sogo_bill_finaliser import SogoBillFinaliser
        from app.workers.tasks.gift_card_tasks import (
            _sync_redis,
            fetch_gift_card_codes_impl,
        )

        meta = tx.meta or {}
        lookup = meta.get("sogo_reference") or meta.get("sogo_idempotency_key")
        if not lookup:
            return tx.status.value
        sogo = select_sogo_client()
        reference = tx.reference
        self._db.commit()  # no row lock across the Sogo call
        try:
            if bills:
                by_key = not meta.get("sogo_reference")
                stx = await sogo.get_bill_transaction(lookup, by_key=by_key)
            else:
                stx = await sogo.get_transaction(lookup)
        except SogoNotFound:
            return tx.status.value
        except (SogoTemporaryError, SogoPermanentError) as exc:
            log.warning("admin requery gift card: sogo error ref=%s err=%s", reference, exc)
            return tx.status.value

        self._db.expire(tx)
        locked = self._db.execute(
            select(Transaction)
            .where(Transaction.id == tx.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        if locked.status in _TX_FINAL_STATES:
            return locked.status.value
        fin_cls = SogoBillFinaliser if bills else GiftCardFinaliser
        fin = fin_cls(self._db, bill_svc._tx, bill_svc._wallet, bill_svc)
        from app.services.wallet_service import InsufficientBalance, KycCapExceeded

        try:
            fin.apply_sogo_status(locked, stx.status, sogo_reference=stx.reference, source="admin")
        except (KycCapExceeded, InsufficientBalance) as exc:
            # The refund credit raised before committing: nothing landed. Leave
            # the tx as it was; ops raises the cap and requeries again.
            self._db.rollback()
            log.warning("admin requery gift card: refund deferred ref=%s err=%s", reference, exc)
            self._db.expire(tx)
            return tx.status.value
        if (
            locked.status is TransactionStatus.success
            and (locked.meta or {}).get("codes_status") == "pending"
        ):
            redis = _sync_redis()
            try:
                await fetch_gift_card_codes_impl(self._db, reference, sogo, redis)
            finally:
                redis.close()
            self._db.expire(locked)
        return locked.status.value

    async def _requery_funding(
        self, *, tx: Transaction, payment_provider, tx_svc, wallet_svc, pay_status
    ) -> str:
        """Mirror of _reconcile for a single wallet_funding tx: verify the
        linked Payment, claim it pending→success/failed, credit + transition
        on success, transition-failed (no refund) on failure. Returns the
        resulting status string."""
        payment = self._db.query(Payment).filter(Payment.transaction_id == tx.id).first()
        if payment is None:
            # No payment row to verify against — leave the tx untouched.
            return tx.status.value

        v = await payment_provider.verify(reference=payment.provider_reference)

        from app.services.wallet_service import (
            InsufficientBalance,
            KycCapExceeded,
            WalletProviderChanged,
        )

        if v.status == "success":
            if not self._claim_payment(payment.id, pay_status.success, pay_status):
                return tx.status.value
            if v.authorization is not None:
                payment.method = v.authorization.channel
                payment.last4 = v.authorization.last4
                payment.bank_name = v.authorization.bank
            if is_card_funding_on_anchor(self._db, tx):
                # L2: never credit the mirror of an Anchor wallet.
                flag_card_funding_on_anchor(self._db, tx, tx_svc, source="admin_requery")
                self._db.refresh(tx)
                return tx.status.value
            try:
                wallet_svc.credit(
                    user_id=tx.user_id,
                    amount=tx.amount,
                    expected_provider=WalletProvider.paystack,
                )
            except WalletProviderChanged:
                flag_card_funding_on_anchor(self._db, tx, tx_svc, source="admin_requery")
                self._db.refresh(tx)
                return tx.status.value
            except (KycCapExceeded, InsufficientBalance):
                # Domain exception on an otherwise-valid funding — defer,
                # exactly as _reconcile does. The credit raised BEFORE its
                # internal commit, so the uncommitted Payment claim is
                # reverted by this rollback; Payment stays pending for a
                # later retry (ops may raise the user's cap meanwhile). We
                # do NOT credit, do NOT transition, do NOT 500 — return the
                # tx's current (unchanged) status as "could not resolve now".
                self._db.rollback()
                return tx.status.value
            tx_svc.transition(
                tx,
                to_status=TransactionStatus.success,
                reason="admin_requery.verify.success",
            )
        elif v.status == "failed":
            if not self._claim_payment(payment.id, pay_status.failed, pay_status):
                return tx.status.value
            tx_svc.transition(
                tx,
                to_status=TransactionStatus.failed,
                reason="admin_requery.verify.failed",
            )
            # No refund: wallet_funding is intentionally OUT of
            # REFUNDABLE_ON_FAILURE — a declined card never took money.
        # abandoned / unknown → leave pending, no transition.

        self._db.refresh(tx)
        return tx.status.value

    def _claim_payment(self, payment_id, target_status, pay_status) -> bool:
        """Atomically flip Payment.status pending → target under a row-lock.
        Returns True if this call won the race (mirrors reconcile's
        _claim_payment); a no-op if a concurrent webhook already mutated it."""
        locked = self._db.query(Payment).filter(Payment.id == payment_id).with_for_update().one()
        if locked.status != pay_status.pending:
            return False
        locked.status = target_status
        return True

    def _write_audit(self, tx: Transaction, *, reason: str, context: dict) -> None:
        """Audit row on the tx. from_status==to_status (placeholder): the
        real state transitions write their own events via TransactionService;
        this row records that an admin re-polled and the outcome."""
        self._db.add(
            TransactionEvent(
                transaction_id=tx.id,
                from_status=tx.status,
                to_status=tx.status,
                reason=reason,
                context=context,
            )
        )
