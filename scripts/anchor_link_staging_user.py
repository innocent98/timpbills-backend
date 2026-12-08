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
base URL is the sandbox host, the user is active and
not deleted, has a wallet holding zero (so the mirror matches Anchor), has no live
Paystack DVA, has no active Anchor row for a different account, and neither
Anchor id is linked to another user.

Exit codes: 0 dry run, applied or already linked; 2 refused; 3 Anchor check failed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable
from typing import Any
from uuid import UUID

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_ANCHOR = 3

ALLOWED_ENVIRONMENTS = {"staging", "development", "test"}


def _short(value: object) -> str:
    text = str(value) if value else ""
    return f"...{text[-4:]}" if text else "none"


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
    from app.db.models._enums import DVA_BLOCKING_STATUSES, WalletProvider
    from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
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
    if wallet is None:
        return refuse("user has no wallet")
    if wallet.balance != 0:
        return refuse("wallet balance is not zero, the mirror would not match Anchor")
    dva = (
        db.query(VirtualAccount.id)
        .filter(VirtualAccount.user_id == user_id, VirtualAccount.status.in_(DVA_BLOCKING_STATUSES))
        .first()
    )
    if dva is not None:
        return refuse("user has a live Paystack virtual account")

    row = db.query(AnchorAccount).filter(AnchorAccount.user_id == user_id).first()
    out(f"wallet_provider: {wallet.provider.value}")
    out(f"anchor_row: {row.status.value if row is not None else 'none'}")
    same_account = (
        row is not None
        and row.customer_id == customer_id
        and row.deposit_account_id == deposit_account_id
    )
    if row is not None and row.status == AnchorAccountStatus.active and not same_account:
        return refuse("user already has an active Anchor account for a different account")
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
        and wallet.provider == WalletProvider.anchor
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

    out(
        "plan: set wallet provider to anchor, "
        f"{'update' if row is not None else 'create'} the Anchor row as active"
    )
    if not apply:
        out("dry run: nothing written (use --verify --apply to write)")
        return EXIT_OK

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
    wallet.provider = WalletProvider.anchor
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    out("applied: user linked, wallet provider is anchor")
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
