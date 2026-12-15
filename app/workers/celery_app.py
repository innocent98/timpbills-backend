"""Celery application + beat schedule."""

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings
from app.core.sentry_setup import setup_sentry

# Worker process needs its own Sentry init; web + worker run as separate
# processes so they don't share the SDK state.
setup_sentry()


celery_app = Celery(
    "timpbills",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=[
        "app.workers.tasks.reconcile_tasks",
        "app.workers.tasks.notification_tasks",
        "app.workers.tasks.referral_tasks",
        "app.workers.tasks.account_tasks",
        "app.workers.tasks.gift_card_tasks",
        "app.workers.tasks.sogo_bill_tasks",
        "app.workers.tasks.anchor_tasks",
        "app.workers.tasks.anchor_freeze_tasks",
        "app.workers.tasks.ops_tasks",
        "app.workers.tasks.admin_tasks",
        "app.workers.tasks.earn_tasks",
        "app.workers.tasks.aml_tasks",
        "app.workers.tasks.business_tasks",
        "app.workers.tasks.card_tasks",
        "app.workers.tasks.pocket_tasks",
        "app.workers.tasks.broadcast_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    # Broadcasts to every user run on their own queue with their own worker
    # (broadcast-worker in the compose files), so they never delay receipts or
    # money jobs on the default queue.
    task_routes={"app.workers.tasks.broadcast_tasks.*": {"queue": "broadcasts"}},
)
# Eager mode lives in tests/conftest.py — the Celery module is
# imported before the autouse fixture can flip FORCE_FAKE_PROVIDERS,
# so a settings-based read here would be dead code (prod reads False,
# tests are overridden by conftest regardless). Keeping the flag
# exclusively in the test harness makes the production config less
# "clever" and the one place that toggles eager behavior obvious.

celery_app.conf.beat_schedule = {
    # Due broadcasts, one batch at a time. ``expires`` stops ticks piling up
    # behind a long run.
    "run-broadcasts-every-min": {
        "task": "app.workers.tasks.broadcast_tasks.run_broadcasts",
        "schedule": crontab(minute="*"),
        "options": {"expires": 55},
    },
    # Business Task B4: read Anchor's KYB status for businesses waiting on it
    # (the fake sends no webhooks; a lost webhook is caught here too).
    "sweep-business-kyb": {
        "task": "app.workers.tasks.business_tasks.sweep_business_kyb",
        "schedule": crontab(minute="*/15"),
    },
    # Business Task B8: merchant QR payments Anchor has not answered yet.
    # Does nothing while no payment is open.
    "sweep-business-payments-every-minute": {
        "task": "app.workers.tasks.business_tasks.sweep_business_payment_rows",
        "schedule": crontab(minute="*"),
    },
    # Business Task B7: business account mirror vs its ledger and vs Anchor.
    "reconcile-business-ledgers-daily": {
        "task": "app.workers.tasks.business_tasks.reconcile_business_ledgers",
        "schedule": crontab(hour=3, minute=41),
    },
    # Business Task B6: suspended businesses and their account freezes match,
    # then risk ratings are recomputed and due reviews opened.
    "reconcile-business-freezes-daily": {
        "task": "app.workers.tasks.business_tasks.reconcile_business_freezes",
        "schedule": crontab(hour=3, minute=53),
    },
    "run-business-reviews-daily": {
        "task": "app.workers.tasks.business_tasks.run_business_reviews",
        "schedule": crontab(hour=4, minute=7),
    },
    # AML Task 5b: Anchor freeze must match the user's access state; alerts and
    # repairs a mismatch (e.g. unfrozen in the Anchor dashboard, or a failed call).
    "reconcile-anchor-freezes-daily": {
        "task": "app.workers.tasks.anchor_freeze_tasks.reconcile_anchor_freezes",
        "schedule": crontab(hour=3, minute=17),
    },
    # AML Task 7: monitoring rules over what is new since the last run. Does
    # nothing while ``aml_engine_mode`` is off.
    "aml-run-rules-every-5min": {
        "task": "app.workers.tasks.aml_tasks.run_rules",
        "schedule": crontab(minute="*/5"),
    },
    # AML Task 6a: transactions without a monitoring facts row (a creation path
    # that skipped TransactionService). Counts only; ops alert until Task 7 (R14).
    "check-transaction-facts-daily": {
        "task": "app.workers.tasks.aml_tasks.check_transaction_facts",
        "schedule": crontab(hour=4, minute=23),
    },
    # Savings pockets: pockets_total matches the open pockets, each pocket its
    # entries, and nothing set aside above the balance. Alerts only (ids).
    "check-pocket-ledger-daily": {
        "task": "app.workers.tasks.pocket_tasks.check_pocket_ledger",
        "schedule": crontab(hour=4, minute=41),
    },
    # Pocket lock: tell the customer once when a finished break or the lock day
    # makes the money movable. Idempotent; does nothing while POCKETS_ENABLED is off.
    "sweep-pocket-lock-ready-every-15min": {
        "task": "app.workers.tasks.pocket_tasks.sweep_pocket_lock_ready",
        "schedule": crontab(minute="*/15"),
    },
    # Two-person approvals older than 24 h are marked expired (and audited).
    "expire-admin-approvals-hourly": {
        "task": "app.workers.tasks.admin_tasks.expire_admin_approvals",
        "schedule": crontab(minute=7),
    },
    # Virtual cards: creating cards (unknown fee, card not yet active at Anchor,
    # refund after 30 minutes). Does nothing while no card is creating.
    "sweep-card-creates-every-2min": {
        "task": "app.workers.tasks.card_tasks.sweep_card_creates",
        "schedule": crontab(minute="*/2"),
    },
    # Card fundings and moves back Anchor has not answered yet (lost answers,
    # PENDING). Does nothing while no card transfer is open.
    "sweep-card-transfers-every-minute": {
        "task": "app.workers.tasks.card_tasks.sweep_card_transfer_rows",
        "schedule": crontab(minute="*"),
    },
    # Each live card's balance at Anchor against our transfers and payments;
    # an ops alert (ids and kobo only) on a difference above ₦1.
    "reconcile-cards-daily": {
        "task": "app.workers.tasks.card_tasks.reconcile_cards",
        "schedule": crontab(hour=4, minute=41),  # 04:41 UTC, 05:41 in Lagos
    },
    # Closing cards: wait for moves, move the money back, cancel at Anchor.
    # Does nothing while no card is closing.
    "sweep-card-terminations-every-5min": {
        "task": "app.workers.tasks.card_tasks.sweep_card_terminations",
        "schedule": crontab(minute="*/5"),
    },
    # Card compliance freezes against the users' access states (and Anchor).
    "reconcile-card-freezes-daily": {
        "task": "app.workers.tasks.card_tasks.reconcile_card_freezes",
        "schedule": crontab(hour=4, minute=47),  # 04:47 UTC, 05:47 in Lagos
    },
    "reconcile-pending-payments-every-2min": {
        "task": "app.workers.tasks.reconcile_tasks.reconcile_pending_payments",
        "schedule": crontab(minute="*/2"),
    },
    "reconcile-gift-cards-every-2min": {
        "task": "app.workers.tasks.gift_card_tasks.reconcile_gift_cards",
        "schedule": crontab(minute="*/2"),
    },
    "reconcile-betting-every-2min": {
        "task": "app.workers.tasks.sogo_bill_tasks.reconcile_betting",
        "schedule": crontab(minute="*/2"),
    },
    "reconcile-epin-every-2min": {
        "task": "app.workers.tasks.sogo_bill_tasks.reconcile_epin",
        "schedule": crontab(minute="*/2"),
    },
    "fetch-pending-epin-packs-every-2min": {
        "task": "app.workers.tasks.sogo_bill_tasks.fetch_pending_epin_packs",
        "schedule": crontab(minute="*/2"),
    },
    "fetch-pending-gift-card-codes-every-2min": {
        "task": "app.workers.tasks.gift_card_tasks.fetch_pending_gift_card_codes",
        "schedule": crontab(minute="*/2"),
    },
    "reconcile-pending-bills-every-2min": {
        "task": "app.workers.tasks.reconcile_tasks.reconcile_pending_bills",
        "schedule": crontab(minute="*/2"),
    },
    # Backend must-fix #2 — recover DVA inbound-funding credits dropped by a
    # crash mid-webhook (dedup row committed before the wallet credit). Same
    # 2-minute cadence; idempotent per tx.reference so it never double-credits.
    "reconcile-dva-funding-every-2min": {
        "task": "app.workers.tasks.reconcile_tasks.reconcile_dva_funding",
        "schedule": crontab(minute="*/2"),
    },
    # Recover DVA *provisioning* stuck when the customeridentification /
    # dedicatedaccount.assign webhooks are missed or rejected: asks Paystack by
    # customer_code whether an account was assigned and backfills it, so the VA
    # never hangs in pending_assign forever. Idempotent vs the live webhook.
    "reconcile-dva-assign-every-2min": {
        "task": "app.workers.tasks.reconcile_tasks.reconcile_pending_dva_assign",
        "schedule": crontab(minute="*/2"),
    },
    # Sprint 5b — nightly referral sweep: re-evaluates pending /
    # referee_cap_pending / clawback_pending rows. Cadence is daily
    # because each bucket is naturally a "tomorrow" problem (daily-cap
    # reset, KYC upgrade, refund-window settle).
    # Anchor account opening: nudge rows whose KYC / account-number webhook was
    # missed. Only calls AnchorAccountService.advance (lease-guarded).
    "sweep-anchor-accounts-every-2min": {
        "task": "app.workers.tasks.anchor_tasks.sweep_anchor_accounts",
        "schedule": crontab(minute="*/2"),
    },
    # Anchor money in: re-run stored inbound events whose first processing
    # failed or found Anchor behind. Idempotent on the Anchor transfer id.
    "replay-anchor-events-every-2min": {
        "task": "app.workers.tasks.anchor_tasks.replay_anchor_events",
        "schedule": crontab(minute="*/2"),
    },
    # Anchor balance reconciliation: compare each Anchor-provider wallet mirror
    # to Anchor, credit missed inbound transfers, keep the drift list, and
    # check the Master float. Never writes a wallet balance directly.
    "reconcile-anchor-balances-every-5min": {
        "task": "app.workers.tasks.anchor_tasks.reconcile_anchor_balances",
        "schedule": crontab(minute="*/5"),
    },
    # Anchor money out: the outbox backstop. Settles queued/sending book
    # transfer rows whose after-commit task never ran or deferred (L8).
    "settle-anchor-book-transfers-every-min": {
        "task": "app.workers.tasks.anchor_tasks.settle_anchor_book_transfers",
        "schedule": crontab(minute="*"),
    },
    # Anchor bank transfers out (phase 6): look up unknown sends by reference,
    # verify pending ones on a backoff, alert once when stuck (never auto-fail).
    "settle-anchor-nip-transfers-every-2min": {
        "task": "app.workers.tasks.anchor_tasks.settle_anchor_nip_transfers",
        "schedule": crontab(minute="*/2"),
    },
    # Phase 7 (L19): daily migration summary and, after the DVA window, the
    # Paystack liability error. Counts and kobo only.
    "anchor-migration-summary-daily": {
        "task": "app.workers.tasks.anchor_tasks.anchor_migration_summary",
        "schedule": crontab(hour=6, minute=0),  # 06:00 UTC, 07:00 in Lagos
    },
    "sweep-referrals-nightly": {
        "task": "app.workers.tasks.referral_tasks.sweep_referrals",
        "schedule": crontab(hour=2, minute=15),  # 02:15 UTC
    },
    # Account-deletion PII purge: anonymize accounts soft-deleted 30+ days
    # ago. Daily is ample; the grace window is measured in days.
    "anonymize-deleted-accounts-daily": {
        "task": "app.workers.tasks.account_tasks.anonymize_deleted_accounts",
        "schedule": crontab(hour=3, minute=0),  # 03:00 UTC
    },
    # Earn (C3): put failed moves back in the pot, retry missed cashback,
    # take back cashback refunded after it was moved. Alarms once a day.
    "earn-sweep-hourly": {
        "task": "app.workers.tasks.earn_tasks.earn_sweep",
        "schedule": crontab(minute=17),
    },
    "earn-alarms-daily": {
        "task": "app.workers.tasks.earn_tasks.earn_alarms",
        "schedule": crontab(hour=7, minute=20),  # 08:20 in Lagos
    },
    # Drop retained BVN/NIN ciphertext once the 5-year AML window has passed.
    "purge-expired-pii-daily": {
        "task": "app.workers.tasks.account_tasks.purge_expired_pii",
        "schedule": crontab(hour=3, minute=30),  # 03:30 UTC
    },
}
