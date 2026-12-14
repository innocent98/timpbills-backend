# mypy: disable-error-code="arg-type,assignment,no-any-return,var-annotated,call-overload,union-attr"
# (legacy untyped Column models: every attribute reads as Column[...] without a plugin)
"""Earn program (C4): weekly tasks, referral milestones, the referral transfer
trigger, and the ``GET /earn`` view.

Plan section 8.1 and 8.4. Everything a user earns here lands in the Earn pot as
an ``earnings`` row (``task`` or ``milestone``) and leaves it only through
``POST /earn/move`` (C3). Referral rewards themselves are still paid by the
existing referral service straight to the wallet.

Copy follows the rules: every line of text the screen shows about rates and
rewards is generated here from ``cashback_rules`` and the live settings, so the
app never promises more than the engine pays.

* **Tasks** (``TASKS_ENABLED``): a fixed list, reset every Lagos Monday 00:00,
  each claimable once a week. A task whose feature does not exist yet (Night
  Shield, savings pockets) is not listed. Abuse controls: the user's BVN is
  verified and the account is at least 24 hours old; "Make your first transfer"
  counts only a transfer this week to someone else (another Timpbills user, or a
  bank account whose name is not the user's own).
* **Milestones** (``TASKS_ENABLED``, bonus money): a bonus into the pot when the
  number of qualified referrals reaches each milestone. Idempotent on
  ``source_reference = "referrals:<count>"``.
* **Referral transfer trigger**: the handoff qualifies a friend on a first
  transfer of ₦5,000 or more within 30 days. AppSetting ``REFERRAL_TRIGGER``
  picks ``bill`` (today's rule, the default), ``transfer`` or ``both``. The
  transfer trigger runs from the hourly Earn sweep, so no transfer path changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logger import log
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.earning import CashbackRule, Earning, EarningKind, EarningStatus
from app.db.models.referral import Referral, ReferralStatus
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services.app_setting_service import AppSettingService
from app.services.earn_service import EarnService
from app.services.recall_reference import is_return, not_return

_LAGOS = ZoneInfo("Africa/Lagos")
_ZERO = Decimal("0")
TRANSFER_TYPES = (TransactionType.p2p_sent, TransactionType.bank_transfer)
# Referrals whose referrer reward was paid: they count toward milestones.
QUALIFIED_STATUSES = (ReferralStatus.credited, ReferralStatus.referee_cap_pending)
DEFAULT_MILESTONES = "3:3000,5:5000,10:15000"
TASK_MIN_ACCOUNT_AGE = timedelta(hours=24)
DEFAULT_TASK_MIN_TRANSFER = Decimal("1000")
# Milestone bonuses count friends who joined from this Lagos date on, so turning
# TASKS_ENABLED on does not pay bonuses for referrals made before the launch.
DEFAULT_MILESTONES_FROM = "2026-12-10"


def naira(d: Decimal | int | str) -> str:
    """₦1,000 or ₦17.50: whole naira without kobo, otherwise two decimals."""
    d = Decimal(str(d))
    if d == d.to_integral_value():
        return f"₦{int(d):,}"
    return f"₦{d:,.2f}"


def money(d: Decimal | int | str) -> str:
    return f"{Decimal(str(d)):.2f}"


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


# ── weeks ────────────────────────────────────────────────────────────────


def lagos_week(now: datetime | None = None) -> tuple[str, datetime, datetime]:
    """``(week_key, start_utc, end_utc)`` of the Lagos week (Monday 00:00)."""
    local = (_aware(now) or datetime.now(UTC)).astimezone(_LAGOS)
    monday = local.date() - timedelta(days=local.weekday())
    year, week, _ = monday.isocalendar()
    start = datetime.combine(monday, time(), tzinfo=_LAGOS).astimezone(UTC)
    return f"{year}-W{week:02d}", start, start + timedelta(days=7)


# ── tasks ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TaskDef:
    id: str
    title: str
    reward: Decimal
    available: bool  # the feature the task points at exists


TASKS: tuple[TaskDef, ...] = (
    TaskDef("night_shield", "Turn on Night Shield", Decimal("100"), available=False),
    TaskDef("first_transfer", "Make your first transfer", Decimal("50"), available=True),
    TaskDef("pocket", "Create a savings pocket", Decimal("100"), available=False),
)
TASKS_BY_ID = {t.id: t for t in TASKS}


class TaskError(Exception):
    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(code)
        self.code, self.message, self.status = code, message, status


def _name_words(name: str | None) -> frozenset[str]:
    return frozenset(
        w for w in "".join(c if c.isalnum() else " " for c in (name or "").upper()).split() if w
    )


def _shares_name(account_name: str | None, full_name: str | None) -> bool:
    """True when a bank account name looks like this person's name: it shares
    two of their name words (or all of them, for a one word name). A middle
    name or a reordered name still matches."""
    own = _name_words(full_name)
    to_name = _name_words(account_name)
    return bool(to_name) and len(to_name & own) >= min(2, len(own) or 1)


def _counterparty(db: Session, tx: Transaction) -> UUID | None:
    row = (
        db.query(AnchorBookTransfer.counterparty_user_id)
        .filter(
            AnchorBookTransfer.transaction_id == tx.id,
            AnchorBookTransfer.counterparty_user_id.isnot(None),
        )
        .first()
    )
    return row[0] if row else None


def is_transfer_to_someone_else(
    db: Session, user: User, tx: Transaction, *, not_to: User | None = None
) -> bool:
    """A P2P send to another user (BVNs are unique per user, so another user is
    another BVN), or a bank transfer to an account that does not carry the
    user's own name. With ``not_to`` (the referrer), a transfer to that person
    does not count either, so a referrer and a friend cannot pass the same
    money back and forth to qualify a referral. A forced reversal (AML Task 9)
    is not a transfer the user made."""
    if is_return(tx.reference):
        return False
    if tx.type is TransactionType.p2p_sent:
        other = _counterparty(db, tx)
        return other is not None and other != user.id and (not_to is None or other != not_to.id)
    if tx.type is TransactionType.bank_transfer:
        name = (tx.meta or {}).get("account_name")
        if not _name_words(name) or _shares_name(name, user.full_name):
            return False
        return not_to is None or not _shares_name(name, not_to.full_name)
    return False


class EarnProgram:
    def __init__(self, db: Session, settings_svc: AppSettingService | None = None) -> None:
        self._db = db
        self._settings = settings_svc or AppSettingService(db=db, ttl_seconds=60)

    # tasks ----------------------------------------------------------------

    def _eligible(self, user: User, now: datetime) -> TaskError | None:
        if user.bvn_bidx is None:
            return TaskError("EARN_TASK_NOT_ELIGIBLE", "Verify your BVN to earn task rewards.", 422)
        created = _aware(user.created_at)
        if created is not None and now - created < TASK_MIN_ACCOUNT_AGE:
            return TaskError(
                "EARN_TASK_NOT_ELIGIBLE",
                "Task rewards start 24 hours after you open your account.",
                422,
            )
        return None

    def task_min_transfer(self) -> Decimal:
        return self._settings.get_decimal(
            "EARN_TASK_MIN_TRANSFER_NAIRA", default=DEFAULT_TASK_MIN_TRANSFER
        )

    def _task_done(self, user: User, task: TaskDef, start: datetime, end: datetime) -> bool:
        if task.id != "first_transfer":
            return False
        txs = (
            self._db.query(Transaction)
            .filter(
                Transaction.user_id == user.id,
                Transaction.type.in_(TRANSFER_TYPES),
                Transaction.status == TransactionStatus.success,
                Transaction.amount >= self.task_min_transfer(),
                Transaction.created_at >= start,
                Transaction.created_at < end,
                not_return(Transaction.reference),
            )
            .all()
        )
        return any(is_transfer_to_someone_else(self._db, user, t) for t in txs)

    def _claimed(self, user_id: UUID, week_key: str) -> set[str]:
        return {
            ref
            for (ref,) in self._db.query(Earning.source_reference).filter(
                Earning.user_id == user_id,
                Earning.kind == EarningKind.task.value,
                Earning.period_key == week_key,
            )
        }

    def tasks(self, user: User, now: datetime | None = None) -> list[dict[str, Any]]:
        if not settings.TASKS_ENABLED:
            return []
        now = _aware(now) or datetime.now(UTC)
        week_key, start, end = lagos_week(now)
        claimed = self._claimed(user.id, week_key)
        locked = self._eligible(user, now)
        out = []
        for t in TASKS:
            if not t.available:
                continue
            if t.id in claimed:
                state = "claimed"
            elif self._task_done(user, t, start, end):
                state = "locked" if locked else "claim"
            else:
                state = "start"
            item: dict[str, Any] = {
                "id": t.id,
                "title": t.title,
                "hint": self._task_hint(t),
                "reward": money(t.reward),
                "state": state,
            }
            if state == "locked" and locked is not None:
                item["locked_text"] = locked.message
            out.append(item)
        return out

    def _task_hint(self, task: TaskDef) -> str:
        if task.id == "first_transfer":
            return f"Send {naira(self.task_min_transfer())} or more to someone else this week."
        return ""

    def claim(self, user: User, task_id: str, now: datetime | None = None) -> Earning:
        """Put a done task's reward into the pot. Raises ``TaskError``."""
        if not settings.TASKS_ENABLED:
            raise TaskError("EARN_TASKS_OFF", "Weekly tasks are not available right now.", 409)
        task = TASKS_BY_ID.get(task_id)
        if task is None or not task.available:
            raise TaskError("EARN_TASK_NOT_FOUND", "This task is not available.", 404)
        now = _aware(now) or datetime.now(UTC)
        week_key, start, end = lagos_week(now)
        if task_id in self._claimed(user.id, week_key):
            raise TaskError(
                "EARN_TASK_ALREADY_CLAIMED", "You have claimed this task this week.", 409
            )
        locked = self._eligible(user, now)
        if locked is not None:
            raise locked
        if not self._task_done(user, task, start, end):
            raise TaskError("EARN_TASK_NOT_DONE", "Complete this task first.", 422)
        row = Earning(
            user_id=user.id,
            kind=EarningKind.task.value,
            amount=task.reward,
            status=EarningStatus.accrued.value,
            source_reference=task.id,
            period_key=week_key,
            lagos_day=now.astimezone(_LAGOS).date().isoformat(),
            detail={"title": task.title},
        )
        try:
            with self._db.begin_nested():
                self._db.add(row)
        except IntegrityError:
            self._db.rollback()
            raise TaskError(
                "EARN_TASK_ALREADY_CLAIMED", "You have claimed this task this week.", 409
            ) from None
        self._db.commit()
        log.info("earn: task claimed user=%s task=%s week=%s", user.id, task.id, week_key)
        return row

    # referrals and milestones --------------------------------------------

    def milestones(self) -> list[tuple[int, Decimal]]:
        raw = self._settings.get_str("EARN_REFERRAL_MILESTONES", default=DEFAULT_MILESTONES)
        out = []
        for part in (raw or "").split(","):
            try:
                count, reward = part.split(":")
                out.append((int(count), Decimal(reward)))
            except (ValueError, ArithmeticError):
                log.warning("earn: bad milestone setting part=%r", part)
        return sorted(p for p in out if p[0] > 0 and p[1] > 0)

    def milestones_from(self) -> datetime:
        raw = self._settings.get_str("EARN_MILESTONES_FROM", default=DEFAULT_MILESTONES_FROM)
        try:
            day = datetime.strptime((raw or DEFAULT_MILESTONES_FROM).strip(), "%Y-%m-%d").date()
        except ValueError:
            log.warning("earn: bad EARN_MILESTONES_FROM=%r", raw)
            day = datetime.strptime(DEFAULT_MILESTONES_FROM, "%Y-%m-%d").date()
        return datetime.combine(day, time(), tzinfo=_LAGOS).astimezone(UTC)

    def _qualified(self):
        return (
            Referral.status.in_(QUALIFIED_STATUSES),
            Referral.created_at >= self.milestones_from(),
        )

    def qualified_count(self, user_id: UUID) -> int:
        """Friends who qualified since ``EARN_MILESTONES_FROM``: they drive the
        milestone strip."""
        return (
            self._db.query(func.count(Referral.id))
            .filter(Referral.referrer_user_id == user_id, *self._qualified())
            .scalar()
            or 0
        )

    def award_milestones(self, user_id: UUID | None = None) -> int:
        """Accrue every milestone bonus reached and not yet paid. Idempotent."""
        if not settings.TASKS_ENABLED:
            return 0
        ms = self.milestones()
        if not ms:
            return 0
        q = (
            self._db.query(Referral.referrer_user_id, func.count(Referral.id))
            .filter(*self._qualified())
            .group_by(Referral.referrer_user_id)
            .having(func.count(Referral.id) >= ms[0][0])
        )
        if user_id is not None:
            q = q.filter(Referral.referrer_user_id == user_id)
        made = 0
        today = datetime.now(_LAGOS).date().isoformat()
        for referrer_id, count in q.all():
            for target, reward in ms:
                if count < target:
                    break
                row = Earning(
                    user_id=referrer_id,
                    kind=EarningKind.milestone.value,
                    amount=reward,
                    status=EarningStatus.accrued.value,
                    source_reference=f"referrals:{target}",
                    period_key="",
                    lagos_day=today,
                    detail={"count": target},
                )
                try:
                    with self._db.begin_nested():
                        self._db.add(row)
                except IntegrityError:
                    continue  # already paid
                made += 1
            self._db.commit()
        if made:
            log.info("earn: milestone bonuses accrued=%s", made)
        return made

    def referral_trigger(self) -> str:
        t = (self._settings.get_str("REFERRAL_TRIGGER", default="bill") or "bill").lower()
        return t if t in ("bill", "transfer", "both") else "bill"

    def credit_transfer_referrals(self, limit: int = 500) -> int:
        """The handoff's referral rule: the friend's first transfer of
        ``REFERRAL_MIN_TRANSFER_AMOUNT_NAIRA`` or more, to someone else, within
        ``REFERRAL_QUALIFY_WINDOW_DAYS`` of signing up. Runs the existing,
        idempotent referral credit pipeline with that transfer."""
        if self.referral_trigger() == "bill":
            return 0
        from app.services.bill_service import _build_push_adapter  # noqa: PLC0415
        from app.services.referral_service import (  # noqa: PLC0415
            ReferralCreditOutcome,
            ReferralService,
        )
        from app.services.wallet_service import WalletService  # noqa: PLC0415

        min_amount = self._settings.get_decimal(
            "REFERRAL_MIN_TRANSFER_AMOUNT_NAIRA", default=Decimal("5000")
        )
        window = timedelta(days=self._settings.get_int("REFERRAL_QUALIFY_WINDOW_DAYS", default=30))
        # A bank transfer can still be reversed after it shows success; count it
        # only once it has stood this long, and only while it is still success.
        settle = timedelta(
            hours=self._settings.get_int("REFERRAL_TRANSFER_SETTLE_HOURS", default=24)
        )
        now = datetime.now(UTC)
        settled_before = now - settle
        # Rows still inside the window (plus settle time and a day for late
        # success), whose verified friend has a candidate transfer: rows that
        # cannot qualify never fill the batch.
        since = now - window - settle - timedelta(days=1)
        candidate = (
            self._db.query(Transaction.id)
            .filter(
                Transaction.user_id == Referral.referee_user_id,
                Transaction.type.in_(TRANSFER_TYPES),
                Transaction.status == TransactionStatus.success,
                Transaction.amount >= min_amount,
                Transaction.created_at <= settled_before,
                # So a return never fills the batch with rows that cannot qualify.
                not_return(Transaction.reference),
            )
            .exists()
        )
        rows = (
            self._db.query(Referral)
            .join(User, User.id == Referral.referee_user_id)
            .filter(
                Referral.status == ReferralStatus.pending,
                Referral.created_at >= since,
                User.bvn_bidx.isnot(None),
                candidate,
            )
            .order_by(Referral.created_at.asc())
            .limit(limit)
            .all()
        )
        svc = ReferralService(
            db=self._db,
            wallet_svc=WalletService(db=self._db),
            settings_svc=self._settings,
            push=_build_push_adapter(self._db),
        )
        credited = 0
        for r in rows:
            referee = self._db.get(User, r.referee_user_id)
            referrer = self._db.get(User, r.referrer_user_id)
            if referee is None or referrer is None:
                continue
            signed_up = _aware(referee.created_at) or datetime.now(UTC)
            q = (
                self._db.query(Transaction)
                .filter(
                    Transaction.user_id == referee.id,
                    Transaction.type.in_(TRANSFER_TYPES),
                    Transaction.status == TransactionStatus.success,
                    Transaction.amount >= min_amount,
                    Transaction.created_at <= signed_up + window,
                    Transaction.created_at <= settled_before,
                )
                .order_by(Transaction.created_at.asc())
            )
            first = next(
                (
                    t
                    for t in q
                    if is_transfer_to_someone_else(self._db, referee, t, not_to=referrer)
                ),
                None,
            )
            if first is None:
                continue
            try:
                result = svc.attempt_credit(referee_user_id=referee.id, qualifying_tx_id=first.id)
            except Exception as exc:  # noqa: BLE001
                self._db.rollback()
                log.warning(
                    "earn: referral transfer credit failed referral=%s err=%s",
                    r.id,
                    type(exc).__name__,
                )
                continue
            if result.outcome is ReferralCreditOutcome.credited:
                credited += 1
        return credited

    def referral_view(self, user: User) -> dict[str, Any]:
        per_friend = self._settings.get_decimal(
            "REFERRAL_REWARD_REFERRER_NAIRA", default=Decimal("100")
        )
        friend_gets = self._settings.get_decimal(
            "REFERRAL_REWARD_REFEREE_NAIRA", default=Decimal("50")
        )
        invited = (
            self._db.query(func.count(Referral.id))
            .filter(Referral.referrer_user_id == user.id, Referral.status != ReferralStatus.voided)
            .scalar()
            or 0
        )
        joined = self.qualified_count(user.id)
        earned = Decimal(
            str(
                self._db.query(func.coalesce(func.sum(Transaction.amount), 0))
                .filter(
                    Transaction.user_id == user.id,
                    Transaction.type == TransactionType.reward,
                    Transaction.status == TransactionStatus.success,
                    Transaction.meta["referral_id"].as_string().isnot(None),
                )
                .scalar()
                or 0
            )
        )
        bonuses = self.milestones() if settings.TASKS_ENABLED else []
        paid = {
            ref
            for (ref,) in self._db.query(Earning.source_reference).filter(
                Earning.user_id == user.id, Earning.kind == EarningKind.milestone.value
            )
        }
        # The first item is the per friend reward (paid to the wallet by the
        # referral service); the rest are the pot bonuses. Same keys on all.
        strip = [
            {
                "count": 1,
                "reward": money(per_friend),
                "reached": joined >= 1,
                "bonus": False,
                "paid": joined >= 1,
            }
        ]
        strip += [
            {
                "count": c,
                "reward": money(r),
                "reached": joined >= c,
                "bonus": True,
                "paid": f"referrals:{c}" in paid,
            }
            for c, r in bonuses
        ]
        nxt = next((s for s in strip if not s["reached"]), None)
        if nxt is None:
            next_text = "All milestones reached"
        else:
            more = nxt["count"] - joined
            friends = "friend" if more == 1 else "friends"
            next_text = f"{more} more {friends} to reach {naira(nxt['reward'])}"
        trigger = self.referral_trigger()
        if trigger == "bill":
            min_bill = self._settings.get_decimal(
                "REFERRAL_MIN_TX_AMOUNT_NAIRA", default=Decimal("1000")
            )
            how = f"pays a bill of {naira(min_bill)} or more"
        else:
            min_tx = self._settings.get_decimal(
                "REFERRAL_MIN_TRANSFER_AMOUNT_NAIRA", default=Decimal("5000")
            )
            days = self._settings.get_int("REFERRAL_QUALIFY_WINDOW_DAYS", default=30)
            how = f"sends {naira(min_tx)} or more to someone other than you within {days} days"
            if trigger == "both":
                min_bill = self._settings.get_decimal(
                    "REFERRAL_MIN_TX_AMOUNT_NAIRA", default=Decimal("1000")
                )
                how += f", or pays a bill of {naira(min_bill)} or more"
        rules = [
            f"You get {naira(per_friend)} when a friend signs up with your code and {how}.",
            f"Your friend gets {naira(friend_gets)} at the same time.",
        ]
        if trigger != "bill":
            hours = self._settings.get_int("REFERRAL_TRANSFER_SETTLE_HOURS", default=24)
            rules.append(f"Rewards for a transfer arrive about {hours} hours after it.")
        if bonuses:
            counts = [str(c) for c, _ in bonuses]
            joined_counts = (
                ", ".join(counts[:-1]) + " and " + counts[-1] if len(counts) > 1 else counts[0]
            )
            rules.append(
                f"Milestone bonuses go into Earn when you reach {joined_counts} friends who qualify."
            )
        rules.append("Each person can only be referred once.")
        return {
            "enabled": self._settings.get_bool("REFERRAL_ENABLED", default=True),
            "code": user.referral_code,
            "invited": int(invited),
            "joined": int(joined),
            "per_friend": money(per_friend),
            "friend_gets": money(friend_gets),
            "earned_total": money(earned),
            "milestones": strip,
            "next_text": next_text,
            "rules": rules,
        }


# ── cashback copy ────────────────────────────────────────────────────────

_SERVICE_NAMES = {
    "airtime": "Airtime",
    "data": "data",
    "electricity": "Electricity",
    "cable": "Cable TV",
    "card": "Card payments",
}


def cashback_lines(db: Session) -> list[dict[str, str]]:
    """One line per enabled cap group, built from ``cashback_rules``. Rates read
    "up to" because each bill's cashback is also capped at half of what our
    provider pays us on it (C2)."""
    if not settings.CASHBACK_ENABLED:
        return []
    rules = (
        db.query(CashbackRule)
        .filter(CashbackRule.enabled.is_(True))
        .order_by(CashbackRule.service_key)
        .all()
    )
    order = ["airtime", "data", "electricity", "cable", "card"]
    rules.sort(key=lambda r: order.index(r.service_key) if r.service_key in order else 99)
    groups: dict[str, list[CashbackRule]] = {}
    for r in rules:
        groups.setdefault(r.cap_group, []).append(r)
    lines = []
    for group, rs in groups.items():
        names = [_SERVICE_NAMES.get(r.service_key, r.service_key.title()) for r in rs]
        label = " and ".join(names)
        label = label[0].upper() + label[1:]
        r = rs[0]
        rate = Decimal(r.rate).normalize()
        minimum = Decimal(r.min_amount)
        if r.mode == "flat":
            text = f"{label}: up to {naira(rate)}"
            if minimum <= 0:
                text += " on each payment"
            elif r.service_key == "electricity":
                text += f" on each token of {naira(minimum)} or more"
            else:
                text += f" on each payment of {naira(minimum)} or more"
        elif r.service_key == "cable":
            text = f"{label}: up to {rate:f}% on each renewal"
        else:
            text = f"{label}: up to {rate:f}% of what you pay"
        daily = [Decimal(x.daily_cap) for x in rs if x.daily_cap is not None]
        monthly = [Decimal(x.monthly_cap) for x in rs if x.monthly_cap is not None]
        if daily:
            text += f", up to {naira(min(daily))} a day"
        if monthly:
            text += f", up to {naira(min(monthly))} a month"
        lines.append({"service": group, "text": text + "."})
    lines.append(
        {
            "service": "all",
            "text": "Paid into Earn when the payment succeeds. Removed if it is reversed or refunded.",
        }
    )
    return lines


# ── the screen ───────────────────────────────────────────────────────────


def earn_view(db: Session, user: User, now: datetime | None = None) -> dict[str, Any]:
    program = EarnProgram(db)
    pot = EarnService(db).pot(user.id)
    tasks = program.tasks(user, now)
    week_key, _start, end = lagos_week(now)
    return {
        "totals": {k: money(v) for k, v in pot.items()},
        "can_move": pot["total"] > 0,
        "cashback_enabled": settings.CASHBACK_ENABLED,
        "cashback_lines": cashback_lines(db),
        "referral": program.referral_view(user),
        "tasks_enabled": settings.TASKS_ENABLED,
        "tasks": tasks,
        "tasks_progress": f"{sum(1 for t in tasks if t['state'] == 'claimed')}/{len(tasks)}",
        "week": week_key,
        "tasks_reset_at": end.isoformat().replace("+00:00", "Z"),
    }
