"""Reconciler and NIP transfers (phase 6, Task 4: L19, R5-p6)."""
# ruff: noqa: F811 (shared fixtures are imported from the bank service tests)

from datetime import timedelta
from decimal import Decimal

from app.db.models.anchor_account import AnchorAccount
from app.services.anchor_reconcile_service import AnchorReconcileService, ReconcileOutcome
from tests.services.test_anchor_money_service_bank import (  # noqa: F401
    DEP_A,
    _bal,
    _enabled,
    _land_credits,
    _nip,
    _send,
    env,
)


def _reconcile(env):
    acct = env.db.query(AnchorAccount).filter_by(user_id=env.a).one()
    svc = AnchorReconcileService(env.db, env.fake, now=lambda: env.clock["now"])
    return svc.reconcile_account(acct.id)


async def test_reconcile_skips_pending_nip_user(env):
    await _send(env, "10000.00")
    assert await _reconcile(env) is ReconcileOutcome.skipped_in_flight


async def test_reconcile_skips_sending_nip_user(env):
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00")
    assert await _reconcile(env) is ReconcileOutcome.skipped_in_flight


async def test_reconcile_stops_skipping_stuck_row(env):
    await _send(env, "10000.00")  # Anchor is ahead by the duty reservation
    env.clock["now"] += timedelta(hours=2)
    outcome = await _reconcile(env)
    assert outcome is not ReconcileOutcome.skipped_in_flight


async def test_reconcile_matched_after_sync_failed(env):
    """Anchor never debited, the mirror never debited: no drift (R5-p6)."""
    env.fake.set_nip_outcome("FAILED", "INVALID_ACCOUNT")
    await _send(env, "100.00")
    assert await _reconcile(env) is ReconcileOutcome.matched


async def test_reconcile_matched_after_failed_after_pending(env):
    """Debited at create, returned by Anchor, settle_nip credits the mirror once.
    The return shape is unverified (sandbox cannot produce it)."""
    await _send(env, "10000.00")
    row = _nip(env)
    failed = env.fake.settle_nip(row.anchor_transfer_id, "FAILED", "SYSTEM_UNAVAILABLE")
    env.svc.settle_nip(row.id, failed)
    await _land_credits(env)
    assert _bal(env) == Decimal("50000.00")
    assert env.fake._balances[DEP_A] == 5_000_000
    assert await _reconcile(env) is ReconcileOutcome.matched


async def test_reconcile_does_not_skip_unbooked_sending_row(env):
    """S2: Anchor holds the transfer (id known) but the mirror never followed."""
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00")
    row = _nip(env)
    row.anchor_transfer_id = "anc-known"
    env.db.commit()
    assert await _reconcile(env) is not ReconcileOutcome.skipped_in_flight


async def test_reconcile_stops_skipping_old_sending_row(env):
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00")
    env.clock["now"] += timedelta(hours=2)
    assert await _reconcile(env) is not ReconcileOutcome.skipped_in_flight
