"""Ops tool (STAGING ONLY): link one test user to an existing sandbox Anchor account.

Dojah's sandbox returns one fixed identity for every BVN, so a second staging user
cannot go through the real BVN flow (``bvn_in_use``). This one-off links a test
user to an Anchor customer and deposit account that already exist in the Anchor
sandbox, so staging has a second anchor-active user. Run INSIDE the staging api
container:

    docker compose exec -T api python scripts/anchor_link_staging_user.py \\
        --user-id <uuid> --customer-id <anchor customer id> \\
        --deposit-account-id <anchor deposit account id> --verify          # dry run
    ... same arguments plus --apply                                        # writes

Default is a DRY RUN: read only, prints the plan and exits 0. ``--verify`` does a
read-only GET at Anchor (never a write) and checks the deposit account belongs to
the customer. ``--apply`` REQUIRES ``--verify`` so the account number, bank and
name come from Anchor and are never typed. Output carries ids only (shortened to
the last 4 characters), never names, BVN, phone or full account numbers.

Refused unless ENVIRONMENT is staging, development or test AND the configured Anchor
base URL is the sandbox host, the user is active and not deleted, has a wallet
holding zero (or no wallet yet; --apply creates it), has no live Paystack DVA, no book transfer in flight, has no active Anchor row for a different
account, and neither Anchor id is linked to another user.

Mirror backfill (staging only). The deposit account already holds money at Anchor,
so a linked wallet at zero would read as drift. ``--apply`` therefore:

1. links the Anchor row as active while the wallet stays on paystack (the
   reconciler compares balances for anchor wallets only, so no drift row yet);
2. runs the reconciler's inbound backstop once, which books the account's old
   NIP inflows and payments through the normal credit path (and notifies);
3. books the remainder (Anchor available minus the mirror) as ONE
   ``wallet_funding`` row with ``credit_source = staging_link_backfill``, and
   switches the wallet provider to anchor.

Book transfers into the account (probe A to probe B) are never credited by the
backstop, which is why step 3 exists. If the mirror ends above Anchor the script
stops before step 3 and leaves the wallet on paystack. A rerun after a partial
apply resumes (the zero balance check is skipped for that one case). The dry run
prints an estimate of steps 2 and 3; ``--apply`` uses the real numbers.

Exit codes: 0 dry run, applied or already linked; 2 refused; 3 Anchor check failed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_ANCHOR = 3

BACKFILL_SOURCE = "staging_link_backfill"

ALLOWED_ENVIRONMENTS = {"staging", "development", "test"}


def _short(value: object) -> str:
    text = str(value) if value else ""
    return f"...{text[-4:]}" if text else "none"


def _kobo(amount: Decimal) -> int:
    return int((amount * 100).to_integral_value())


async def _backstop_estimate(db: Any, client: Any, deposit_account_id: str) -> tuple[int, int, int]:
    """What the reconciler's backstop would credit now, using its own filters.
    Returns (inbound count, payment count, kobo). An estimate: apply_payment also
    re-checks settlements, so the real pass in ``--apply`` may credit less."""
    from app.db.models.payment import Payment
    from app.services.anchor_inbound_service import _type_allowed
    from app.services.anchor_reconcile_service import BACKSTOP_MIN_AGE, _parse_created_at

    cutoff = datetime.now(UTC) - BACKSTOP_MIN_AGE

    def unapplied(ref: str, raw_created: str | None) -> bool:
        created = _parse_created_at(raw_created)
        if created is None or created > cutoff:
            return False
        return db.query(Payment.id).filter(Payment.provider_reference == ref).first() is None

    inbound = payments = kobo = 0
    for item in await client.list_inbound_transfers(deposit_account_id):
        if item.status != "COMPLETED" or not _type_allowed(item.type) or item.amount_kobo <= 0:
            continue
        if unapplied(f"anchor:{item.id}", item.created_at):
            inbound += 1
            kobo += item.amount_kobo
    for pay in await client.list_payments(deposit_account_id, size=20):
        if unapplied(f"anchor_py:{pay.id}", pay.paid_at or pay.created_at):
            payments += 1
            kobo += pay.amount_kobo - pay.fee_kobo
    return inbound, payments, kobo


async def _unbooked_count(db: Any, client: Any, deposit_account_id: str) -> int:
    """COMPLETED inflows at Anchor with no payment row yet, whatever their age.
    Any of them is already inside Anchor's available balance, so a backfill now
    would include it and the webhook or the next backstop would credit it again."""
    from app.db.models.payment import Payment
    from app.services.anchor_inbound_service import _type_allowed

    def booked(ref: str) -> bool:
        return db.query(Payment.id).filter(Payment.provider_reference == ref).first() is not None

    count = 0
    for item in await client.list_inbound_transfers(deposit_account_id):
        if item.status == "COMPLETED" and _type_allowed(item.type) and item.amount_kobo > 0:
            count += 0 if booked(f"anchor:{item.id}") else 1
    for pay in await client.list_payments(deposit_account_id, size=20):
        count += 0 if booked(f"anchor_py:{pay.id}") else 1
    return count


async def run(
    db: Any,
    client: Any,
    *,
    environment: str,
    user_id: UUID,
    customer_id: str,
    deposit_account_id: str,
    apply: bool,
    verify: bool,
    sandbox_host: bool | None = None,
    out: Callable[[str], None] = print,
) -> int:
    from app.db.models._enums import DVA_BLOCKING_STATUSES, BookStatus, WalletProvider
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.db.models.anchor_book_transfer import AnchorBookTransfer
    from app.db.models.user import User
    from app.db.models.virtual_account import VirtualAccount
    from app.db.models.wallet import Wallet

    if sandbox_host is None:
        from app.services.anchor_inbound_service import _is_sandbox_host

        sandbox_host = _is_sandbox_host()

    def refuse(reason: str) -> int:
        out(f"REFUSED: {reason}")
        return EXIT_REFUSED

    out(f"environment: {environment}")
    out(f"user: {user_id}")
    out(f"customer: {_short(customer_id)}")
    out(f"deposit_account: {_short(deposit_account_id)}")
    if environment.strip().lower() not in ALLOWED_ENVIRONMENTS:
        return refuse("this tool runs only in staging, development or test")
    if not sandbox_host:
        return refuse("the configured Anchor base URL is not the sandbox host")
    if apply and not verify:
        return refuse("--apply requires --verify so the account details come from Anchor")

    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        return refuse("user not found")
    if not user.is_active or user.deleted_at is not None:
        return refuse("user is inactive or deleted")
    wallet = db.query(Wallet).filter(Wallet.user_id == user_id).first()
    mirror = wallet.balance if wallet is not None else Decimal("0.00")
    provider = wallet.provider if wallet is not None else None
    dva = (
        db.query(VirtualAccount.id)
        .filter(VirtualAccount.user_id == user_id, VirtualAccount.status.in_(DVA_BLOCKING_STATUSES))
        .first()
    )
    if dva is not None:
        return refuse("user has a live Paystack virtual account")
    sending = (
        db.query(AnchorBookTransfer.id)
        .filter(
            AnchorBookTransfer.user_id == user_id,
            AnchorBookTransfer.status == BookStatus.sending,
        )
        .first()
    )
    if sending is not None:
        return refuse("a book transfer is in flight for this user, Anchor's balance is moving")

    row = db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).first()
    if wallet is None:
        out("wallet: none (created by --apply)")
    else:
        out(f"wallet_provider: {wallet.provider.value}")
    out(f"anchor_row: {row.status.value if row is not None else 'none'}")
    same_account = (
        row is not None
        and row.customer_id == customer_id
        and row.deposit_account_id == deposit_account_id
    )
    if row is not None and row.status == AnchorAccountStatus.active and not same_account:
        return refuse("user already has an active Anchor account for a different account")
    resuming = (
        same_account
        and row.status == AnchorAccountStatus.active
        and provider != WalletProvider.anchor
    )
    if mirror != 0 and not resuming:
        return refuse("wallet balance is not zero, the mirror would not match Anchor")
    if resuming:
        out("resuming: the Anchor row is active, the wallet is not yet on anchor")
    for column, value, label in (
        (AnchorAccount.deposit_account_id, deposit_account_id, "deposit account"),
        (AnchorAccount.customer_id, customer_id, "customer"),
    ):
        other = (
            db.query(AnchorAccount.user_id)
            .filter(column == value, AnchorAccount.user_id != user_id)
            .first()
        )
        if other is not None:
            return refuse(f"{label} is already linked to another user")

    if (
        same_account
        and row.status == AnchorAccountStatus.active
        and provider == WalletProvider.anchor
    ):
        out("already linked: nothing to do")
        return EXIT_OK

    number = None
    if verify:
        from app.integrations.anchor.errors import AnchorError

        try:
            owned = await client.list_customer_deposit_accounts(customer_id)
            numbers = await client.get_account_numbers(deposit_account_id)
        except AnchorError as exc:
            out(f"anchor check failed: status={exc.status}")
            return EXIT_ANCHOR
        if not any(a.id == deposit_account_id for a in owned):
            out("anchor check failed: deposit account does not belong to the customer")
            return EXIT_ANCHOR
        number = next((n for n in numbers if n.status.upper() == "ACTIVE"), None)
        if number is None:
            out("anchor check failed: deposit account has no active account number")
            return EXIT_ANCHOR
        out("anchor check: ok (customer owns the deposit account, active number present)")
        try:
            available = (await client.get_balance(deposit_account_id)).available_kobo
            inbound, payments, estimate = await _backstop_estimate(db, client, deposit_account_id)
        except AnchorError as exc:
            out(f"anchor check failed: status={exc.status}")
            return EXIT_ANCHOR
        out(f"anchor_available_kobo: {available}")
        out(f"mirror_kobo: {_kobo(mirror)}")
        out(f"backstop_estimate: {inbound} inbound, {estimate} kobo ({payments} payments)")
        out(f"backfill_estimate_kobo: {available - _kobo(mirror) - estimate}")

    out(
        f"plan: {'update' if row is not None else 'create'} the Anchor row as active, "
        "run the inbound backstop, backfill the rest as one wallet_funding row, "
        "set wallet provider to anchor"
    )
    if not apply:
        out("dry run: nothing written (use --verify --apply to write)")
        return EXIT_OK

    if not resuming:
        _link_row(db, row, user_id, customer_id, deposit_account_id, number)
    return await _backfill_and_switch(db, client, user_id, deposit_account_id, out)


def _link_row(
    db: Any, row: Any, user_id: UUID, customer_id: str, deposit_account_id: str, number: Any
) -> None:
    """Step 1: the Anchor row goes active and the wallet exists; the wallet
    provider is NOT touched yet."""
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
    from app.services.wallet_service import WalletService

    WalletService(db=db).ensure_wallet(user_id)
    if row is None:
        row = AnchorAccount(user_id=user_id)
        db.add(row)
    row.status = AnchorAccountStatus.active
    row.customer_id = customer_id
    row.deposit_account_id = deposit_account_id
    row.account_number = number.account_number
    row.account_name = number.account_name
    row.bank_name = number.bank_name
    row.bank_code = number.bank_code
    row.last_error = None
    row.rejection_reason = None
    row.attempts = 0
    row.next_attempt_at = None
    row.lease_until = None
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise


async def _backfill_and_switch(
    db: Any, client: Any, user_id: UUID, deposit_account_id: str, out: Callable[[str], None]
) -> int:
    """Steps 2 and 3: real backstop, then one backfill row for the remainder."""
    from app.db.models._enums import TransactionStatus, TransactionType, WalletProvider
    from app.db.models.wallet import Wallet
    from app.services.anchor_inbound_service import InboundRaceLost
    from app.services.anchor_reconcile_service import AnchorReconcileService
    from app.services.transaction_service import TransactionService
    from app.services.wallet_service import OverCapPolicy, WalletService

    reconcile = AnchorReconcileService(db, client, now=lambda: datetime.now(UTC))
    try:
        credited = await reconcile._backstop(user_id, deposit_account_id)
    except InboundRaceLost:
        db.rollback()
        out("a reconcile pass credited the same inflow at the same moment: rerun the command")
        return EXIT_ANCHOR
    out(f"backstop_credited: {'yes' if credited else 'no'}")

    db.expire_all()
    # Lock the wallet, THEN read Anchor: an inbound credit (webhook or beat
    # backstop) now waits on this row, so the mirror cannot move between the
    # reads and the commit. Holding a row lock across an await is acceptable in
    # this one-off ops process; it must not be copied into the api.
    wallet = db.query(Wallet).filter(Wallet.user_id == user_id).with_for_update().one()
    try:
        available = (await client.get_balance(deposit_account_id)).available_kobo
        unbooked = await _unbooked_count(db, client, deposit_account_id)
    except Exception:
        db.rollback()
        raise
    if unbooked:
        db.rollback()
        out(
            f"{unbooked} inflow(s) at Anchor are not yet booked: the wallet stays on "
            "paystack; rerun in 5 minutes, once the webhook or the backstop has them"
        )
        return EXIT_ANCHOR
    residual = available - _kobo(wallet.balance)
    out(f"anchor_available_kobo: {available}")
    out(f"mirror_kobo: {_kobo(wallet.balance)}")
    if residual < 0:
        db.rollback()
        out(
            "REFUSED: the mirror is above Anchor after the backstop; "
            "the wallet stays on paystack, fix by hand"
        )
        return EXIT_REFUSED

    try:
        if residual > 0:
            amount = Decimal(residual) / 100
            tx_svc = TransactionService(db=db)
            tx = tx_svc.create(
                user_id=user_id,
                type=TransactionType.wallet_funding,
                amount=amount,
                meta={
                    "credit_source": BACKFILL_SOURCE,
                    "anchor_deposit_account": _short(deposit_account_id),
                    "note": "staging only: mirror set to the Anchor balance at link time",
                },
                commit=False,
            )
            WalletService(db=db).credit(
                user_id=user_id,
                amount=amount,
                over_cap=OverCapPolicy.LOCK,
                idempotency_key=f"{BACKFILL_SOURCE}:{tx.reference}",
                commit=False,
            )
            tx_svc.transition(
                tx,
                to_status=TransactionStatus.success,
                reason=f"anchor.{BACKFILL_SOURCE}",
                context={"anchor_available_kobo": available},
                commit=False,
            )
        wallet.provider = WalletProvider.anchor
        db.commit()
    except Exception:
        db.rollback()
        raise
    out(f"backfilled_kobo: {residual}")
    out("applied: user linked, mirror matches Anchor, wallet provider is anchor")
    return EXIT_OK


async def _main(args: argparse.Namespace) -> int:
    from app.core.config import settings
    from app.db.session import SessionLocal
    from app.integrations.anchor.client import shutdown_http
    from app.integrations.anchor.factory import select_anchor_client

    db = SessionLocal()
    try:
        return await run(
            db,
            select_anchor_client() if args.verify else None,
            environment=settings.ENVIRONMENT,
            user_id=args.user_id,
            customer_id=args.customer_id,
            deposit_account_id=args.deposit_account_id,
            apply=args.apply,
            verify=args.verify,
        )
    finally:
        db.close()
        if args.verify:
            await shutdown_http()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--user-id", type=UUID, required=True)
    parser.add_argument("--customer-id", required=True)
    parser.add_argument("--deposit-account-id", required=True)
    parser.add_argument("--verify", action="store_true", help="read-only GET at Anchor")
    parser.add_argument("--apply", action="store_true", help="write (needs --verify)")
    args = parser.parse_args(argv)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
