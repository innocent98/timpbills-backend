"""Sogo bills tasks (betting funding): reconcile sweep."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from sqlalchemy.orm import Session

from app.db.models._enums import TransactionType
from app.db.models.transaction import Transaction
from app.db.session import SessionLocal
from app.services.ops_alerts import OpsAlertKind
from app.services.sogo_bill_finaliser import SogoBillFinaliser
from app.workers.celery_app import celery_app
from app.workers.tasks.gift_card_tasks import SogoSweepSpec, reconcile_sogo_orders_impl


async def _bills_lookup(sogo, ref, key):
    """By Sogo's reference when we have it, else by OUR idempotency key (the
    lost-response lookup: a 404 there means Sogo never created the order)."""
    if ref:
        return await sogo.get_bill_transaction(ref, by_key=False)
    return await sogo.get_bill_transaction(key, by_key=True)


def _betting_replay_args(tx: Transaction, meta: dict, key: str) -> dict:
    return {
        "provider": str(meta["bet_provider"]),
        "account_id": str(meta["account_id"]),
        "amount": Decimal(tx.amount) - Decimal(tx.fee),
        "idempotency_key": key,
    }


async def _betting_send(sogo, **kwargs):
    return await sogo.bet_fund(**kwargs)


BETTING_SWEEP = SogoSweepSpec(
    label="betting",
    types=(TransactionType.betting_funding,),
    finaliser=SogoBillFinaliser,
    alert_kind=OpsAlertKind.sogo_bill_unresolved,
    lookup=_bills_lookup,
    build_replay=_betting_replay_args,
    send_replay=_betting_send,
    flag_stuck_processing=True,
)


async def reconcile_betting_impl(db: Session, sogo) -> dict:
    return await reconcile_sogo_orders_impl(db, sogo, BETTING_SWEEP)


@celery_app.task(name="app.workers.tasks.sogo_bill_tasks.reconcile_betting")
def reconcile_betting() -> dict:
    from app.integrations.sogo.factory import select_sogo_client

    db = SessionLocal()
    try:
        return asyncio.run(reconcile_betting_impl(db, select_sogo_client()))
    finally:
        db.close()
