"""settle_anchor_nip_transfers: the NIP backstop (phase 6, Task 4: L18, R6-p6)."""
# ruff: noqa: F811 (shared fixtures are imported from the bank service tests)

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from app.db.models._enums import NipStatus, TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.workers.tasks.anchor_tasks import settle_anchor_nip_transfers_impl
from tests.services.test_anchor_money_service_bank import (  # noqa: F401
    DEP_A,
    _bal,
    _enabled,
    _land_credits,
    _nip,
    _prior_bank_transfers,
    _send,
    _txs,
    env,
    logs,
)
from tests.services.test_anchor_nip_settle import _capture_notifications  # noqa: F401


def _sweep(env):
    @contextmanager
    def scope():
        yield env.db

    return settle_anchor_nip_transfers_impl(
        scope, env.fake, env.redis, now=lambda: env.clock["now"]
    )


def _later(env, **kw):
    env.clock["now"] = datetime.now(UTC) + timedelta(**kw)


async def _record_late(env, row):
    """Anchor received the create after all (the request timed out)."""
    return await env.fake.create_nip_transfer(
        source_account_id=DEP_A,
        counterparty_id="cp-1",
        amount_kobo=row.amount_kobo,
        reference=f"{row.base_reference}-a1",
        reason="x",
    )


async def test_sweep_sending_lookup_only_never_creates(env):
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00")
    row = _nip(env)
    assert row.status == NipStatus.sending
    await _record_late(env, row)
    _later(env, minutes=3)
    await _sweep(env)
    row = _nip(env)
    assert row.status == NipStatus.pending and row.anchor_transfer_id
    assert len(env.fake._transfers) == 1  # found by reference, nothing re-created
    assert _bal(env) == Decimal("49900.00")


async def test_sweep_sending_young_row_is_left_alone(env):
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00")
    _later(env, seconds=30)
    await _sweep(env)
    assert _nip(env).status == NipStatus.sending


async def test_sweep_sending_absent_after_2min_fails_and_refunds_fee(env, _capture_notifications):
    _prior_bank_transfers(env, 3)
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00", fee="10.00")
    _later(env, minutes=3)
    await _sweep(env)
    await _land_credits(env)
    assert _nip(env).status == NipStatus.failed
    assert _txs(env, TransactionType.bank_transfer)[-1].status == TransactionStatus.failed
    assert _bal(env) == Decimal("50000.00")
    assert not [t for t in env.fake._transfers.values() if t.kind == "NIP"]
    assert [e.value for _, e, _ in _capture_notifications] == ["bank_transfer_failed"]
    await _sweep(env)  # a second pass moves nothing
    assert len(_txs(env, TransactionType.refund)) == 1


async def test_sweep_pending_settles_missed_webhook(env):
    await _send(env, "100.00")
    row = _nip(env)
    env.fake.settle_nip(row.anchor_transfer_id, "COMPLETED")
    _later(env, minutes=3)
    await _sweep(env)
    assert _nip(env).status == NipStatus.successful


async def test_sweep_pending_not_due_is_skipped(env):
    await _send(env, "100.00")
    row = _nip(env)
    env.fake.settle_nip(row.anchor_transfer_id, "COMPLETED")
    _later(env, seconds=30)
    await _sweep(env)
    assert _nip(env).status == NipStatus.pending


async def test_sweep_pending_backoff_schedule(env):
    await _send(env, "100.00")
    row_id = _nip(env).id
    seen = []
    for _ in range(6):
        await env.svc.sweep_nip_row(row_id)
        row = _nip(env)
        seen.append((row.next_check_at - env.clock["now"].replace(tzinfo=None)
                     if row.next_check_at.tzinfo is None
                     else row.next_check_at - env.clock["now"]).total_seconds() / 60)
    assert seen == [5, 10, 30, 60, 60, 60]
    assert _nip(env).status == NipStatus.pending


async def test_stuck_alert_once_after_1h_never_auto_fails(env, logs):  # noqa: F811
    await _send(env, "100.00")
    row_id = _nip(env).id
    _later(env, minutes=61)
    for _ in range(3):
        await env.svc.sweep_nip_row(row_id)
    assert logs.text.count("anchor_nip_stuck") == 1
    row = _nip(env)
    assert row.status == NipStatus.pending and row.stuck_alerted_at is not None
    assert _txs(env, TransactionType.bank_transfer)[0].status == TransactionStatus.processing


async def test_slow_flag_after_30_min(env):
    await _send(env, "100.00")
    row_id = _nip(env).id
    _later(env, minutes=10)
    await env.svc.sweep_nip_row(row_id)
    assert not (_txs(env, TransactionType.bank_transfer)[0].meta or {}).get("slow")
    _later(env, minutes=31)
    await env.svc.sweep_nip_row(row_id)
    assert _txs(env, TransactionType.bank_transfer)[0].meta["slow"] is True


async def test_sweep_orphan_bank_tx_without_nip_row_fails_and_refunds_fee(env):
    """R6-p6: the fee was taken, the process died before the NIP row existed."""
    old = datetime.now(UTC) - timedelta(minutes=30)
    fee_tx = Transaction(
        user_id=env.a,
        reference=f"TMPF{uuid4().hex[:16]}",
        type=TransactionType.transfer_fee,
        status=TransactionStatus.processing,
        amount=Decimal("10.00"),
        meta={},
        created_at=old,
    )
    env.db.add(fee_tx)
    tx = Transaction(
        user_id=env.a,
        reference=f"TMPB{uuid4().hex[:16]}",
        type=TransactionType.bank_transfer,
        status=TransactionStatus.pending,
        amount=Decimal("100.00"),
        meta={"fee_reference": fee_tx.reference},
        created_at=old,
    )
    env.db.add(tx)
    young = Transaction(
        user_id=env.a,
        reference=f"TMPB{uuid4().hex[:16]}",
        type=TransactionType.bank_transfer,
        status=TransactionStatus.pending,
        amount=Decimal("100.00"),
        meta={},
    )
    env.db.add(young)
    env.db.commit()
    young_id = young.id
    await _sweep(env)
    env.db.expire_all()
    assert env.db.get(Transaction, tx.id).status == TransactionStatus.failed
    assert env.db.get(Transaction, tx.id).meta["failure_code"] == "anchor_nip_orphan"
    assert env.db.get(Transaction, young_id).status == TransactionStatus.pending
    assert len(_txs(env, TransactionType.refund)) == 1
    await _sweep(env)
    assert len(_txs(env, TransactionType.refund)) == 1
