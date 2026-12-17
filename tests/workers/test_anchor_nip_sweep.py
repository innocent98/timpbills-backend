"""settle_anchor_nip_transfers: the NIP backstop (phase 6, Task 4: L18, R6-p6)."""
# ruff: noqa: F811 (shared fixtures are imported from the bank service tests)

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    NipStatus,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.services.anchor_money_service import _aware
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


async def test_sweep_sending_single_absent_lookup_never_fails(env):
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00")
    _later(env, minutes=30)
    await _sweep(env)
    row = _nip(env)
    assert row.status == NipStatus.sending and row.checks == 1


async def test_sweep_sending_absent_3_lookups_and_10min_fails_and_refunds_fee(
    env, _capture_notifications
):
    _prior_bank_transfers(env, 3)
    env.fake.fail_next_nip_create(503)
    await _send(env, "100.00", fee="10.00")
    _later(env, minutes=3)
    await _sweep(env)
    await _sweep(env)
    await _sweep(env)  # 3 lookups but only 3 minutes old: still waiting
    assert _nip(env).status == NipStatus.sending
    _later(env, minutes=11)
    await _sweep(env)
    await _land_credits(env)
    assert _nip(env).status == NipStatus.failed
    assert _nip(env).failure_reason == "absent"
    assert _txs(env, TransactionType.bank_transfer)[-1].status == TransactionStatus.failed
    assert _bal(env) == Decimal("50000.00")
    assert not [t for t in env.fake._transfers.values() if t.kind == "NIP"]
    # the fee came back and nothing else moved: the push says so (I1)
    (_, ev, ctx) = _capture_notifications[0]
    assert ev.value == "bank_transfer_failed" and ctx["refund"] == "10.00"
    await _sweep(env)  # a second pass moves nothing
    assert len(_txs(env, TransactionType.refund)) == 1


async def _closed_as_absent(env):
    env.fake.fail_next_nip_create(503)
    await _send(env, "10000.00")
    _later(env, minutes=11)
    for _ in range(3):
        await _sweep(env)
    row = _nip(env)
    assert row.status == NipStatus.failed and row.failure_reason == "absent"
    return row


async def test_failed_from_absent_found_pending_later_is_booked_not_resent(env, logs):
    row = await _closed_as_absent(env)
    await _record_late(env, row)
    await _sweep(env)
    row = _nip(env)
    assert row.status == NipStatus.pending and row.anchor_transfer_id
    assert _bal(env) == Decimal("50000.00") - Decimal("10050.00")
    tx = _txs(env, TransactionType.bank_transfer)[0]
    assert tx.status == TransactionStatus.processing
    assert "anchor_nip_completed_after_close" in logs.text
    assert len([t for t in env.fake._transfers.values() if t.kind == "NIP"]) == 1
    await _sweep(env)  # a replay books nothing more
    assert _bal(env) == Decimal("50000.00") - Decimal("10050.00")


async def test_failed_from_absent_found_completed_later_settles_success(env):
    row = await _closed_as_absent(env)
    t = await _record_late(env, row)
    env.fake.settle_nip(t.id, "COMPLETED")
    await _sweep(env)
    assert _nip(env).status == NipStatus.successful
    assert _txs(env, TransactionType.bank_transfer)[0].status == TransactionStatus.success


async def test_failed_from_absent_mirror_short_locks_spending_and_retries(env, logs):
    from app.db.models.wallet import Wallet

    row = await _closed_as_absent(env)
    await _record_late(env, row)
    env.db.query(Wallet).filter_by(user_id=env.a).update({"balance": Decimal("5.00")})
    env.db.commit()
    await _sweep(env)
    env.db.expire_all()
    assert env.db.query(Wallet).filter_by(user_id=env.a).one().spend_locked is True
    assert "anchor_mirror_debit_short" in logs.text
    assert _nip(env).status == NipStatus.sending and _nip(env).anchor_transfer_id


async def test_failed_from_absent_never_found_stops_after_24h(env):
    row = await _closed_as_absent(env)
    _later(env, hours=25)
    await _sweep(env)
    assert _nip(env).status == NipStatus.failed
    assert len([t for t in env.fake._transfers.values() if t.kind == "NIP"]) == 0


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
        due = _aware(row.next_check_at)
        seen.append((due - env.clock["now"]).total_seconds() / 60)
    # the clock stands still here, so the milestone cap (30 min slow, 1 h
    # stuck) trims the later steps; the plain backoff is 5, 10, 30, 60, 60
    assert seen[:2] == [5, 10]
    assert all(got <= want for got, want in zip(seen, [5, 10, 30, 60, 60, 60], strict=True))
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


async def test_slow_and_stuck_fire_on_time_on_the_real_schedule(env, logs):
    """I2: sweep at each real next_check_at; the flag and the alert are on time."""
    await _send(env, "100.00")
    row_id = _nip(env).id
    created = _aware(_nip(env).created_at)
    slow_age = stuck_age = None
    for _ in range(15):
        due = _aware(_nip(env).next_check_at)
        env.clock["now"] = due
        await env.svc.sweep_nip_row(row_id)
        age = due - created
        if slow_age is None and _txs(env, TransactionType.bank_transfer)[0].meta.get("slow"):
            slow_age = age
        if stuck_age is None and _nip(env).stuck_alerted_at is not None:
            stuck_age = age
        if stuck_age is not None:
            break
    assert timedelta(minutes=30) <= slow_age <= timedelta(minutes=32)
    assert timedelta(minutes=60) <= stuck_age <= timedelta(minutes=62)
    assert logs.text.count("anchor_nip_stuck") == 1
    assert _nip(env).status == NipStatus.pending


async def test_orphan_with_unresolved_fee_debit_is_deferred(env):
    old = datetime.now(UTC) - timedelta(minutes=30)
    fee_tx = Transaction(
        user_id=env.a, reference=f"TMPF{uuid4().hex[:16]}", type=TransactionType.transfer_fee,
        status=TransactionStatus.pending, amount=Decimal("10.00"), meta={}, created_at=old,
    )
    env.db.add(fee_tx)
    tx = Transaction(
        user_id=env.a, reference=f"TMPB{uuid4().hex[:16]}", type=TransactionType.bank_transfer,
        status=TransactionStatus.pending, amount=Decimal("100.00"),
        meta={"fee_reference": fee_tx.reference}, created_at=old,
    )
    env.db.add(tx)
    env.db.commit()
    # Unresolved means the debit was sent: its book row is open. (A pending
    # charge with no book row was never sent; the sweep closes that one.)
    env.db.add(
        AnchorBookTransfer(
            id=uuid4(), user_id=env.a, transaction_id=fee_tx.id,
            direction=BookDirection.debit, purpose=BookPurpose.fee, status=BookStatus.sending,
            amount_kobo=1_000, base_reference=f"{fee_tx.reference.lower()}-d", last_attempt=1,
        )
    )
    env.db.commit()
    await _sweep(env)
    env.db.expire_all()
    assert env.db.get(Transaction, tx.id).status == TransactionStatus.pending
    env.db.get(Transaction, fee_tx.id).status = TransactionStatus.processing
    env.db.commit()
    await _sweep(env)
    env.db.expire_all()
    assert env.db.get(Transaction, tx.id).status == TransactionStatus.failed
    assert len(_txs(env, TransactionType.refund)) == 1
