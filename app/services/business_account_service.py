"""A verified business's own account and ledger (business plan 4.2, Task B7).

Decision B8: a business's money lives in its own Anchor ``CURRENT`` account,
mirrored in ``business_accounts``, never in the owner's personal wallet.
Decision B9: this framework only RECEIVES. There is no debit, payout or
transfer out function here, and a test pins that.

Opening (``open_account``)
  Only for a ``verified`` business. The open is claimed first
  (``businesses.account_open_started_at``, committed), so no row lock is held
  across Anchor calls and two workers never open two accounts. Anchor's list
  of the customer's accounts is read before creating one: a create that timed
  out but landed is adopted, not repeated. Once recorded, the business moves
  ``verified -> active``. Any Anchor failure leaves it ``verified``; the
  15 minute business sweep tries again.

Ledger (``credit``)
  One append only ``in`` entry per paying transaction (unique
  ``payer_transaction_id``) and the mirror balance raised by the same amount,
  in the caller's transaction, under the account row lock. A replay returns
  the first entry and credits nothing. Money that already arrived at Anchor
  is always recorded, even if the account was frozen meanwhile.

Reconcile (``reconcile``, nightly)
  The mirror balance must equal the sum of the ledger, and Anchor's balance
  must equal the mirror. A mismatch is an ops alert for a human; this module
  never repairs a balance by itself.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models._enums import BusinessAccountStatus, BusinessActorType
from app.db.models._enums import BusinessStatus as S
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.integrations.anchor.business import AnchorBusinessApi, mask_account_number
from app.integrations.anchor.errors import AnchorError, AnchorKycRequired
from app.services import business_freeze_service
from app.services.business_state import transition

OPEN_CLAIM_TTL = timedelta(minutes=10)
OPEN_BATCH = 50
# A credit this recent may not have reached Anchor's balance read yet.
RECONCILE_QUIET = timedelta(minutes=10)
UNKNOWN_MASK = "******"
LEDGER_SOURCES = frozenset({"merchant_qr"})


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _kobo(amount: Decimal) -> int:
    return int((Decimal(amount) * 100).to_integral_value())


def account_for(db: Session, business_id: uuid.UUID) -> BusinessAccount | None:
    return db.execute(
        select(BusinessAccount).where(BusinessAccount.business_id == business_id)
    ).scalar_one_or_none()


def ledger_total(db: Session, account_id: uuid.UUID) -> Decimal:
    total = db.execute(
        select(func.coalesce(func.sum(BusinessLedgerEntry.amount), 0)).where(
            BusinessLedgerEntry.business_account_id == account_id
        )
    ).scalar_one()
    return Decimal(total).quantize(Decimal("0.01"))


def due_for_account_open(db: Session, *, now: datetime | None = None) -> list[uuid.UUID]:
    """Verified businesses with no account and no live open claim."""
    stale = (now or datetime.now(UTC)) - OPEN_CLAIM_TTL
    return list(
        db.execute(
            select(Business.id)
            .outerjoin(BusinessAccount, BusinessAccount.business_id == Business.id)
            .where(Business.status == S.verified.value)
            .where(Business.anchor_customer_id.is_not(None))
            .where(BusinessAccount.id.is_(None))
            .where(
                or_(
                    Business.account_open_started_at.is_(None),
                    Business.account_open_started_at < stale,
                )
            )
            .order_by(Business.verified_at.asc())
            .limit(OPEN_BATCH)
        ).scalars()
    )


class BusinessAccountService:
    def __init__(self, db: Session, client: AnchorBusinessApi) -> None:
        self._db = db
        self._client = client

    # ── opening ───────────────────────────────────────────────────────────

    def _claim(self, business_id: uuid.UUID) -> tuple[str, datetime] | None:
        """Take the open in one short committed step. Returns the Anchor
        customer id and the claim token (the time written), or None when the
        business is not ready or another open is running."""
        now = datetime.now(UTC)
        taken = self._db.execute(
            update(Business)
            .where(Business.id == business_id)
            .where(Business.status == S.verified.value)
            .where(Business.anchor_customer_id.is_not(None))
            .where(
                or_(
                    Business.account_open_started_at.is_(None),
                    Business.account_open_started_at < now - OPEN_CLAIM_TTL,
                )
            )
            .values(account_open_started_at=now)
            .returning(Business.anchor_customer_id)
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()
        self._db.commit()
        return (taken, now) if taken is not None else None

    def _release(self, business_id: uuid.UUID, token: datetime) -> None:
        """Clear the claim only if it is still ours: a worker that outlived
        the TTL must not free a claim another worker took over."""
        self._db.rollback()
        self._db.execute(
            update(Business)
            .where(Business.id == business_id)
            .where(Business.account_open_started_at == token)
            .values(account_open_started_at=None)
            .execution_options(synchronize_session=False)
        )
        self._db.commit()

    async def _masked_number(self, deposit_id: str) -> str:
        try:
            numbers = await self._client.get_account_numbers(deposit_id)
        except AnchorError as exc:
            log.warning("business account: number read failed status=%s", exc.status)
            return UNKNOWN_MASK
        masked = mask_account_number(numbers[0].account_number) if numbers else None
        return masked or UNKNOWN_MASK

    async def _find_or_create(self, customer_id: str) -> tuple[str, str]:
        """(deposit account id, masked number). Reuses an account Anchor
        already holds for this customer (a create that timed out may have
        landed) before creating one."""
        existing = await self._client.list_customer_deposit_accounts(customer_id)
        if existing:
            # Prefer an account that can receive; any is better than a second one.
            live = [a for a in existing if a.status.upper() == "ACTIVE"]
            deposit_id = (live or existing)[0].id
            if len(existing) > 1:
                from app.services.anchor_freeze_service import ops_alert  # noqa: PLC0415

                ops_alert(
                    "business_account_duplicate_at_anchor",
                    None,
                    f"anchor_customer_id={customer_id} count={len(existing)}",
                )
            return deposit_id, await self._masked_number(deposit_id)
        created = await self._client.create_current_account(customer_id)
        masked = created.account_number_masked or await self._masked_number(created.id)
        return created.id, masked

    async def open_account(self, business_id: uuid.UUID) -> BusinessAccount | None:
        """Open (or adopt) the business account and move ``verified -> active``.

        Returns the account, or None when nothing was opened this time (not
        verified yet, another open running, or Anchor failed: the sweep
        retries). Safe to call any number of times."""
        existing = account_for(self._db, business_id)
        if existing is not None:
            return existing
        claim = self._claim(business_id)
        if claim is None:
            return None
        customer_id, token = claim
        try:
            deposit_id, masked = await self._find_or_create(customer_id)
        except AnchorKycRequired:
            # Anchor does not see the KYB as complete yet; try again later.
            log.warning("business account: anchor kyc not complete id=%s", business_id)
            self._release(business_id, token)
            return None
        except AnchorError as exc:
            log.warning("business account: open failed id=%s status=%s", business_id, exc.status)
            self._release(business_id, token)
            return None

        b = self._db.execute(
            select(Business)
            .where(Business.id == business_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()
        from app.services.anchor_freeze_service import ops_alert  # noqa: PLC0415

        account = account_for(self._db, business_id)
        if account is not None:
            # Another worker (after a claim takeover) recorded first.
            if account.anchor_deposit_account_id != deposit_id:
                ops_alert(
                    "business_account_duplicate_at_anchor",
                    b.owner_user_id,
                    f"business_id={b.id} recorded={account.anchor_deposit_account_id} "
                    f"unrecorded={deposit_id}",
                )
            self._db.commit()
            return account
        account = BusinessAccount(
            business_id=business_id,
            anchor_deposit_account_id=deposit_id,
            account_number_masked=masked,
            balance=Decimal("0.00"),
            status=BusinessAccountStatus.active.value,
        )
        self._db.add(account)
        if _aware(b.account_open_started_at) == token:
            b.account_open_started_at = None
        suspended = b.status == S.suspended.value
        if b.status == S.verified.value:
            transition(
                self._db,
                b,
                S.active,
                actor_type=BusinessActorType.system,
                reason_code="account_opened",
            )
        elif suspended:
            # Suspended while Anchor opened it: it starts frozen, and the
            # freeze at Anchor is queued below.
            account.status = BusinessAccountStatus.frozen.value
        else:
            # Closed (or otherwise moved on) while Anchor opened the account:
            # the account is recorded so it is never lost, and ops decides.
            ops_alert(
                "business_account_opened_after_move",
                b.owner_user_id,
                f"business_id={b.id} status={b.status}",
            )
        self._db.commit()
        if suspended:
            business_freeze_service.enqueue_business(business_id)
        log.info("business account: opened business_id=%s", business_id)
        return account

    async def open_due(self) -> int:
        """Sweep step: open every verified business still without an account."""
        opened = 0
        for business_id in due_for_account_open(self._db):
            try:
                if await self.open_account(business_id) is not None:
                    opened += 1
            except Exception as exc:  # noqa: BLE001 (isolate one business)
                self._db.rollback()
                log.warning(
                    "business account: open crashed id=%s err=%s", business_id, type(exc).__name__
                )
        return opened

    # ── reconcile ─────────────────────────────────────────────────────────

    async def reconcile(self, *, now: datetime | None = None) -> ReconcileResult:
        """Nightly: mirror vs ledger sum, then Anchor vs mirror. Alerts only."""
        from app.services.anchor_freeze_service import ops_alert  # noqa: PLC0415

        now = now or datetime.now(UTC)
        result = ReconcileResult()
        ids = list(
            self._db.execute(
                select(BusinessAccount.id).where(
                    BusinessAccount.status != BusinessAccountStatus.closed.value
                )
            ).scalars()
        )
        self._db.rollback()  # no transaction stays open across Anchor calls
        for account_id in ids:
            result.checked += 1
            # Mirror and ledger in ONE statement: a credit committed between
            # two reads would otherwise look like drift.
            row = self._db.execute(
                select(
                    BusinessAccount,
                    select(func.coalesce(func.sum(BusinessLedgerEntry.amount), 0))
                    .where(BusinessLedgerEntry.business_account_id == BusinessAccount.id)
                    .scalar_subquery(),
                    select(func.max(BusinessLedgerEntry.created_at))
                    .where(BusinessLedgerEntry.business_account_id == BusinessAccount.id)
                    .scalar_subquery(),
                )
                .where(BusinessAccount.id == account_id)
                .execution_options(populate_existing=True)
            ).one()
            account, total, last = row[0], Decimal(row[1]).quantize(Decimal("0.01")), row[2]
            mirror = Decimal(account.balance).quantize(Decimal("0.01"))
            business_id, deposit_id = account.business_id, account.anchor_deposit_account_id
            self._db.rollback()
            if mirror != total:
                result.ledger_drift += 1
                ops_alert(
                    "business_ledger_drift",
                    None,
                    f"business_id={business_id} mirror_kobo={_kobo(mirror)} "
                    f"ledger_kobo={_kobo(total)}",
                )
                continue
            last = _aware(last)
            if last is not None and now - last < RECONCILE_QUIET:
                result.skipped += 1
                continue
            try:
                balance = await self._client.get_balance(deposit_id)
            except AnchorError as exc:
                result.skipped += 1
                log.warning("business reconcile: balance read failed status=%s", exc.status)
                continue
            if balance.ledger_kobo != _kobo(mirror):
                result.anchor_drift += 1
                ops_alert(
                    "business_anchor_drift",
                    None,
                    f"business_id={business_id} anchor_kobo={balance.ledger_kobo} "
                    f"mirror_kobo={_kobo(mirror)}",
                )
            await self._fill_unknown_mask(account_id, deposit_id)
        return result

    async def _fill_unknown_mask(self, account_id: uuid.UUID, deposit_id: str) -> None:
        account = self._db.get(BusinessAccount, account_id)
        unknown = account is not None and account.account_number_masked == UNKNOWN_MASK
        self._db.rollback()
        if not unknown:
            return
        masked = await self._masked_number(deposit_id)
        if masked != UNKNOWN_MASK:
            self._db.execute(
                update(BusinessAccount)
                .where(BusinessAccount.id == account_id)
                .values(account_number_masked=masked)
                .execution_options(synchronize_session=False)
            )
            self._db.commit()


@dataclass
class ReconcileResult:
    checked: int = 0
    ledger_drift: int = 0
    anchor_drift: int = 0
    skipped: int = 0


# ── ledger ────────────────────────────────────────────────────────────────


def credit(
    db: Session,
    *,
    account_id: uuid.UUID,
    amount: Decimal,
    source: str,
    payer_user_id: uuid.UUID | None,
    payer_transaction_id: uuid.UUID,
    anchor_transfer_id: str | None = None,
) -> BusinessLedgerEntry:
    """Record money that ARRIVED in the business account. Caller commits.

    Idempotent per paying transaction: a replay returns the first entry and
    leaves the balance alone."""
    amount = Decimal(amount).quantize(Decimal("0.01"))
    if amount <= 0:
        raise ValueError("a business ledger credit must be positive")
    if source not in LEDGER_SOURCES:
        raise ValueError(f"unknown business ledger source {source!r}")
    account = db.execute(
        select(BusinessAccount)
        .where(BusinessAccount.id == account_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    earlier = db.execute(
        select(BusinessLedgerEntry).where(
            BusinessLedgerEntry.payer_transaction_id == payer_transaction_id
        )
    ).scalar_one_or_none()
    if earlier is not None:
        if (
            earlier.business_account_id != account_id
            or Decimal(earlier.amount) != amount
            or earlier.source != source
            or (
                anchor_transfer_id is not None
                and earlier.anchor_transfer_id is not None
                and earlier.anchor_transfer_id != anchor_transfer_id
            )
        ):
            raise ValueError("payer transaction already credited with different details")
        return earlier
    entry = BusinessLedgerEntry(
        business_account_id=account.id,
        direction="in",
        amount=amount,
        source=source,
        payer_user_id=payer_user_id,
        payer_transaction_id=payer_transaction_id,
        anchor_transfer_id=anchor_transfer_id,
    )
    db.add(entry)
    account.balance = Decimal(account.balance) + amount
    db.flush()
    return entry
