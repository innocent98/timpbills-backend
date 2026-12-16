"""Reward terms an admin can change, and the sentences users read about them.

The values live in ``app_settings`` (cashback rates live in ``cashback_rules``)
and change only through the two admin approval flow. Every reader takes its
defaults and its wording from here, so the engine, ``GET /earn``,
``GET /users/me/referral`` and the admin preview cannot drift apart.

Every amount is one of three things, and the wording must say which:
**per friend** (the referral reward), a **total** (a ladder node), or a
**one off bonus** (a milestone).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.services.app_setting_service import AppSettingService

PER_FRIEND_KEY = "REFERRAL_REWARD_REFERRER_NAIRA"
FRIEND_GETS_KEY = "REFERRAL_REWARD_REFEREE_NAIRA"
DAILY_CAP_KEY = "REFERRAL_DAILY_CAP"
LIFETIME_CAP_KEY = "REFERRAL_LIFETIME_CAP_NAIRA"
MIN_BILL_KEY = "REFERRAL_MIN_TX_AMOUNT_NAIRA"
MILESTONES_KEY = "EARN_REFERRAL_MILESTONES"
# When each bonus count was added ("3=1765700000,5=1765800000", epoch seconds).
# Written only when an approved change is applied; never edited directly.
MILESTONES_SINCE_KEY = "EARN_REFERRAL_MILESTONES_SINCE"
TASK_TRANSFER_ENABLED_KEY = "EARN_TASK_FIRST_TRANSFER_ENABLED"
TASK_TRANSFER_REWARD_KEY = "EARN_TASK_FIRST_TRANSFER_REWARD_NAIRA"
TASK_MIN_TRANSFER_KEY = "EARN_TASK_MIN_TRANSFER_NAIRA"

DEFAULT_PER_FRIEND = Decimal("100")
DEFAULT_FRIEND_GETS = Decimal("50")
DEFAULT_DAILY_CAP = 5
DEFAULT_LIFETIME_CAP = Decimal("50000")
DEFAULT_MIN_BILL = Decimal("1000")
# No one off bonuses unless an admin adds some (2026-12-14).
DEFAULT_MILESTONES = ""
DEFAULT_TASK_TRANSFER_REWARD = Decimal("50")
DEFAULT_TASK_MIN_TRANSFER = Decimal("1000")

# Friend counts the ladder always shows, with or without a bonus on them.
LADDER_COUNTS = (1, 3, 5, 10)

MILESTONE_MAX_ITEMS = 10
MILESTONE_MIN_COUNT, MILESTONE_MAX_COUNT = 2, 1000
MILESTONE_MIN_REWARD, MILESTONE_MAX_REWARD = 1, 100_000


def naira(d: Decimal | int | str) -> str:
    """₦1,000 or ₦17.50: whole naira without kobo, otherwise two decimals."""
    d = Decimal(str(d))
    if d == d.to_integral_value():
        return f"₦{int(d):,}"
    return f"₦{d:,.2f}"


# ── milestones ───────────────────────────────────────────────────────────


def parse_milestones(raw: str | None) -> list[tuple[int, Decimal]]:
    """``"3:500,5:1000"`` to ``[(3, 500), (5, 1000)]``. Raises ``ValueError``
    with a sentence an admin can read. Empty means no bonuses."""
    out: dict[int, Decimal] = {}
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    if len(parts) > MILESTONE_MAX_ITEMS:
        raise ValueError(f"At most {MILESTONE_MAX_ITEMS} bonuses.")
    for part in parts:
        pieces = [x.strip() for x in part.split(":")]
        if len(pieces) != 2 or not all(x.isascii() and x.isdigit() for x in pieces):
            raise ValueError(f"'{part}' must be friends:amount, for example 3:500.")
        count, reward = int(pieces[0]), int(pieces[1])
        if not MILESTONE_MIN_COUNT <= count <= MILESTONE_MAX_COUNT:
            raise ValueError(
                f"Friends must be between {MILESTONE_MIN_COUNT} and {MILESTONE_MAX_COUNT}."
            )
        if not MILESTONE_MIN_REWARD <= reward <= MILESTONE_MAX_REWARD:
            raise ValueError(
                f"A bonus must be between {naira(MILESTONE_MIN_REWARD)} "
                f"and {naira(MILESTONE_MAX_REWARD)}."
            )
        if count in out:
            raise ValueError(f"{count} friends is listed twice.")
        out[count] = Decimal(reward)
    return sorted(out.items())


def format_milestones(items: list[tuple[int, Decimal]]) -> str:
    return ",".join(f"{count}:{int(reward)}" for count, reward in items)


# ── referral terms ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ReferralTerms:
    per_friend: Decimal
    friend_gets: Decimal
    daily_cap: int
    lifetime_cap: Decimal
    min_bill: Decimal
    trigger: str  # "bill" | "transfer" | "both"
    min_transfer: Decimal
    window_days: int
    settle_hours: int
    enabled: bool

    def friends_paid_for(self, count: int) -> int:
        """How many of ``count`` friends the lifetime cap lets us pay for."""
        if self.per_friend <= 0:
            return 0
        return min(count, int(self.lifetime_cap // self.per_friend))


def referral_terms(svc: AppSettingService) -> ReferralTerms:
    trigger = (svc.get_str("REFERRAL_TRIGGER", default="bill") or "bill").lower()
    return ReferralTerms(
        per_friend=svc.get_decimal(PER_FRIEND_KEY, default=DEFAULT_PER_FRIEND),
        friend_gets=svc.get_decimal(FRIEND_GETS_KEY, default=DEFAULT_FRIEND_GETS),
        daily_cap=svc.get_int(DAILY_CAP_KEY, default=DEFAULT_DAILY_CAP),
        lifetime_cap=svc.get_decimal(LIFETIME_CAP_KEY, default=DEFAULT_LIFETIME_CAP),
        min_bill=svc.get_decimal(MIN_BILL_KEY, default=DEFAULT_MIN_BILL),
        trigger=trigger if trigger in ("bill", "transfer", "both") else "bill",
        min_transfer=svc.get_decimal("REFERRAL_MIN_TRANSFER_AMOUNT_NAIRA", default=Decimal("5000")),
        window_days=svc.get_int("REFERRAL_QUALIFY_WINDOW_DAYS", default=30),
        settle_hours=svc.get_int("REFERRAL_TRANSFER_SETTLE_HOURS", default=24),
        enabled=svc.get_bool("REFERRAL_ENABLED", default=True),
    )


# ── wording ──────────────────────────────────────────────────────────────

PAUSED_TEXT = "Rewards are paused right now. You can still share your code."


def _qualifies(t: ReferralTerms, *, pays: str, sends: str, other: str) -> str:
    """The qualifying rule in the voice the sentence needs."""
    bill = f"{pays} a bill of {naira(t.min_bill)} or more"
    transfer = (
        f"{sends} {naira(t.min_transfer)} or more to someone other than {other} "
        f"within {t.window_days} days"
    )
    if t.trigger == "bill":
        return bill
    if t.trigger == "transfer":
        return transfer
    return f"{transfer}, or {bill}"


def referral_banner(t: ReferralTerms) -> str:
    """One sentence: what the user gets, per friend, and what the friend must do."""
    if not t.enabled:
        return PAUSED_TEXT
    how = _qualifies(t, pays="pays", sends="sends", other="you")
    return f"You get {naira(t.per_friend)} for each friend who signs up with your code and {how}."


def referral_share_text(t: ReferralTerms) -> str:
    """What the user sends a friend (the app appends the code and link)."""
    if not t.enabled:
        return "Join me on Timpbills to pay bills and top up airtime."
    how = _qualifies(t, pays="pay", sends="send", other="me")
    text = f"Join me on Timpbills. Sign up with my code and {how}"
    if t.friend_gets > 0:
        return f"{text} to get {naira(t.friend_gets)}."
    return f"{text}."


def parse_since(raw: str | None) -> dict[int, int]:
    """Bad parts are dropped."""
    out: dict[int, int] = {}
    for part in (raw or "").split(","):
        count, _, epoch = part.partition("=")
        if count.strip().isdigit() and epoch.strip().isdigit():
            out[int(count)] = int(epoch)
    return out


def next_since(before: str | None, after: str, since: str | None, *, now: int) -> str:
    """The ``since`` value once the bonus list changes from ``before`` to
    ``after``: a new count starts now, a kept one keeps its start. Without this,
    moving a bonus from 3 to 4 friends would pay everyone already past it."""
    try:
        kept = {count for count, _ in parse_milestones(before)}
    except ValueError:
        kept = set()
    starts = parse_since(since)
    out = []
    for count, _ in parse_milestones(after):
        if count not in kept:
            out.append(f"{count}={now}")
        elif count in starts:
            out.append(f"{count}={starts[count]}")
    return ",".join(out)


def referral_rules(t: ReferralTerms, bonuses: list[tuple[int, Decimal]]) -> list[str]:
    if not t.enabled:
        return [PAUSED_TEXT]
    rules = [referral_banner(t)]
    if t.friend_gets > 0:
        rules.append(f"Your friend gets {naira(t.friend_gets)} at the same time.")
    if t.trigger != "bill":
        rules.append(f"Rewards for a transfer arrive about {t.settle_hours} hours after it.")
    if bonuses:
        steps = [f"{naira(reward)} when {count} friends qualify" for count, reward in bonuses]
        joined = ", ".join(steps[:-1]) + " and " + steps[-1] if len(steps) > 1 else steps[0]
        rules.append(
            f"One off bonus on top: {joined}. Bonuses go into Earn. You do not get one "
            "you had already passed when it started."
        )
    rules.append("Each person can only be referred once.")
    return rules
