"""Ops tool (STAGING ONLY): settle one bank transfer (NIP) as successful, failed or reversed.

Anchor's sandbox cannot reach every NIP outcome, so this feeds a synthetic Anchor
result into the SAME ``AnchorMoneyService.settle_nip`` that the webhook and the
sweep use, so the money, refund, notification and receipt paths can be proven on
staging. It is a script, not an HTTP route: it has no internet-facing surface.
Run INSIDE the staging api container:

    docker compose exec -T api python scripts/simulate_nip_outcome.py \\
        <transaction reference> successful|failed|reversed             # dry run
    ... same arguments plus --apply                                    # settles

Default is a DRY RUN: read only, prints the row id (last 4 characters), its current
status and what would happen, then exits 0. ``--apply`` builds a TransferResult
(COMPLETED, FAILED or REVERSED, with the row's own Anchor transfer id), calls
``settle_nip``, and stamps ``simulated: true`` on the transaction meta. Output
carries ids only (shortened), never names, account numbers or narrations.

Refused (exit 2, nothing done) unless ENVIRONMENT is in SANDBOX_ALIAS_ENVS AND the
configured Anchor base URL host is exactly the sandbox host. The refusal runs
before any database session or Anchor client is opened.

Staging drift to expect. Sandbox NIP really completes within about one second, so a
row that Anchor already completed has moved the money for real. Simulating
``failed`` or ``reversed`` on such a row refunds the user's mirror while Anchor
still holds the payout, which leaves the mirror above Anchor by the amount plus the
levy (the reconciler will show a drift row to acknowledge). The main use is
``reversed`` from ``successful``, to see the return flow. A simulated ``successful``
on a transfer of 10,000 naira or more leaves the mirror 50 naira below Anchor when
the sandbox takes no duty.

A ``sending`` row is settled only when it is older than the purchase grace (the
request path owns a younger one); a young row prints ``too_young`` and exits 3.

Exit codes: 0 dry run, settled or already in that state; 2 refused or not found;
3 settle_nip did not settle it (too_young, pending, unbooked, conflict).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_NOT_SETTLED = 3

SANDBOX_HOST = "api.sandbox.getanchor.co"
OUTCOMES = ("successful", "failed", "reversed")
_ANCHOR_STATUS = {"successful": "COMPLETED", "failed": "FAILED", "reversed": "REVERSED"}
_FAILURE_REASON = {"failed": "SIMULATED_FAILURE", "reversed": "SIMULATED_REVERSAL"}
_WOULD = {
    "successful": "settle as successful (no money moves)",
    "failed": "settle as failed: refund the amount, the stamp duty and the fee",
    "reversed": "settle as reversed: refund the amount, the stamp duty and the fee",
}


def _short(value: object) -> str:
    text = str(value) if value else ""
    return f"...{text[-4:]}" if text else "none"


def refusal(environment: str, base_url: str | None = None, sandbox_host: bool | None = None):
    """The reason this tool must not run here, or None."""
    from app.core.config import SANDBOX_ALIAS_ENVS, settings

    if (environment or "").strip().lower() not in SANDBOX_ALIAS_ENVS:
        return "this tool runs only in staging, development or test"
    if sandbox_host is None:
        url = settings.ANCHOR_BASE_URL if base_url is None else base_url
        sandbox_host = urlparse(url).hostname == SANDBOX_HOST
    if not sandbox_host:
        return "the configured Anchor base URL is not the sandbox host"
    return None


def run(
    db: Any,
    money: Any,
    *,
    environment: str,
    reference: str,
    outcome: str,
    apply: bool,
    sandbox_host: bool | None = None,
    out: Callable[[str], None] = print,
) -> int:
    from app.db.models.anchor_nip_transfer import AnchorNipTransfer
    from app.db.models.transaction import Transaction
    from app.integrations.anchor.schemas import TransferResult

    out(f"environment: {environment}")
    reason = refusal(environment, sandbox_host=sandbox_host)
    if reason is not None:
        out(f"REFUSED: {reason}")
        return EXIT_REFUSED
    if outcome not in OUTCOMES:
        out("REFUSED: outcome must be successful, failed or reversed")
        return EXIT_REFUSED

    tx = db.query(Transaction).filter(Transaction.reference == reference).first()
    row = (
        db.query(AnchorNipTransfer).filter(AnchorNipTransfer.transaction_id == tx.id).first()
        if tx is not None
        else None
    )
    if row is None:
        out("REFUSED: bank transfer not found for that reference")
        return EXIT_REFUSED
    if not row.anchor_transfer_id:
        out("REFUSED: the row has no Anchor transfer id yet; the sweep will look it up")
        return EXIT_REFUSED

    out(f"row: {_short(row.id)}")
    out(f"status: {row.status.value}")
    out(f"amount_kobo: {row.amount_kobo}")
    out(f"simulate: {outcome} ({_ANCHOR_STATUS[outcome]})")
    out(f"would: {_WOULD[outcome]}")
    if not apply:
        out("dry run: nothing written (use --apply to settle)")
        return EXIT_OK

    row_id, tx_id = row.id, tx.id
    result = TransferResult(
        id=row.anchor_transfer_id,
        reference=f"{row.base_reference}-a{max(row.last_attempt or 1, 1)}",
        status=_ANCHOR_STATUS[outcome],
        amount_kobo=int(row.amount_kobo),
        failure_reason=_FAILURE_REASON.get(outcome),
        kind="NIP",
    )
    settled = money.settle_nip(row_id, result)
    name = settled.value
    out(f"settle_nip: {name}")
    if name in ("successful", "failed", "reversed"):
        _stamp_simulated(db, tx_id)
        out("applied: settled and stamped simulated")
        return EXIT_OK
    if name == "noop":
        out("already in that state: nothing to do")
        return EXIT_OK
    out(f"NOT SETTLED: {name}")
    return EXIT_NOT_SETTLED


def _stamp_simulated(db: Any, tx_id: Any) -> None:
    from app.db.models.transaction import Transaction

    db.expire_all()
    tx = db.get(Transaction, tx_id)
    if tx is None:
        return
    tx.meta = {**(tx.meta or {}), "simulated": True}
    db.commit()


def _main(args: argparse.Namespace) -> int:
    from redis.asyncio import Redis

    from app.core.config import settings
    from app.db.session import SessionLocal
    from app.integrations.anchor.factory import select_anchor_client
    from app.services.anchor_money_service import AnchorMoneyService

    reason = refusal(settings.ENVIRONMENT)
    if reason is not None:
        print(f"environment: {settings.ENVIRONMENT}")
        print(f"REFUSED: {reason}")
        return EXIT_REFUSED
    db = SessionLocal()
    try:
        money = None
        if args.apply:
            redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
            money = AnchorMoneyService(db, select_anchor_client(), redis)
        return run(
            db,
            money,
            environment=settings.ENVIRONMENT,
            reference=args.reference,
            outcome=args.outcome,
            apply=args.apply,
        )
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("reference", help="transaction reference of the bank transfer")
    parser.add_argument("outcome", choices=OUTCOMES)
    parser.add_argument("--apply", action="store_true", help="settle (default is a dry run)")
    return _main(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
