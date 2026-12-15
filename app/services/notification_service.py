"""NotificationService — fan-out for user-facing events.

Sprint 3 B13–B15 scope: email + push dispatch for bill_success,
bill_failure_refund, wallet_funded. On-screen (in-app feed) is a
future enhancement and requires a notifications table — out of scope
here; the email + push channels are what Nigerian users actually
read on their phones.

Why this is a service, not inline calls in webhooks/BillService:

 1. We want one place to decide "what does the user see for event X?"
    — copy, channel mix, suppression rules all belong together.
 2. Every dispatch goes through a Celery task (`notification_tasks.dispatch_delay`)
    so the request thread never blocks on SMTP / FCM latency. The
    service encapsulates that choice; callers just call `dispatch_delay`.
 3. A single entry point makes it easy to add channels or suppress an
    event globally (e.g. "disable bill_success emails for this user")
    without hunting through call sites.

Failures are swallowed with a warning log. A missing push token or a
transient email outage should never break the request that triggered
the notification — the tx is already committed, money already moved.
"""
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Any
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.logger import log
from app.db.models.notification_log import NotificationChannel, NotificationLog
from app.integrations.email.base import EmailProvider
from app.integrations.email.renderer import render_email
from app.integrations.push.base import BasePushClient

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.services.notification_log_service import NotificationLogService
    from app.services.push_tokens_service import PushTokensService


# S3C-M11: uses the shared loguru-backed logger from app.core.logger
# so Sentry breadcrumbs are wired consistently with the rest of app/services.
# (No log = ... needed — `log` is imported above.)


class NotificationEvent(str, Enum):
    """Events the notification service knows how to dispatch. Keep
    short, snake_case, and stable — these strings land in logs and
    (eventually) in a notifications table."""

    bill_success                    = "bill_success"
    bill_failure_refund             = "bill_failure_refund"
    wallet_funded                   = "wallet_funded"
    # Electricity-specific success event: the generic "bill_success"
    # email says "X is on its way" and has nowhere to put the token.
    # This event renders token + units + DisCo + meter.
    electricity_token_delivered     = "electricity_token_delivered"
    # Cable-specific success event: the email shows the activated
    # bouquet (renew or change) and when it runs through. The generic
    # bill_success template has no slot for a plan name / validity.
    cable_activated                 = "cable_activated"
    # Showmax purchase delivered. The email carries the voucher code; the
    # push never does. No smartcard or bouquet fields, so it cannot reuse
    # cable_activated.
    showmax_voucher_delivered       = "showmax_voucher_delivered"
    # WAEC / JAMB purchase delivered. The email carries the PINs (and
    # serials / tokens); the push never does.
    education_pins_delivered        = "education_pins_delivered"
    # Gift card codes are stored and ready. Push only: the code never travels
    # in a push body or an email.
    gift_card_delivered             = "gift_card_delivered"
    # A betting account was funded (Sogo confirmed). Push only.
    betting_funded                  = "betting_funded"
    # Recharge card packs are sealed and ready. Push only: never any card data.
    epin_ready                      = "epin_ready"
    # Reserved for a future flow (e.g. ops-initiated refunds, reconcile
    # worker refunds where we want a distinct user-visible message).
    refund_complete                 = "refund_complete"
    # Sprint 5b: referral-system pushes. No email templates today —
    # these are push-only events sent to the referrer at the milestone
    # moments (signup with their code, qualifying-tx credit issued).
    # The referee receives the welcome-bonus push at credit time.
    referrer_signup_notified        = "referrer_signup_notified"
    referral_credited               = "referral_credited"
    welcome_bonus                   = "welcome_bonus"
    # A referral reward booked from Master into an Anchor account and
    # confirmed by Anchor (sent by AnchorMoneyService.settle, never earlier).
    referral_reward_credited        = "referral_reward_credited"
    kyc_verification_success        = "kyc_verification_success"
    kyc_verification_failed         = "kyc_verification_failed"
    # Dedicated Virtual Account (Paystack) provisioning outcomes. Push +
    # in-app only — no email template — per spec §9; SMS stays reserved
    # for KYC-1 per project convention.
    dva_ready                       = "dva_ready"
    dva_failed                      = "dva_failed"
    # Public account-deletion request confirmation. Email is the primary
    # channel (the person may have uninstalled the app, which is why they
    # used the web page); push is best-effort. SMS stays reserved per
    # project convention. Copy states the scheduled deletion date and the
    # single cancel path (return to the deletion page).
    account_deletion_requested      = "account_deletion_requested"
    # Security alert after biometric sign in is enrolled, so the owner can
    # catch someone else enrolling their face/finger. Push always; email
    # only when the address is verified (caller passes "" otherwise).
    BIOMETRIC_ENABLED               = "biometric_enabled"
    # Sent on every successful passwordless biometric sign in. The email
    # carries the single-use "This was not me" link.
    BIOMETRIC_SIGN_IN               = "biometric_sign_in"
    # Anchor savings account is open and its account number is ready.
    anchor_account_opened           = "anchor_account_opened"
    # Money landed in the user's Anchor account (inbound bank transfer).
    anchor_money_received           = "anchor_money_received"
    # User to user transfers (phase 5): push + email for both sides.
    p2p_sent                        = "p2p_sent"
    p2p_received                    = "p2p_received"
    # Money requests (phase 5): push only, no email.
    money_request_received          = "money_request_received"
    money_request_paid              = "money_request_paid"
    money_request_declined          = "money_request_declined"
    # Bank transfers out (phase 6): push + email, sent after the settle commit.
    bank_transfer_successful        = "bank_transfer_successful"
    bank_transfer_failed            = "bank_transfer_failed"
    bank_transfer_reversed          = "bank_transfer_reversed"
    # Phase 7 migration notices (push + email, category security: always on).
    anchor_account_moved            = "anchor_account_moved"
    anchor_bvn_needed               = "anchor_bvn_needed"
    dva_retiring_reminder           = "dva_retiring_reminder"
    frozen_balance_reminder         = "frozen_balance_reminder"
    # Finding (h): warn old store builds before min_app_build_* is raised.
    app_update_required             = "app_update_required"
    # AML Task 5a: admin access changes (push + email, category security).
    # Copy never says why (no tipping off).
    account_restricted              = "account_restricted"
    account_suspended               = "account_suspended"
    account_reactivated             = "account_reactivated"
    # Admin broadcasts (spec 2026-12-14). Sent by BroadcastSender, never by
    # ``dispatch``: listed here so the inbox type and the preference gate have
    # one source of truth.
    announcement                    = "announcement"
    promotion                       = "promotion"
    # Virtual cards (plan 2026-12-10-virtual-cards).
    card_ready                      = "card_ready"
    card_creation_failed            = "card_creation_failed"
    card_funded                     = "card_funded"
    card_funding_failed             = "card_funding_failed"
    card_unfunded                   = "card_unfunded"
    card_unfunding_failed           = "card_unfunding_failed"
    # AML Task 6b: payment holds and wallet holds. Same neutral rules.
    transfer_under_review           = "transfer_under_review"
    protection_weakening_scheduled  = "protection_weakening_scheduled"
    transfer_released               = "transfer_released"
    transfer_blocked                = "transfer_blocked"
    funds_on_hold                   = "funds_on_hold"
    funds_hold_released             = "funds_hold_released"
    # Savings pockets (decision P12): money moved back from pockets to cover a
    # balance correction. Neutral words, push and inbox only.
    pocket_shortfall                = "pocket_shortfall"
    # Free lock on a pocket (2026-12-15): a break was started. No fee, no penalty.
    pocket_lock_break_started       = "pocket_lock_break_started"
    # Pocket gaps (2026-12-15): the money in a locked pocket is movable now (a
    # finished break or the lock day), and a forced shortfall had to take money
    # from a locked pocket.
    pocket_lock_ready               = "pocket_lock_ready"
    pocket_shortfall_lock_lifted    = "pocket_shortfall_lock_lifted"
    # AML Task 9: transfer reports and returned transfers. Copy is in RECALL_COPY.
    transfer_report_received        = "transfer_report_received"
    transfer_report_resolved        = "transfer_report_resolved"
    transfer_review_recipient       = "transfer_review_recipient"
    transfer_return_debited         = "transfer_return_debited"
    transfer_return_credited        = "transfer_return_credited"


# ─── Notification categories (Sprint 5c · Task 5.2) ─────────────────────────
#
# Each NotificationEvent belongs to exactly one user-facing category. The
# NotificationPreference row carries one boolean per category; dispatch
# consults the user's row before fanning out to push. Categories are
# *push-side* — email is independently gated by `email_notifications`.
#
# Why an explicit category enum (instead of inlining strings): the
# NotificationPreference model already exposes these four columns. Mirroring
# them as an enum here makes the mapping side a compile-time invariant
# (mypy will complain if a column name drifts) and keeps the EVENT_CATEGORY
# table self-documenting.


class NotificationCategory(str, Enum):
    transaction_alerts = "transaction_alerts"
    referral_updates = "referral_updates"
    promotions = "promotions"
    announcements = "announcements"
    # Always-on security alerts. Deliberately has NO NotificationPreference
    # column and is never user-toggleable: neither push nor email gating
    # consults user preferences for it, so an attacker with a live session
    # cannot silence the alert by flipping a setting.
    security = "security"


# Single source of truth for "which preference flag gates which event".
# A NotificationEvent missing from this map would bypass user preferences
# entirely — tests/services/test_notification_gating.py pins coverage so a
# new event without a category entry breaks loudly at CI.
EVENT_CATEGORY: dict[NotificationEvent, NotificationCategory] = {
    NotificationEvent.announcement:                NotificationCategory.announcements,
    NotificationEvent.promotion:                   NotificationCategory.promotions,
    NotificationEvent.bill_success:                NotificationCategory.transaction_alerts,
    NotificationEvent.bill_failure_refund:         NotificationCategory.transaction_alerts,
    NotificationEvent.wallet_funded:               NotificationCategory.transaction_alerts,
    NotificationEvent.electricity_token_delivered: NotificationCategory.transaction_alerts,
    NotificationEvent.cable_activated:             NotificationCategory.transaction_alerts,
    NotificationEvent.showmax_voucher_delivered:   NotificationCategory.transaction_alerts,
    NotificationEvent.education_pins_delivered:    NotificationCategory.transaction_alerts,
    NotificationEvent.gift_card_delivered:         NotificationCategory.transaction_alerts,
    NotificationEvent.betting_funded:              NotificationCategory.transaction_alerts,
    NotificationEvent.epin_ready:                  NotificationCategory.transaction_alerts,
    NotificationEvent.refund_complete:             NotificationCategory.transaction_alerts,
    NotificationEvent.referrer_signup_notified:    NotificationCategory.referral_updates,
    NotificationEvent.referral_credited:           NotificationCategory.referral_updates,
    NotificationEvent.welcome_bonus:               NotificationCategory.referral_updates,
    NotificationEvent.referral_reward_credited:    NotificationCategory.referral_updates,
    NotificationEvent.kyc_verification_success:    NotificationCategory.transaction_alerts,
    NotificationEvent.kyc_verification_failed:     NotificationCategory.transaction_alerts,
    NotificationEvent.dva_ready:                   NotificationCategory.transaction_alerts,
    NotificationEvent.dva_failed:                  NotificationCategory.transaction_alerts,
    NotificationEvent.account_deletion_requested:  NotificationCategory.transaction_alerts,
    NotificationEvent.BIOMETRIC_ENABLED:           NotificationCategory.security,
    NotificationEvent.BIOMETRIC_SIGN_IN:           NotificationCategory.security,
    NotificationEvent.anchor_account_opened:       NotificationCategory.transaction_alerts,
    NotificationEvent.anchor_money_received:       NotificationCategory.transaction_alerts,
    NotificationEvent.p2p_sent:                    NotificationCategory.transaction_alerts,
    NotificationEvent.p2p_received:                NotificationCategory.transaction_alerts,
    NotificationEvent.money_request_received:      NotificationCategory.transaction_alerts,
    NotificationEvent.money_request_paid:          NotificationCategory.transaction_alerts,
    NotificationEvent.money_request_declined:      NotificationCategory.transaction_alerts,
    NotificationEvent.bank_transfer_successful:    NotificationCategory.transaction_alerts,
    NotificationEvent.bank_transfer_failed:        NotificationCategory.transaction_alerts,
    NotificationEvent.bank_transfer_reversed:      NotificationCategory.transaction_alerts,
    NotificationEvent.anchor_account_moved:        NotificationCategory.security,
    NotificationEvent.anchor_bvn_needed:           NotificationCategory.security,
    NotificationEvent.dva_retiring_reminder:       NotificationCategory.security,
    NotificationEvent.frozen_balance_reminder:     NotificationCategory.security,
    NotificationEvent.app_update_required:         NotificationCategory.security,
    NotificationEvent.account_restricted:          NotificationCategory.security,
    NotificationEvent.account_suspended:           NotificationCategory.security,
    NotificationEvent.account_reactivated:         NotificationCategory.security,
    NotificationEvent.card_ready:                  NotificationCategory.transaction_alerts,
    NotificationEvent.card_creation_failed:        NotificationCategory.transaction_alerts,
    NotificationEvent.card_funded:                 NotificationCategory.transaction_alerts,
    NotificationEvent.card_funding_failed:         NotificationCategory.transaction_alerts,
    NotificationEvent.card_unfunded:               NotificationCategory.transaction_alerts,
    NotificationEvent.card_unfunding_failed:       NotificationCategory.transaction_alerts,
    NotificationEvent.transfer_under_review: NotificationCategory.security,
    NotificationEvent.protection_weakening_scheduled: NotificationCategory.security,
    NotificationEvent.transfer_released: NotificationCategory.security,
    NotificationEvent.transfer_blocked: NotificationCategory.security,
    NotificationEvent.funds_on_hold: NotificationCategory.security,
    NotificationEvent.funds_hold_released: NotificationCategory.security,
    NotificationEvent.pocket_shortfall: NotificationCategory.transaction_alerts,
    NotificationEvent.pocket_lock_break_started: NotificationCategory.security,
    NotificationEvent.pocket_lock_ready: NotificationCategory.transaction_alerts,
    NotificationEvent.pocket_shortfall_lock_lifted: NotificationCategory.transaction_alerts,
    NotificationEvent.transfer_report_received: NotificationCategory.transaction_alerts,
    NotificationEvent.transfer_report_resolved: NotificationCategory.transaction_alerts,
    NotificationEvent.transfer_review_recipient: NotificationCategory.security,
    NotificationEvent.transfer_return_debited: NotificationCategory.security,
    NotificationEvent.transfer_return_credited: NotificationCategory.security,
}


@dataclass(frozen=True, slots=True)
class _ResolvedPrefs:
    """Snapshot of a user's notification preferences as consulted by
    dispatch. Either pulled from the user's row, or — when no row exists
    yet (lazy-creation defaults) or the lookup fails — populated from the
    documented spec §3.2 defaults: transactional + referral + email ON,
    promotions OFF. Defaults are deliberately permissive on the
    transactional channel so absence of a row never silently drops a
    receipt."""

    transaction_alerts:  bool = True
    referral_updates:    bool = True
    promotions:          bool = False
    email_notifications: bool = True
    announcements:       bool = True

    def push_allowed(self, category: NotificationCategory) -> bool:
        if category is NotificationCategory.transaction_alerts:
            return self.transaction_alerts
        if category is NotificationCategory.referral_updates:
            return self.referral_updates
        if category is NotificationCategory.promotions:
            return self.promotions
        if category is NotificationCategory.announcements:
            return self.announcements
        return True  # security: never preference-gated

    @property
    def email_allowed(self) -> bool:
        return self.email_notifications


_DEFAULT_PREFS = _ResolvedPrefs()


# AML Task 5a, plan 4.9: (title, body) for push and email. Neutral on purpose:
# never AML, alert, case, review, suspicion or investigation, and no dashes.
ACCESS_COPY: dict[NotificationEvent, tuple[str, str]] = {
    NotificationEvent.account_restricted: (
        "Some actions on your account are limited",
        "We have limited some actions on your account. You can still receive money. "
        "Please contact support to continue.",
    ),
    NotificationEvent.account_suspended: (
        "Your account is on hold",
        "Your account is on hold. Please contact support.",
    ),
    NotificationEvent.account_reactivated: (
        "Your account is active again",
        "Your account is active again. Thank you for your patience.",
    ),
    NotificationEvent.protection_weakening_scheduled: (
        "A protection on your account is changing",
        "You asked to turn off or loosen Night Shield or Large amount check. It takes effect in 12 hours. If this was not you, turn it back on in the app now and contact support.",
    ),
    NotificationEvent.transfer_under_review: (
        "Your transfer is paused",
        "This transfer is paused for a moment. Nothing has left your wallet. We will tell you when you can try again.",
    ),
    NotificationEvent.transfer_released: (
        "You can send your transfer now",
        "You can try the transfer again within 24 hours.",
    ),
    NotificationEvent.transfer_blocked: (
        "Your transfer could not be completed",
        "This transfer cannot be completed. Nothing has left your wallet. Please contact support.",
    ),
    NotificationEvent.funds_on_hold: (
        "Part of your balance is on hold",
        "Part of your balance is on hold. Please contact support.",
    ),
    NotificationEvent.funds_hold_released: (
        "Your full balance is available",
        "Your full balance is available again.",
    ),
}


# AML Task 9, (title, body). Never a reason and no dashes. Kept apart from
# ACCESS_COPY: the recipient notice has to say the payment is being reviewed.
RECALL_COPY: dict[NotificationEvent, tuple[str, str]] = {
    NotificationEvent.transfer_report_received: (
        "We received your report",
        "We received your report about a transfer and will update you.",
    ),
    NotificationEvent.transfer_report_resolved: (
        "Your report has been closed",
        "We have finished looking into your report. Please contact support if you have questions.",
    ),
    NotificationEvent.transfer_review_recipient: (
        "A payment you received is being reviewed",
        "A payment you received is being reviewed. Support will contact you.",
    ),
    NotificationEvent.transfer_return_debited: (
        "Money was returned from your wallet",
        "Money from a transfer you received has been returned to the sender. "
        "Please contact support if you have questions.",
    ),
    NotificationEvent.transfer_return_credited: (
        "Money is back in your wallet",
        "Money from your transfer has been returned to your wallet.",
    ),
}
# Events whose push body and email subject are the same words every time.
_FIXED_COPY = {**ACCESS_COPY, **RECALL_COPY}


def _resolve_prefs(db: "Session | None", user_id: str) -> _ResolvedPrefs:
    """Load the user's NotificationPreference row → _ResolvedPrefs.

    Fallback chain:
      * ``db is None``           → spec-default prefs (legacy callers).
      * ``user_id`` not parseable → spec-default prefs.
      * Row not found            → spec-default prefs (matches lazy-create
                                   semantics: a user who has never opened
                                   the screen behaves as the documented
                                   default).
      * Any other DB error       → spec-default prefs + warning log so
                                   we never silently suppress a receipt
                                   on a transient DB hiccup.
    """
    if db is None:
        return _DEFAULT_PREFS
    try:
        user_uuid = UUID(user_id)
    except (TypeError, ValueError):
        return _DEFAULT_PREFS
    # Local import to avoid pulling the SQLAlchemy model graph at module
    # import time (the Celery worker boots this module on every task).
    from app.db.models.notification_preference import (  # noqa: PLC0415
        NotificationPreference,
    )
    try:
        row = (
            db.query(NotificationPreference)
            .filter(NotificationPreference.user_id == user_uuid)
            .first()
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("notify: prefs lookup failed user=%s err=%s", user_id, exc)
        return _DEFAULT_PREFS
    if row is None:
        return _DEFAULT_PREFS
    return _ResolvedPrefs(
        transaction_alerts=bool(row.transaction_alerts),
        referral_updates=bool(row.referral_updates),
        promotions=bool(row.promotions),
        email_notifications=bool(row.email_notifications),
        announcements=bool(row.announcements),
    )


# Maps event → (email_template_name, push_title_template, push_body_key)
# None means "no email for this event" / "no push for this event".
_EMAIL_TEMPLATES: dict[NotificationEvent, str | None] = {
    NotificationEvent.announcement:                None,
    NotificationEvent.promotion:                   None,
    NotificationEvent.bill_success:                "bill_success",
    NotificationEvent.bill_failure_refund:         "bill_failure_refund",
    NotificationEvent.wallet_funded:               "wallet_funded",
    NotificationEvent.electricity_token_delivered: "electricity_token_delivered",
    NotificationEvent.cable_activated:             "cable_activated",
    NotificationEvent.showmax_voucher_delivered:   "showmax_voucher_delivered",
    NotificationEvent.education_pins_delivered:    "education_pins_delivered",
    NotificationEvent.gift_card_delivered:         None,
    NotificationEvent.betting_funded:              None,
    NotificationEvent.epin_ready:                  None,
    NotificationEvent.refund_complete:             None,
    NotificationEvent.referrer_signup_notified:    None,
    NotificationEvent.referral_credited:           None,
    NotificationEvent.welcome_bonus:               None,
    NotificationEvent.referral_reward_credited:    None,
    NotificationEvent.kyc_verification_success:    "kyc_verification_success",
    NotificationEvent.kyc_verification_failed:     "kyc_verification_failed",
    NotificationEvent.dva_ready:                   None,
    NotificationEvent.dva_failed:                  None,
    NotificationEvent.account_deletion_requested:  "account_deletion_requested",
    NotificationEvent.BIOMETRIC_ENABLED:           "biometric_enabled",
    NotificationEvent.BIOMETRIC_SIGN_IN:           "biometric_sign_in",
    NotificationEvent.anchor_account_opened:       "anchor_account_opened",
    NotificationEvent.anchor_money_received:       "anchor_money_received",
    NotificationEvent.p2p_sent:                    "p2p_sent",
    NotificationEvent.p2p_received:                "p2p_received",
    NotificationEvent.money_request_received:      None,
    NotificationEvent.money_request_paid:          None,
    NotificationEvent.money_request_declined:      None,
    NotificationEvent.bank_transfer_successful:    "bank_transfer_successful",
    NotificationEvent.bank_transfer_failed:        "bank_transfer_failed",
    NotificationEvent.bank_transfer_reversed:      "bank_transfer_reversed",
    NotificationEvent.anchor_account_moved:        "anchor_account_moved",
    NotificationEvent.anchor_bvn_needed:           "anchor_bvn_needed",
    NotificationEvent.dva_retiring_reminder:       "dva_retiring_reminder",
    NotificationEvent.frozen_balance_reminder:     "frozen_balance_reminder",
    NotificationEvent.app_update_required:         "app_update_required",
    NotificationEvent.account_restricted:          "account_restricted",
    NotificationEvent.account_suspended:           "account_suspended",
    NotificationEvent.account_reactivated:         "account_reactivated",
    NotificationEvent.card_ready:                  None,
    NotificationEvent.card_creation_failed:        None,
    NotificationEvent.card_funded:                 None,
    NotificationEvent.card_funding_failed:         None,
    NotificationEvent.card_unfunded:               None,
    NotificationEvent.card_unfunding_failed:       None,
    NotificationEvent.transfer_under_review: "transfer_under_review",
    NotificationEvent.protection_weakening_scheduled: "protection_weakening_scheduled",
    NotificationEvent.transfer_released: "transfer_released",
    NotificationEvent.transfer_blocked: "transfer_blocked",
    NotificationEvent.funds_on_hold: "funds_on_hold",
    NotificationEvent.funds_hold_released: "funds_hold_released",
    NotificationEvent.transfer_report_received: "transfer_report_received",
    NotificationEvent.transfer_report_resolved: "transfer_report_resolved",
    NotificationEvent.transfer_review_recipient: "transfer_review_recipient",
    NotificationEvent.transfer_return_debited: "transfer_return_debited",
    NotificationEvent.transfer_return_credited: "transfer_return_credited",
}


def _balance_or_upgrade(ctx: dict[str, Any]) -> str:
    """N8: a spend-locked recipient gets the upgrade sentence, never the
    balance sentence."""
    if ctx.get("over_cap"):
        return "Upgrade your account to spend it."
    return f"New balance ₦{ctx['balance']}."


def _note_sentence(ctx: dict[str, Any]) -> str:
    note = (ctx.get("narration") or "").strip()
    return f" Note: {note}" if note else ""


def _app_update_push(ctx: dict[str, Any]) -> "_PushCopy":
    """Plain words, no dashes. The first notice says what happens after the
    date; the reminder keeps it short. Both say the money is safe."""
    date = ctx["date"]
    if ctx.get("reminder"):
        return _PushCopy(
            title=f"Reminder: update Timpbills by {date}",
            body=f"A required update is coming on {date}. Update Timpbills from the "
                 "store now so your money actions do not pause. Your money is safe.",
        )
    return _PushCopy(
        title=f"Update Timpbills before {date}",
        body=f"A required update is coming on {date}. Update Timpbills from the "
             "store now. After that day, money actions will pause until you update. "
             "Your money is safe.",
    )


def _bvn_needed_body(ctx: dict[str, Any]) -> str:
    """Exact plan copy when there is a balance to name. A user who only holds
    an old account number (nothing in the wallet) gets the same message
    without the balance sentence, never "₦0.00 is safe"."""
    if ctx.get("amount"):
        return (
            "Timpbills accounts now need a BVN. "
            f"Your balance of ₦{ctx['amount']} is safe. "
            "Verify your BVN in the app to use it."
        )
    return (
        "Timpbills accounts now need a BVN. "
        "Verify your BVN in the app to keep adding money and paying bills."
    )


@dataclass(frozen=True, slots=True)
class _PushCopy:
    title: str
    body: str


def _push_copy(event: NotificationEvent, ctx: dict[str, Any]) -> _PushCopy | None:
    """Short push copy per event. Kept compact because push notifications
    are truncated aggressively by iOS/Android on the lock screen."""
    if event in (NotificationEvent.announcement, NotificationEvent.promotion):
        return _PushCopy(title=ctx["title"], body=ctx["body"])
    if event is NotificationEvent.bill_success:
        if ctx.get("partial"):
            return _PushCopy(
                title="Delivered (partial)",
                body=f"₦{ctx['delivered_amount']} of {ctx['tx_type_label']} reached "
                     f"{ctx['destination']}. Shortfall refunded.",
            )
        return _PushCopy(
            title=f"{ctx['tx_type_label'].title()} delivered",
            body=f"₦{ctx['amount']} of {ctx['tx_type_label']} is on its way "
                 f"to {ctx['destination']}.",
        )
    if event is NotificationEvent.bill_failure_refund:
        return _PushCopy(
            title=f"{ctx['tx_type_label'].title()} refund",
            body=f"Your ₦{ctx['amount']} is back in your wallet.",
        )
    if event is NotificationEvent.wallet_funded:
        return _PushCopy(
            title="Wallet funded",
            body=f"₦{ctx['amount']} in. New balance: ₦{ctx['balance']}.",
        )
    if event is NotificationEvent.electricity_token_delivered:
        # Last four of the meter for context without leaking the full
        # identifier on a lock screen; body carries the token + kWh
        # since that's the whole reason the user opened the app.
        meter = str(ctx.get("meter_number", ""))
        meter_tail = meter[-4:] if len(meter) >= 4 else meter
        units_phrase = f" · {ctx['units']} kWh" if ctx.get("units") else ""
        return _PushCopy(
            title=f"Electricity purchased · Meter {meter_tail}",
            body=f"Token: {ctx.get('token', '')}{units_phrase}",
        )
    if event is NotificationEvent.cable_activated:
        mode_label = "renewed" if ctx.get("mode") == "renew" else "activated"
        return _PushCopy(
            title=f"{ctx.get('provider_label', 'Cable')} {mode_label}",
            body=f"{ctx.get('plan_name', '')} on your smartcard. ₦{ctx.get('amount', '')} paid.",
        )
    if event is NotificationEvent.showmax_voucher_delivered:
        # Never the voucher itself: push bodies sit on lock screens.
        return _PushCopy(
            title="Your Showmax voucher is ready",
            body=f"{ctx.get('plan_name', '')}. Open the app to see your code.",
        )
    if event is NotificationEvent.education_pins_delivered:
        # Never the PINs: push bodies sit on lock screens.
        return _PushCopy(
            title="Your exam PINs are ready",
            body=f"{ctx.get('plan_name', '')}. Open the app to see them.",
        )
    if event is NotificationEvent.epin_ready:
        # Never card data: push bodies sit on lock screens.
        name = ctx.get("network_name")
        subject = f"Your {name} recharge cards" if name else "Your recharge cards"
        return _PushCopy(title="Recharge cards ready", body=f"{subject} are ready. Open the app to see them.")
    if event is NotificationEvent.betting_funded:
        label = ctx.get("provider_label")
        subject = f"Your {label} account" if label else "Your betting account"
        return _PushCopy(title="Betting account funded", body=f"{subject} was funded.")
    if event is NotificationEvent.gift_card_delivered:
        # Never the code: push bodies sit on lock screens.
        brand = ctx.get("brand")
        subject = f"Your {brand} gift card" if brand else "Your gift card"
        return _PushCopy(
            title="Gift card ready",
            body=f"{subject} is ready. Open the app to see it.",
        )
    if event is NotificationEvent.kyc_verification_success:
        return _PushCopy(
            title=f"KYC verified, you're now Tier {ctx.get('tier')}",
            body=f"Your wallet limit is now {ctx.get('wallet_cap_label', '')}.",
        )
    if event is NotificationEvent.kyc_verification_failed:
        return _PushCopy(
            title="We couldn't verify your identity",
            body="Please try again from the app. Check your BVN/NIN details.",
        )
    if event is NotificationEvent.referrer_signup_notified:
        name = ctx.get("referee_display_name") or "Someone"
        return _PushCopy(
            title="A friend just joined",
            body=f"{name} signed up with your referral code.",
        )
    if event is NotificationEvent.referral_credited:
        amount = ctx.get("amount_naira", "")
        return _PushCopy(
            title="Referral reward credited",
            body=f"₦{amount} added to your wallet for a successful referral.",
        )
    if event is NotificationEvent.referral_reward_credited:
        return _PushCopy(
            title="Referral reward",
            body=f"₦{ctx.get('amount', '')} referral reward is in your account.",
        )
    if event is NotificationEvent.welcome_bonus:
        amount = ctx.get("amount_naira", "")
        return _PushCopy(
            title="Welcome bonus added",
            body=f"₦{amount} landed in your wallet. Enjoy.",
        )
    if event is NotificationEvent.dva_ready:
        acct = ctx.get("account_number", "")
        bank = ctx.get("bank_name", "your bank")
        return _PushCopy(
            title="Your account number is ready",
            body=f"Transfer to {acct} ({bank}) to top up your wallet instantly.",
        )
    if event is NotificationEvent.dva_failed:
        reason = ctx.get("reason") or "We could not set up your account number."
        return _PushCopy(
            title="Account setup failed",
            body=f"{reason}. Please try again from the app.",
        )
    if event is NotificationEvent.account_deletion_requested:
        return _PushCopy(
            title="Account deletion scheduled",
            body=f"Your account is scheduled for deletion on "
                 f"{ctx.get('scheduled_date', '')}. Tap to cancel if this was not you.",
        )
    if event is NotificationEvent.anchor_account_opened:
        return _PushCopy(
            title="Your account is ready",
            body=f"Your Timpbills account is ready. Account number "
                 f"{ctx.get('account_number', '')}, {ctx.get('bank_name', 'Providus Bank')}. "
                 "Share it to receive money from any bank.",
        )
    if event is NotificationEvent.anchor_money_received:
        sender = (ctx.get("sender_name") or "").strip()
        if sender:
            body = f"₦{ctx['amount']} from {sender}. New balance ₦{ctx['balance']}."
        else:
            body = f"₦{ctx['amount']} received. New balance ₦{ctx['balance']}."
        return _PushCopy(title="Money received", body=body)
    if event is NotificationEvent.anchor_account_moved:
        return _PushCopy(
            title="Your new Timpbills account",
            body=f"Your balance is now in your new account: {ctx['bank_name']}, "
                 f"{ctx['account_number']}. Use this number to add money from any bank.",
        )
    if event is NotificationEvent.anchor_bvn_needed:
        return _PushCopy(title="Verify your BVN", body=_bvn_needed_body(ctx))
    if event is NotificationEvent.dva_retiring_reminder:
        return _PushCopy(
            title="Your old account number stops soon",
            body=f"From {ctx['date']}, money sent to your old Timpbills account number "
                 f"will not arrive. Use your new number: {ctx['bank_name']}, "
                 f"{ctx['account_number']}.",
        )
    if event is NotificationEvent.frozen_balance_reminder:
        return _PushCopy(
            title="Verify your BVN",
            body=f"Your balance of ₦{ctx['amount']} is safe. Verify your BVN in the app "
                 "to use it.",
        )
    if event is NotificationEvent.app_update_required:
        return _app_update_push(ctx)
    if event in _FIXED_COPY:
        title, body = _FIXED_COPY[event]
        return _PushCopy(title=title, body=body)
    if event is NotificationEvent.pocket_shortfall:
        return _PushCopy(
            title="Money moved from your pockets",
            body=f"We moved ₦{ctx['amount']} from your pockets back to your balance "
                 "to cover a balance correction.",
        )
    if event is NotificationEvent.pocket_lock_ready:
        if ctx.get("reason") == "break":
            return _PushCopy(
                title="Your pocket is ready",
                body=f"The lock break on your {ctx['name']} pocket is done. "
                     "You can move the money back to your balance now.",
            )
        return _PushCopy(
            title="Your lock has ended",
            body=f"The lock on your {ctx['name']} pocket has ended. "
                 "You can move the money back to your balance now.",
        )
    if event is NotificationEvent.pocket_shortfall_lock_lifted:
        return _PushCopy(
            title="Money moved from your pockets",
            body=f"We moved ₦{ctx['amount']} from your pockets back to your balance "
                 f"to cover a balance correction. This included locked money in "
                 f"{ctx['names']}, so the lock is lifted for the amount we moved.",
        )
    if event is NotificationEvent.pocket_lock_break_started:
        return _PushCopy(
            title="Lock break started",
            body=f"Your {ctx['name']} pocket will be ready on {ctx['ready']}. "
                 "There is no charge. You can cancel the break in the app until then.",
        )
    if event is NotificationEvent.bank_transfer_successful:
        return _PushCopy(
            title="Transfer successful",
            body=f"₦{ctx['amount']} sent to {ctx['account_name']}, {ctx['bank_name']}.",
        )
    if event is NotificationEvent.bank_transfer_failed:
        if not ctx.get("refund"):
            # Nothing was debited (a free transfer that never reached Anchor).
            return _PushCopy(
                title="Transfer failed",
                body=f"Your transfer of ₦{ctx['amount']} to {ctx['account_name']} did not "
                     "go through. No money left your account.",
            )
        return _PushCopy(
            title="Transfer failed",
            body=f"Your transfer of ₦{ctx['amount']} to {ctx['account_name']} did not go "
                 f"through. ₦{ctx['refund']} is back in your balance.",
        )
    if event is NotificationEvent.bank_transfer_reversed:
        return _PushCopy(
            title="Transfer returned",
            body=f"Your transfer of ₦{ctx['amount']} to {ctx['account_name']} was returned "
                 f"by the bank. ₦{ctx['refund']} is back in your balance.",
        )
    if event is NotificationEvent.p2p_sent:
        return _PushCopy(
            title="Money sent",
            body=f"₦{ctx['amount']} sent to {ctx['recipient_name']}. "
                 f"New balance ₦{ctx['balance']}.",
        )
    if event is NotificationEvent.p2p_received:
        if ctx.get("suppress_push"):
            # The requester gets money_request_paid instead (L13); the
            # email for this event still goes.
            return None
        return _PushCopy(
            title="Money received",
            body=f"₦{ctx['amount']} from {ctx['sender_name']}. "
                 f"{_balance_or_upgrade(ctx)}{_note_sentence(ctx)}",
        )
    if event is NotificationEvent.money_request_received:
        return _PushCopy(
            title="Money request",
            body=f"{ctx['requester_name']} is requesting ₦{ctx['amount']}.",
        )
    if event is NotificationEvent.money_request_paid:
        return _PushCopy(
            title="Request paid",
            body=f"{ctx['payee_name']} paid your request of ₦{ctx['amount']}. "
                 f"{_balance_or_upgrade(ctx)}",
        )
    if event is NotificationEvent.money_request_declined:
        return _PushCopy(
            title="Request declined",
            body=f"{ctx['payee_name']} declined your request of ₦{ctx['amount']}.",
        )
    if event is NotificationEvent.card_ready:
        return _PushCopy(
            title="Your virtual card is ready",
            body="Add money to your card from your balance to start paying online.",
        )
    if event is NotificationEvent.card_creation_failed:
        if ctx.get("fee"):
            return _PushCopy(
                title="We could not create your card",
                body=f"Your ₦{ctx['fee']} fee is on its way back to your balance.",
            )
        return _PushCopy(
            title="We could not create your card",
            body="No money left your balance. You can try again.",
        )
    if event is NotificationEvent.card_funded:
        return _PushCopy(
            title="Money added to your card",
            body=f"₦{ctx.get('amount', '')} is now on your virtual card.",
        )
    if event is NotificationEvent.card_funding_failed:
        return _PushCopy(
            title="We could not add money to your card",
            body="Nothing left your balance.",
        )
    if event is NotificationEvent.card_unfunded:
        return _PushCopy(
            title="Money moved to your balance",
            body=f"₦{ctx.get('amount', '')} is back in your balance.",
        )
    if event is NotificationEvent.card_unfunding_failed:
        return _PushCopy(
            title="We could not move money from your card",
            body="Your card balance has not changed.",
        )
    if event is NotificationEvent.BIOMETRIC_ENABLED:
        return _PushCopy(
            title="Biometric sign in turned on",
            body=f"{ctx.get('method', '')} was turned on for your Timpbills account "
                 f"on {ctx.get('device', '')}. If this wasn't you, change your PIN now.",
        )
    if event is NotificationEvent.BIOMETRIC_SIGN_IN:
        return _PushCopy(
            title="New sign in",
            body=f"You signed in with {ctx.get('method', '')} on {ctx.get('device', '')} "
                 f"at {ctx.get('time', '')}. If this was not you, use the link in our "
                 f"email to lock your account.",
        )
    return None


class NotificationService:
    def __init__(
        self,
        *,
        email_client: EmailProvider,
        push_client: BasePushClient,
        push_tokens_service: "PushTokensService | None" = None,
        db: "Session | None" = None,
    ) -> None:
        """If ``push_tokens_service`` is wired, ``_maybe_push`` runs in
        token-aware mode: look up all registered FCM tokens for the
        user, send one push per device, evict dead tokens reported by
        the FCM client. If omitted (Sprint 3 default + tests that
        predate push-tokens storage), falls back to a single
        ``push_client.send(user_id=..., fcm_token=None)`` call — the
        FakePushClient is happy with that.

        Sprint 5c · Task 5.2: ``db`` enables NotificationPreference-aware
        gating. When wired, dispatch consults the user's preference row
        (or spec defaults if no row exists) before each channel; when
        ``None``, every event fires unconditionally. The Celery worker
        always wires it; legacy unit tests construct without it and
        retain the old default-on behaviour."""
        self._email = email_client
        self._push = push_client
        self._push_tokens = push_tokens_service
        self._db = db

    async def dispatch(
        self,
        *,
        user_id: str,
        user_email: str,
        event: NotificationEvent,
        context: dict[str, Any],
    ) -> None:
        """Send the email + push for this event. Each channel failure
        is caught and logged so neither blocks the other.

        Per-event gating: ``EVENT_CATEGORY`` maps the event onto one of
        the NotificationPreference push categories, then the user's row
        is consulted. ``email_notifications`` independently gates the
        email channel. Both lookups go through ``_resolve_prefs`` which
        falls back to spec defaults on any miss/error so a transient DB
        blip never silently drops a transactional push."""
        # In-app inbox first: it is the history, so it does not depend on the
        # user's push preferences or on a device being registered.
        self._record_inbox(user_id=user_id, event=event, context=context)

        prefs = _resolve_prefs(self._db, user_id)
        category = EVENT_CATEGORY.get(event)

        # Security alerts bypass the email_notifications switch too (the
        # address must still be verified, which the caller enforces by
        # passing an empty user_email).
        if prefs.email_allowed or category is NotificationCategory.security:
            await self._maybe_email(
                user_id=user_id, user_email=user_email, event=event, context=context,
            )

        # An event without a category mapping is a bug (the dedicated
        # test_event_category_map_covers_every_event test catches this
        # at CI). Be defensive at runtime: if it ever happens in prod,
        # treat the event as transactional so the user still gets the
        # message — silent suppression would be the worse failure mode.
        push_allowed = (
            prefs.push_allowed(category) if category is not None else True
        )
        if push_allowed:
            await self._maybe_push(
                user_id=user_id, event=event, context=context,
            )

    def _record_inbox(
        self, *, user_id: str, event: NotificationEvent, context: dict[str, Any]
    ) -> None:
        """One inbox row with the push copy (UI gap 16). Best effort: an
        inbox write must never cost the user their push or email."""
        if self._db is None:
            return
        copy = _push_copy(event, context)
        if copy is None:
            return
        try:
            from app.db.models.user import User  # noqa: PLC0415
            from app.services.inbox_service import InboxService  # noqa: PLC0415

            uid = UUID(str(user_id))
            # Erasure runs once per user: a late webhook, retry or broadcast
            # must not write PII back for an anonymised account. Users inside
            # the deletion grace still get rows (they can cancel; the purge
            # removes them when the account is anonymised).
            anonymized = (
                self._db.query(User.anonymized_at).filter(User.id == uid).scalar()
            )
            if anonymized is not None:
                return
            InboxService(self._db).record(
                user_id=uid,
                event=event.value,
                title=copy.title,
                body=copy.body,
                reference=str(context.get("reference") or "") or None,
            )
        except Exception as exc:  # noqa: BLE001
            try:
                self._db.rollback()
            except Exception:  # noqa: BLE001, S110
                pass
            log.warning(
                "notify: inbox write failed event=%s user=%s err=%s",
                event.value, user_id, type(exc).__name__,
            )

    # ── Best-effort audit logging (Task 13) ──────────────────────────────
    #
    # Every channel send records a notification_logs row: pending → sent /
    # failed. The writes are wrapped so a logging failure can NEVER break
    # the underlying send — an audit-trail hiccup must not cost a user their
    # receipt or token. When ``self._db`` is None (legacy unit tests that
    # construct the service without a session) logging is skipped entirely.

    def _log_service(self) -> "NotificationLogService":
        # Lazy import (not top-level) to avoid pulling the notification_log
        # service — and the SQLAlchemy model graph it imports — at module
        # import time; a top-level import here reintroduces the cycle the
        # three wrappers were written to avoid. Factored into one helper so
        # the import lives in exactly one place.
        from app.services.notification_log_service import (  # noqa: PLC0415
            NotificationLogService,
        )
        return NotificationLogService(db=self._db)

    def _log_pending(
        self,
        *,
        user_id: str | None,
        event: NotificationEvent,
        channel: NotificationChannel,
        provider: str,
    ) -> NotificationLog | None:
        if self._db is None:
            return None
        try:
            uid: UUID | None = None
            if user_id:
                try:
                    uid = UUID(user_id)
                except (TypeError, ValueError):
                    uid = None
            return self._log_service().record_pending(
                user_id=uid, event=event.value, channel=channel, provider=provider,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "notify: log record_pending failed event=%s channel=%s err=%s",
                event.value, channel.value, exc,
            )
            return None

    def _log_sent(self, row: NotificationLog | None) -> None:
        if self._db is None or row is None:
            return
        try:
            self._log_service().mark_sent(row)
        except Exception as exc:  # noqa: BLE001
            log.warning("notify: log mark_sent failed err=%s", exc)

    def _log_failed(self, row: NotificationLog | None, *, error: str) -> None:
        if self._db is None or row is None:
            return
        try:
            self._log_service().mark_failed(row, error=error)
        except Exception as exc:  # noqa: BLE001
            log.warning("notify: log mark_failed failed err=%s", exc)

    async def _maybe_email(
        self,
        *,
        user_id: str,
        user_email: str,
        event: NotificationEvent,
        context: dict[str, Any],
    ) -> None:
        if not user_email:
            return
        tpl = _EMAIL_TEMPLATES.get(event)
        if tpl is None:
            return
        try:
            html, text = render_email(tpl, context)
        except Exception as exc:
            log.warning(
                "notify: render failed event=%s tpl=%s err=%s",
                event.value, tpl, exc,
            )
            return
        subject = _email_subject(event, context)
        log_row = self._log_pending(
            user_id=user_id, event=event,
            channel=NotificationChannel.email, provider="resend",
        )
        try:
            await self._email.send_text(
                to=user_email, subject=subject, html=html, text=text,
            )
        except Exception as exc:
            self._log_failed(log_row, error=str(exc))
            log.warning(
                "notify: email send failed event=%s to=%s err=%s",
                event.value, user_email, exc,
            )
        else:
            self._log_sent(log_row)

    async def _maybe_push(
        self, *, user_id: str, event: NotificationEvent, context: dict[str, Any]
    ) -> None:
        copy = _push_copy(event, context)
        if copy is None:
            return
        data = {
            "event":     event.value,
            "reference": str(context.get("reference", "")),
        }

        if self._push_tokens is None:
            # Legacy mode (Sprint 3 default + tests that predate
            # push-tokens storage) — one call per user, no fcm_token.
            # One audit row per dispatch: pending → sent / failed.
            log_row = self._log_pending(
                user_id=user_id, event=event,
                channel=NotificationChannel.push, provider="fcm",
            )
            try:
                await self._push.send(
                    user_id=user_id, title=copy.title, body=copy.body, data=data,
                )
            except Exception as exc:
                self._log_failed(log_row, error=str(exc))
                log.warning(
                    "notify: push send failed event=%s user=%s err=%s",
                    event.value, user_id, exc,
                )
            else:
                self._log_sent(log_row)
            return

        # Token-aware mode — real FCM. Fan out one send per registered
        # device and evict registrations that FCM reports as dead.
        #
        # We DON'T create the pending audit row up front: a user with no
        # registered device is the expected steady state, not a delivery
        # failure, so it must leave no row at all (otherwise the failure
        # bucket fills with the no-token baseline and stops signalling
        # delivery health). The pending row is created only once we know
        # there's at least one device to send to.
        try:
            tokens = self._push_tokens.list_for_user(user_id=UUID(user_id))
        except Exception as exc:
            # The lookup itself errored — a genuine fault worth auditing.
            # Create a row and immediately mark it failed so the error is
            # captured (no row existed yet at this point).
            log_row = self._log_pending(
                user_id=user_id, event=event,
                channel=NotificationChannel.push, provider="fcm",
            )
            self._log_failed(log_row, error=str(exc))
            log.warning(
                "notify: push device lookup failed event=%s user=%s err=%s",
                event.value, user_id, exc,
            )
            return
        if not tokens:
            # No devices to send to — nothing was attempted at the provider,
            # so there's nothing to audit. Write NO row (see comment above).
            return

        # One push audit row per dispatch (not per device): pending before
        # the send(s), sent if ≥1 device succeeds, failed if every device
        # fails.
        log_row = self._log_pending(
            user_id=user_id, event=event,
            channel=NotificationChannel.push, provider="fcm",
        )

        # Imported lazily so the legacy Sprint 3 tests (which never
        # exercise FCM) don't pay the google-auth import cost.
        from app.integrations.push.fcm import DeadFCMToken  # noqa: PLC0415

        any_sent = False
        last_error: str | None = None
        for row in tokens:
            try:
                await self._push.send(
                    user_id=user_id,
                    fcm_token=row.fcm_token,
                    title=copy.title, body=copy.body, data=data,
                )
            except DeadFCMToken as exc:
                last_error = str(exc) or "dead fcm token"
                try:
                    self._push_tokens.delete_by_fcm_token(fcm_token=row.fcm_token)
                except Exception as exc:
                    log.warning(
                        "notify: dead-device eviction failed user=%s err=%s",
                        user_id, exc,
                    )
            except Exception as exc:
                last_error = str(exc)
                log.warning(
                    "notify: push send failed event=%s user=%s err=%s",
                    event.value, user_id, exc,
                )
            else:
                any_sent = True

        if any_sent:
            self._log_sent(log_row)
        else:
            self._log_failed(log_row, error=last_error or "all device sends failed")


def _email_subject(event: NotificationEvent, ctx: dict[str, Any]) -> str:
    if event is NotificationEvent.bill_success:
        if ctx.get("partial"):
            return f"Partial delivery: ₦{ctx.get('delivered_amount')} sent"
        return f"Your ₦{ctx.get('amount')} {ctx.get('tx_type_label')} is on its way"
    if event is NotificationEvent.bill_failure_refund:
        return f"Refund: ₦{ctx.get('amount')} back in your wallet"
    if event is NotificationEvent.wallet_funded:
        return f"Wallet funded: ₦{ctx.get('amount')}"
    if event is NotificationEvent.electricity_token_delivered:
        return f"Electricity token: ₦{ctx.get('amount')} on meter {ctx.get('meter_number')}"
    if event is NotificationEvent.cable_activated:
        verb = "renewed" if ctx.get("mode") == "renew" else "activated"
        return f"{ctx.get('provider_label', 'Cable')} {verb}: {ctx.get('plan_name', '')}"
    if event is NotificationEvent.showmax_voucher_delivered:
        return f"Your Showmax voucher: {ctx.get('plan_name', '')}"
    if event is NotificationEvent.education_pins_delivered:
        return f"Your exam PINs: {ctx.get('plan_name', '')}"
    if event is NotificationEvent.kyc_verification_success:
        return "You're verified"
    if event is NotificationEvent.kyc_verification_failed:
        return "We couldn't verify your identity"
    if event is NotificationEvent.account_deletion_requested:
        return "Your Timpbills account deletion request"
    if event is NotificationEvent.anchor_account_opened:
        return "Your Timpbills account is ready"
    if event is NotificationEvent.anchor_money_received:
        return f"Money received: ₦{ctx.get('amount')}"
    if event is NotificationEvent.anchor_account_moved:
        return "Your new Timpbills account number"
    if event is NotificationEvent.anchor_bvn_needed:
        return "Verify your BVN to use your balance"
    if event is NotificationEvent.dva_retiring_reminder:
        return "Your old Timpbills account number stops soon"
    if event is NotificationEvent.frozen_balance_reminder:
        return "Your Timpbills balance is waiting for you"
    if event in _FIXED_COPY:
        return _FIXED_COPY[event][0]
    if event is NotificationEvent.app_update_required:
        if ctx.get("reminder"):
            return f"Reminder: please update Timpbills before {ctx['date']}"
        return f"Please update Timpbills before {ctx['date']}"
    if event is NotificationEvent.bank_transfer_successful:
        return "Transfer successful"
    if event is NotificationEvent.bank_transfer_failed:
        return "Transfer failed"
    if event is NotificationEvent.bank_transfer_reversed:
        return "Transfer returned"
    if event is NotificationEvent.p2p_sent:
        return f"Money sent: ₦{ctx.get('amount')}"
    if event is NotificationEvent.p2p_received:
        return f"Money received: ₦{ctx.get('amount')}"
    if event is NotificationEvent.BIOMETRIC_ENABLED:
        return "Biometric sign in was turned on"
    if event is NotificationEvent.BIOMETRIC_SIGN_IN:
        return "New sign in to your Timpbills account"
    return "Timpbills notification"


# ─── Convenience context builders ───────────────────────────────────────

def build_bill_context(
    *,
    tx_type: str,
    amount: Decimal,
    destination: str,
    reference: str,
    when: str,
    partial: bool = False,
    delivered_amount: Decimal | None = None,
    shortfall: Decimal | None = None,
) -> dict[str, Any]:
    """Shape the context dict the bill_success / bill_failure_refund
    templates expect. Keeping this in one place means template additions
    don't require visiting every call site."""
    ctx: dict[str, Any] = {
        "tx_type_label": _TX_TYPE_LABELS.get(tx_type, tx_type),
        "amount":        str(amount),
        "destination":   destination,
        "reference":     reference,
        "when":          when,
        "partial":       partial,
    }
    if partial:
        ctx["delivered_amount"] = str(delivered_amount or amount)
        ctx["shortfall"]        = str(shortfall or Decimal("0.00"))
    return ctx


def build_referral_reward_context(*, amount: Decimal, reference: str) -> dict[str, Any]:
    """Context for referral_reward_credited. Money pre-formatted like
    ``build_money_received_context``."""
    return {"amount": f"{amount:,.2f}", "reference": reference}


def build_wallet_funded_context(
    *, amount: Decimal, balance: Decimal, reference: str, channel: str | None = None,
) -> dict[str, Any]:
    return {
        "amount":    str(amount),
        "balance":   str(balance),
        "reference": reference,
        "channel":   channel,
    }


def build_money_received_context(
    *,
    amount: Decimal,
    balance: Decimal,
    reference: str,
    sender_name: str | None = None,
) -> dict[str, Any]:
    """Context for anchor_money_received. Money is pre-formatted with two
    decimals and thousands separators; a blank sender is omitted."""
    return {
        "amount":      f"{amount:,.2f}",
        "balance":     f"{balance:,.2f}",
        "reference":   reference,
        "sender_name": (sender_name or "").strip() or None,
    }


def _naira(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def build_account_moved_context(*, bank_name: str, account_number: str) -> dict[str, Any]:
    """Context for anchor_account_moved. The account number goes to its owner
    only (push and email); callers never log it."""
    return {"bank_name": bank_name, "account_number": account_number}


def build_bvn_needed_context(*, amount: Decimal | None) -> dict[str, Any]:
    """Context for anchor_bvn_needed. ``amount`` is the frozen balance, or
    None/zero when the user only holds an old account number."""
    return {"amount": _naira(amount) if amount else None}


def build_app_update_context(*, date_text: str, reminder: bool) -> dict[str, Any]:
    """Context for app_update_required. ``date_text`` is the pre-formatted day the
    minimum build is raised, e.g. "14 January 2027". ``reminder`` picks the copy."""
    return {"date": date_text, "reminder": reminder}


def build_frozen_reminder_context(*, amount: Decimal) -> dict[str, Any]:
    return {"amount": _naira(amount)}


def build_dva_retiring_context(
    *, date_text: str, bank_name: str, account_number: str
) -> dict[str, Any]:
    """``date_text`` is the pre-formatted last day, e.g. "12 January 2027"."""
    return {"date": date_text, "bank_name": bank_name, "account_number": account_number}


def build_bank_transfer_context(
    *,
    amount: Decimal,
    reference: str,
    account_name: str,
    bank_name: str,
    refund: Decimal | None = None,
) -> dict[str, Any]:
    """Context for bank_transfer_successful / _failed / _reversed. Never carries
    the account number or the narration. ``refund`` is the total that came back
    (amount, fee and stamp duty) on a failed or reversed transfer."""
    return {
        "amount": _naira(amount),
        "reference": reference,
        "account_name": account_name,
        "bank_name": bank_name,
        "refund": _naira(refund) if refund else None,
    }


def build_p2p_sent_context(
    *,
    amount: Decimal,
    balance: Decimal,
    reference: str,
    recipient_name: str,
    narration: str | None = None,
) -> dict[str, Any]:
    """Context for p2p_sent (sender push + email). Names are the full
    verified names from the transaction meta."""
    return {
        "amount": _naira(amount),
        "balance": _naira(balance),
        "reference": reference,
        "recipient_name": recipient_name,
        "narration": (narration or "").strip() or None,
    }


def build_p2p_received_context(
    *,
    amount: Decimal,
    balance: Decimal,
    reference: str,
    sender_name: str,
    narration: str | None = None,
    over_cap: bool = False,
    suppress_push: bool = False,
) -> dict[str, Any]:
    """Context for p2p_received. ``over_cap`` (wallet spend-locked after the
    credit, N8) swaps the balance sentence for the upgrade copy;
    ``suppress_push`` is set when the transfer paid a request and the
    requester gets money_request_paid instead (the email still goes)."""
    return {
        "amount": _naira(amount),
        "balance": _naira(balance),
        "reference": reference,
        "sender_name": sender_name,
        "narration": (narration or "").strip() or None,
        "over_cap": bool(over_cap),
        "suppress_push": bool(suppress_push),
    }


def build_money_request_received_context(
    *, amount: Decimal, requester_name: str, request_id: str
) -> dict[str, Any]:
    """Push only. Never carries the narration (it is on the Requests screen)."""
    return {
        "amount": _naira(amount),
        "requester_name": requester_name,
        "reference": request_id,
    }


def build_money_request_paid_context(
    *,
    amount: Decimal,
    balance: Decimal,
    payee_name: str,
    reference: str,
    over_cap: bool = False,
) -> dict[str, Any]:
    return {
        "amount": _naira(amount),
        "balance": _naira(balance),
        "payee_name": payee_name,
        "reference": reference,
        "over_cap": bool(over_cap),
    }


def build_money_request_declined_context(
    *, amount: Decimal, payee_name: str, request_id: str
) -> dict[str, Any]:
    return {
        "amount": _naira(amount),
        "payee_name": payee_name,
        "reference": request_id,
    }


def _dispatch_safely(user_id: UUID, user_email: str | None, event: NotificationEvent,
                     context: dict[str, Any]) -> None:
    """Queue one notification. Never raises."""
    try:
        from app.workers.tasks.notification_tasks import dispatch_delay  # noqa: PLC0415

        dispatch_delay(
            user_id=str(user_id), user_email=user_email or "", event=event, context=context
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("notify queue failed event=%s err=%s", event.value, type(exc).__name__)


def notify_money_request_received(db: Any, request_id: UUID) -> bool:
    """Task 7 calls this after it commits a new request. Push to the payee
    only. Never raises; returns whether a push was queued."""
    try:
        from app.db.models.money_request import MoneyRequest  # noqa: PLC0415
        from app.db.models.user import User  # noqa: PLC0415
        from app.services.p2p_recipient_service import display_name  # noqa: PLC0415

        req = db.get(MoneyRequest, request_id)
        if req is None:
            return False
        requester = db.get(User, req.requester_id)
        payee = db.get(User, req.payee_id)
        if requester is None or payee is None:
            return False
        _dispatch_safely(
            payee.id,
            None,
            NotificationEvent.money_request_received,
            build_money_request_received_context(
                amount=Decimal(req.amount),
                requester_name=display_name(requester),
                request_id=str(req.id),
            ),
        )
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("notify money_request_received failed err=%s", type(exc).__name__)
        return False


def notify_money_request_declined(db: Any, request_id: UUID) -> bool:
    """Task 7 calls this after it commits a decline. Push to the requester."""
    try:
        from app.db.models.money_request import MoneyRequest  # noqa: PLC0415
        from app.db.models.user import User  # noqa: PLC0415
        from app.services.p2p_recipient_service import display_name  # noqa: PLC0415

        req = db.get(MoneyRequest, request_id)
        if req is None:
            return False
        requester = db.get(User, req.requester_id)
        payee = db.get(User, req.payee_id)
        if requester is None or payee is None:
            return False
        _dispatch_safely(
            requester.id,
            None,
            NotificationEvent.money_request_declined,
            build_money_request_declined_context(
                amount=Decimal(req.amount),
                payee_name=display_name(payee),
                request_id=str(req.id),
            ),
        )
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("notify money_request_declined failed err=%s", type(exc).__name__)
        return False


def build_electricity_token_context(
    *,
    token: str,
    units: str | None,
    service_id: str,
    meter_number: str,
    amount: Decimal,
    reference: str,
    when: str,
    disco_label: str | None = None,
) -> dict[str, Any]:
    """Shape the context dict the electricity_token_delivered template
    expects. `disco_label` is a display label (e.g. "Ikeja Electric")
    resolved by the caller — we fall back to service_id if None so the
    email still renders a sensible value if the caller forgets."""
    return {
        "token":        token,
        "units":        units or "",
        "service_id":   service_id,
        "disco_label":  disco_label or service_id,
        "meter_number": meter_number,
        "amount":       str(amount),
        "reference":    reference,
        "when":         when,
    }


def build_cable_activated_context(
    *,
    service_id: str,
    smartcard_number: str,
    mode: str,                   # "renew" | "change"
    plan_code: str,
    plan_name: str,
    amount: Decimal,
    reference: str,
    when: str,
    provider_label: str | None = None,
) -> dict[str, Any]:
    """Shape the context dict for cable_activated. `provider_label` is
    the display form (e.g. "DStv"); falls back to service_id if None.
    `mode` drives whether the copy reads "renewed" or "activated"."""
    return {
        "service_id":       service_id,
        "provider_label":   provider_label or service_id.upper(),
        "smartcard_number": smartcard_number,
        "mode":             mode,
        "plan_code":        plan_code,
        "plan_name":        plan_name,
        "amount":           str(amount),
        "reference":        reference,
        "when":             when,
    }


def build_showmax_voucher_context(
    *,
    voucher: str,
    plan_name: str,
    amount: Decimal,
    reference: str,
    when: str,
) -> dict[str, Any]:
    """Context for showmax_voucher_delivered. ``voucher`` is a secret: it
    is rendered into the email only, and the push copy deliberately
    ignores it."""
    return {
        "voucher":   voucher,
        "plan_name": plan_name,
        "amount":    str(amount),
        "reference": reference,
        "when":      when,
    }


def build_education_pins_context(
    *,
    items: list[dict],
    plan_name: str,
    quantity: int,
    amount: Decimal,
    reference: str,
    when: str,
) -> dict[str, Any]:
    """Context for education_pins_delivered. ``items`` hold secrets: they
    are rendered into the email only, and the push copy ignores them."""
    kind = items[0].get("kind") if items else "pin"
    return {
        "items": [
            {"value": i.get("value", ""), "serial": i.get("serial") or ""}
            for i in items
        ],
        "item_label": "Token" if kind == "token" else "PIN",
        "plan_name": plan_name,
        "quantity":  quantity,
        "amount":    str(amount),
        "reference": reference,
        "when":      when,
    }


_TX_TYPE_LABELS = {
    "airtime":     "airtime",
    "data":        "data",
    "electricity": "electricity token",
    "cable":       "cable TV",
    "showmax":     "Showmax",
    "flight":      "flight",
    "education":   "exam PIN",
    "international_airtime": "international airtime",
    "gift_card":   "Gift card",
    "betting":     "betting funding",
    "epin":        "recharge cards",
}


_VERIFICATION_TYPE_LABELS = {
    "bvn": "BVN",
    "nin": "NIN",
}


_BIOMETRIC_METHOD_LABELS = {
    "face_id": "Face ID",
    "touch_id": "Touch ID",
    "fingerprint": "Fingerprint",
    "face": "Face unlock",
}
_BIOMETRIC_DEVICE_LABELS = {"ios": "an iPhone", "android": "an Android phone"}


def build_biometric_enabled_context(
    *, biometric_type: str, platform: str
) -> dict[str, Any]:
    """Shape the context for biometric_enabled. No em/en dashes."""
    return {
        "method": _BIOMETRIC_METHOD_LABELS.get(biometric_type, "Biometric sign in"),
        "device": _BIOMETRIC_DEVICE_LABELS.get(platform, "a new device"),
    }


_BIOMETRIC_SIGN_IN_METHODS = {
    "face_id": "Face ID",
    "touch_id": "Touch ID",
    "fingerprint": "fingerprint",
    "face": "face unlock",
}


def build_biometric_sign_in_context(
    *,
    biometric_type: str,
    platform: str,
    signed_in_at: datetime,
    not_me_url: str,
) -> dict[str, Any]:
    """Shape the context for biometric_sign_in. Time is shown in WAT
    (Africa/Lagos), e.g. "27 Nov 2026, 5:30 PM WAT". No em/en dashes."""
    if signed_in_at.tzinfo is None:
        signed_in_at = signed_in_at.replace(tzinfo=UTC)
    local = signed_in_at.astimezone(ZoneInfo("Africa/Lagos"))
    hour = local.hour % 12 or 12
    time_str = (
        f"{local.strftime('%d %b %Y')}, {hour}:{local.minute:02d} "
        f"{'AM' if local.hour < 12 else 'PM'} WAT"
    )
    return {
        "method": _BIOMETRIC_SIGN_IN_METHODS.get(biometric_type, "biometric sign in"),
        "device": _BIOMETRIC_DEVICE_LABELS.get(platform, "a new device"),
        "time": time_str,
        "not_me_url": not_me_url,
    }


def build_dva_context(
    *,
    status: str,
    account_number: str | None = None,
    bank_name: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Shape the push/in-app context for dva_ready / dva_failed. No em/en
    dashes in any string that reaches the user."""
    return {
        "status": status,
        "account_number": account_number or "",
        "bank_name": bank_name or "",
        "reason": reason or "",
    }


def build_kyc_context(
    *,
    verification_type: str,               # "bvn" | "nin"
    status: str,                          # "success" | "failed"
    tier: int | None = None,              # numeric tier after (success only)
    wallet_cap_label: str | None = None,  # e.g. "₦500,000" or "Unlimited" (success only) — fully
                                           # formatted by the caller so this module has no opinion
                                           # on currency formatting or the KYC tier-cap table.
) -> dict[str, Any]:
    """Shape the context dict for kyc_verification_success / _failed.
    `tier` and `wallet_cap_label` are only meaningful on success — the
    caller (KycService) resolves them from the user's actual live tier,
    not blindly from the record, so a stale/duplicate pending record
    confirmed late never reports a lower tier than the user already
    has (see KycService._notify_kyc_verification_result)."""
    return {
        "verification_type_label": _VERIFICATION_TYPE_LABELS.get(
            verification_type, verification_type.upper()
        ),
        "status": status,
        "tier": tier,
        "wallet_cap_label": wallet_cap_label,
    }
