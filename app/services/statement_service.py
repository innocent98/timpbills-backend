"""Account statements: the caller's own transactions for a date range as CSV or PDF.

Generated on request, in memory, and never stored: there is no file to leak or
expire. Bounded two ways (366 days, MAX_ROWS rows) so one request cannot build
an unbounded document. Only a whitelist of meta keys is read (names, bank,
narration, plan), never tokens, PINs or delivered items. Every text cell is
neutralised against spreadsheet formula injection. Rows are the caller's own
(``user_id`` filter); the migration row and savings pocket moves are never
listed (no money entered or left the account).
"""

import csv
import io
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models._enums import POCKET_TX_TYPES
from app.db.models._enums import TransactionStatus as S
from app.db.models._enums import TransactionType as T
from app.db.models.anchor_account import AnchorAccount
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.utils.simple_pdf import SimplePdf

LAGOS = ZoneInfo("Africa/Lagos")
MAX_DAYS = 366
MAX_ROWS = 5000
# Dates outside this window cannot hold a transaction; refusing them also keeps
# the datetime arithmetic below clear of the calendar's ends.
_EARLIEST = date(2000, 1, 1)
_LATEST = date(2100, 1, 1)
LIST_MONTHS = 12

_LABELS = {
    T.wallet_funding: "Wallet funding",
    T.airtime: "Airtime",
    T.data: "Data",
    T.electricity: "Electricity",
    T.cable: "Cable TV",
    T.flight: "Flight",
    T.refund: "Refund",
    T.education: "Education",
    T.international_airtime: "International airtime",
    T.gift_card: "Gift card",
    T.betting_funding: "Betting funding",
    T.epin: "ePIN",
    T.reward: "Reward",
    T.reward_clawback: "Reward reversal",
    T.p2p_sent: "Transfer sent",
    T.p2p_received: "Transfer received",
    T.bank_transfer: "Bank transfer",
    T.transfer_fee: "Transfer fee",
    T.levy: "Levy",
    T.card_fee: "Card fee",
    T.card_funding: "Added to card",
    T.card_unfunding: "Moved from card",
}
_CREDITS = {
    T.wallet_funding,
    T.p2p_received,
    T.reward,
    T.refund,
    T.card_unfunding,
}
# Never listed: the balance migration (internal) and savings pocket moves (no
# money entered or left the account; decision P15).
_NOT_LISTED = (T.migration, *sorted(POCKET_TX_TYPES, key=lambda t: t.value))
# Totals: what the app calls money in / out. Refund credits and failed or
# refunded originals are listed but left out of the totals (they cancel out).
_TOTAL_CREDITS = {T.wallet_funding, T.p2p_received, T.reward}
_TOTAL_DEBIT_STATUSES = {S.pending, S.processing, S.success, S.refund_failed}
_CSV_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")


class StatementTooLarge(Exception):
    """More than MAX_ROWS transactions in the range."""


class RangeInvalid(ValueError):
    """to before from, or longer than MAX_DAYS."""


@dataclass(frozen=True)
class Row:
    when: str
    reference: str
    type_label: str
    description: str
    status: str
    credit: Decimal | None
    debit: Decimal | None


def _clean(value: object, limit: int = 80) -> str:
    text = "".join(" " if (ord(c) < 32 or ord(c) == 127) else c for c in str(value or ""))
    return " ".join(text.split())[:limit]


def _describe(tx: Transaction) -> str:
    m = tx.meta if isinstance(tx.meta, dict) else {}
    note = _clean(m.get("narration"), 100)
    if tx.type == T.p2p_sent:
        base = f"To {_clean(m.get('recipient_name')) or 'Timpbills user'}"
    elif tx.type == T.p2p_received:
        base = f"From {_clean(m.get('sender_name')) or 'Timpbills user'}"
    elif tx.type == T.bank_transfer:
        who = _clean(m.get("account_name")) or "bank account"
        bank = _clean(m.get("bank_name"))
        base = f"To {who}" + (f", {bank}" if bank else "")
    else:
        base = _LABELS.get(tx.type, tx.type.value)
        plan = _clean(m.get("plan_name"))
        if plan and tx.type in (T.data, T.cable, T.education, T.gift_card, T.epin):
            base = f"{base}: {plan}"
    return f"{base}: {note}" if note and tx.type in (T.p2p_sent, T.p2p_received, T.bank_transfer) else base


def _csv_safe(text: str) -> str:
    return "'" + text if text.startswith(_CSV_DANGEROUS) else text


def _row(tx: Transaction) -> Row:
    when = tx.created_at
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    credit = tx.amount if tx.type in _CREDITS else None
    debit = None if tx.type in _CREDITS else tx.amount
    return Row(
        when=when.astimezone(LAGOS).strftime("%Y-%m-%d %H:%M"),
        reference=tx.reference,
        type_label=_LABELS.get(tx.type, tx.type.value),
        description=_describe(tx),
        status=tx.status.value,
        credit=Decimal(credit) if credit is not None else None,
        debit=Decimal(debit) if debit is not None else None,
    )


def _money(v: Decimal | None) -> str:
    return "" if v is None else str(Decimal(v).quantize(Decimal("0.01")))


def month_bounds(period_start: date) -> tuple[date, date]:
    nxt = (period_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return period_start, nxt - timedelta(days=1)


class StatementService:
    def __init__(self, db: Session, *, now: datetime | None = None) -> None:
        self._db = db
        self._now = now

    def _today(self) -> date:
        return (self._now or datetime.now(UTC)).astimezone(LAGOS).date()

    # list ---------------------------------------------------------------

    def months(self, user_id) -> list[dict]:
        """Months from the user's first transaction to now, newest first, at most
        LIST_MONTHS. The running month is listed with ``ready: false`` (partial)."""
        first = (
            self._db.query(func.min(Transaction.created_at))
            .filter(Transaction.user_id == user_id, Transaction.type.notin_(_NOT_LISTED))
            .scalar()
        )
        if first is None:
            return []
        if first.tzinfo is None:
            first = first.replace(tzinfo=UTC)
        today = self._today()
        cursor = today.replace(day=1)
        earliest = first.astimezone(LAGOS).date().replace(day=1)
        out: list[dict] = []
        while cursor >= earliest and len(out) < LIST_MONTHS:
            start, end = month_bounds(cursor)
            period = cursor.strftime("%Y-%m")
            out.append(
                {
                    "id": period,
                    "period": period,
                    "from": start.isoformat(),
                    "to": end.isoformat(),
                    "ready": end < today,
                }
            )
            cursor = (cursor - timedelta(days=1)).replace(day=1)
        return out

    # build --------------------------------------------------------------

    def rows(self, user_id, start: date, end: date) -> list[Row]:
        days = (end - start).days + 1
        if days < 1 or days > MAX_DAYS or start < _EARLIEST or end > _LATEST:
            raise RangeInvalid()
        lo = datetime(start.year, start.month, start.day, tzinfo=LAGOS).astimezone(UTC)
        nxt = end + timedelta(days=1)
        hi = datetime(nxt.year, nxt.month, nxt.day, tzinfo=LAGOS).astimezone(UTC)
        txs = (
            self._db.query(Transaction)
            .filter(
                Transaction.user_id == user_id,
                Transaction.type.notin_(_NOT_LISTED),
                Transaction.created_at >= lo,
                Transaction.created_at < hi,
            )
            .order_by(Transaction.created_at.asc(), Transaction.reference.asc())
            .limit(MAX_ROWS + 1)
            .all()
        )
        if len(txs) > MAX_ROWS:
            raise StatementTooLarge()
        return [(_row(t), t) for t in txs]  # type: ignore[misc]

    @staticmethod
    def _totals(pairs) -> tuple[Decimal, Decimal]:
        credits = debits = Decimal("0.00")
        for row, tx in pairs:
            if tx.type in _TOTAL_CREDITS and tx.status == S.success:
                credits += tx.amount
            elif tx.type not in _CREDITS and tx.status in _TOTAL_DEBIT_STATUSES:
                debits += tx.amount
        return credits, debits

    def csv(self, pairs) -> bytes:
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\r\n")
        w.writerow(["Date", "Reference", "Type", "Description", "Status", "Credit", "Debit"])
        for row, _tx in pairs:
            w.writerow(
                [
                    row.when,
                    _csv_safe(row.reference),
                    row.type_label,
                    _csv_safe(row.description),
                    row.status,
                    _money(row.credit),
                    _money(row.debit),
                ]
            )
        credits, debits = self._totals(pairs)
        w.writerow([])
        w.writerow(["Total credits", _money(credits)])
        w.writerow(["Total debits", _money(debits)])
        return buf.getvalue().encode("utf-8")

    def pdf(self, user: User, pairs, start: date, end: date) -> bytes:
        acct = (
            self._db.query(AnchorAccount.account_number)
            .filter(AnchorAccount.user_id == user.id)
            .scalar()
        )
        created = datetime.now(UTC).astimezone(LAGOS).strftime("%Y-%m-%d %H:%M")
        # Title, customer block and column headings repeat on every page.
        pdf = SimplePdf(
            header=[
                "Timpbills",
                "Account statement",
                "",
                f"Name:     {_clean(user.full_name, 60)}",
                f"Account:  {acct or '-'}",
                f"Period:   {start.isoformat()} to {end.isoformat()}  (Africa/Lagos)",
                f"Created:  {created}",
                "",
                f"{'Date':<16} {'Reference':<22} {'Description':<30} {'Status':<10} {'Credit':>11} {'Debit':>11}",
                "-" * 105,
            ]
        )
        for row, _tx in pairs:
            pdf.line(
                f"{row.when:<16} {row.reference[:22]:<22} {row.description[:30]:<30} "
                f"{row.status[:10]:<10} {_money(row.credit):>11} {_money(row.debit):>11}"
            )
        credits, debits = self._totals(pairs)
        pdf.line("-" * 105)
        pdf.line(f"Total credits: {_money(credits)}    Total debits: {_money(debits)}")
        pdf.line("Totals leave out failed and refunded transactions and refund credits.")
        pdf.line(f"{len(pairs)} transaction(s).")
        return pdf.render()
