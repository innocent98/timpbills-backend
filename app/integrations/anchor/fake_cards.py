"""In-memory fake of Anchor's card product, mixed into ``FakeAnchorClient``.

It shares the fake's deposit account balances, so funding a card takes money
from the fake deposit account and unfunding puts it back, as a prepaid card
would. Outcomes are scripted by test hooks (``card_*`` methods); every async
method mirrors ``AnchorCardClient`` including the "lookup 404 means None"
mapping. Holds no card numbers: a reveal token is a random opaque string.

State lives in a ``CardState`` (``fake_cards_state.py``): plain dicts by
default (dev, tests), or Redis on staging so every process shares the same
fake cards. The fake card details (``fake_card_details``) are made up from the
card id and served by ``GET /api/v1/cards/fake-details``, which exists only
outside production with ``ANCHOR_CARDS_FAKE`` on.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import SecretStr

from app.core.config import settings
from app.integrations.anchor.errors import AnchorError
from app.integrations.anchor.fake_cards_state import CardState, MemoryCardState
from app.integrations.anchor.schemas import (
    AnchorCard,
    CardPayment,
    CardTransferDirection,
    CardTransferResult,
    RevealToken,
)

CardCreateOutcome = Literal["ACTIVE", "PENDING"]
CardTransferOutcome = Literal["COMPLETED", "PENDING", "FAILED"]
_REVEAL_TTL_SECONDS = 300
# Payment statuses that hold money on the card, and those that give it back.
_SPENDS = {"AUTHORIZED", "SETTLED", "REFUND_REQUESTED"}
FAKE_DETAILS_PATH = "/api/v1/cards/fake-details"
log = logging.getLogger(__name__)


class FakeCardsMixin:
    """State lives on the instance; ``_balances``, ``frozen`` and
    ``_raise_for`` come from ``FakeAnchorClient``."""

    _balances: dict[str, int]
    frozen: dict[str, str]

    def _init_cards(self, state: CardState | None = None) -> None:
        """Called once from ``FakeAnchorClient.__init__``. ``state`` defaults
        to memory; the test hooks below stay per process in either mode."""
        self._card_state: CardState = state if state is not None else MemoryCardState()
        self._card_shared = not isinstance(self._card_state, MemoryCardState)
        self._cards = self._card_state.cards
        self._card_balances = self._card_state.balances
        self._card_transfers = self._card_state.transfers  # by reference
        self._card_transfers_by_id = self._card_state.transfers_by_id
        self._card_transfer_account = self._card_state.transfer_account
        self._card_payments = self._card_state.payments
        self._card_create_outcome: CardCreateOutcome = "ACTIVE"
        self._card_transfer_outcome: CardTransferOutcome = "COMPLETED"
        self._card_transfer_failure: str | None = "SYSTEM_ERROR"
        self._card_fail_next: tuple[int, bool] | None = None
        self._card_transfer_fail_next: tuple[int, bool] | None = None
        self._card_unfreeze_refused: set[str] = set()
        self._card_seq = 0
        self.card_calls: list[tuple[str, str]] = []  # (method, card id or reference)
        self.reveal_tokens_issued = 0

    # ── test hooks ───────────────────────────────────────────────────────
    def card_create_outcome(self, outcome: CardCreateOutcome) -> None:
        """New cards start ACTIVE (default) or PENDING (activate later)."""
        self._card_create_outcome = outcome

    def card_fail_next(self, status: int, after_record: bool = False) -> None:
        """Fail the next card call (not transfers). With ``after_record`` a
        create makes the card first, then raises: Anchor made it but we saw a
        timeout."""
        self._card_fail_next = (status, after_record)

    def card_transfer_outcome(
        self, outcome: CardTransferOutcome, failure_reason: str | None = "SYSTEM_ERROR"
    ) -> None:
        """Outcome of card transfers from now on (default COMPLETED)."""
        self._card_transfer_outcome = outcome
        self._card_transfer_failure = failure_reason

    def card_transfer_fail_next(self, status: int, after_record: bool = False) -> None:
        """Fail the next ``create_card_transfer``; ``after_record`` moves the
        money first (the request reached Anchor, we saw a timeout)."""
        self._card_transfer_fail_next = (status, after_record)

    def card_refuse_unfreeze(self, card_id: str) -> None:
        """ "Not every frozen card is eligible": unfreeze answers INACTIVE."""
        self._card_unfreeze_refused.add(card_id)

    def activate_card(self, card_id: str) -> AnchorCard:
        """A PENDING card becomes ACTIVE, as after ``card.created``."""
        card = self._cards[card_id].model_copy(update={"status": "ACTIVE"})
        self._cards[card_id] = card
        return self._with_balance(card)

    def set_card_balance(self, card_id: str, kobo: int) -> None:
        self._card_balances[card_id] = kobo

    def card_balance(self, card_id: str) -> int:
        return self._card_balances.get(card_id, 0)

    def settle_card_transfer(
        self,
        reference_or_id: str,
        status: CardTransferOutcome,
        failure_reason: str | None = None,
    ) -> CardTransferResult:
        """Move a PENDING card transfer on, as Anchor would later. COMPLETED
        moves the money; FAILED moves nothing."""
        current = (
            self._card_transfers.get(reference_or_id) or self._card_transfers_by_id[reference_or_id]
        )
        if current.status == "PENDING" and status == "COMPLETED":
            self._move(current)
        done = current.model_copy(
            update={
                "status": status,
                "failure_reason": failure_reason if status == "FAILED" else None,
            }
        )
        self._store_transfer(done)
        return done

    def add_card_payment(
        self,
        card_id: str,
        amount_kobo: int,
        *,
        status: str = "AUTHORIZED",
        merchant_name: str = "NETFLIX.COM",
        category_code: str = "4899",
        country: str = "NG",
        decline_reason: str | None = None,
        payment_id: str | None = None,
    ) -> CardPayment:
        """Record a card payment and move the card balance as Anchor would."""
        pid = payment_id or self._card_new_id("fake-cpay")
        payment = CardPayment(
            id=pid,
            card_id=card_id,
            status=status,
            currency="NGN",
            amount_kobo=amount_kobo,
            settled_kobo=amount_kobo if status == "SETTLED" else None,
            merchant_name=merchant_name,
            merchant_category_code=category_code,
            merchant_country=country,
            decline_reason=decline_reason,
            transaction_date=datetime.now(UTC).isoformat(),
        )
        if status in _SPENDS:
            self._card_state.add_balance(card_id, -amount_kobo)
        self._card_payments[pid] = payment
        return payment

    def update_card_payment(self, payment_id: str, status: str, **amounts: int) -> CardPayment:
        """Move a payment to ``status`` (``settled_kobo``, ``refunded_kobo``,
        ``reversed_kobo`` may be given) and give back what it releases."""
        current = self._card_payments[payment_id]
        card = current.card_id or ""
        if current.status in _SPENDS and status in ("VOIDED", "REVERSED"):
            self._card_state.add_balance(card, current.amount_kobo)
        refunded = amounts.get("refunded_kobo")
        if status == "REFUNDED" and refunded:
            self._card_state.add_balance(card, refunded)
        updated = current.model_copy(update={"status": status, **amounts})
        self._card_payments[payment_id] = updated
        return updated

    # ── internals ────────────────────────────────────────────────────────
    def _card_new_id(self, prefix: str) -> str:
        """Sequential in memory (readable test ids); random when shared, as
        several processes and restarts would reuse a per process counter."""
        self._card_seq += 1
        if self._card_shared:
            return f"{prefix}-{secrets.token_hex(6)}"
        return f"{prefix}-{self._card_seq}"

    def _card_maybe_fail(self, *, recorded: bool = False) -> None:
        if self._card_fail_next is None:
            return
        status, after_record = self._card_fail_next
        if after_record and not recorded:
            return
        self._card_fail_next = None
        self._raise_for(status)  # type: ignore[attr-defined]

    def _with_balance(self, card: AnchorCard) -> AnchorCard:
        bal = self._card_balances.get(card.id, 0)
        return card.model_copy(update={"available_kobo": bal, "ledger_kobo": bal})

    def _store_transfer(self, t: CardTransferResult) -> None:
        self._card_transfers[t.reference] = t
        self._card_transfers_by_id[t.id] = t

    def _move(self, t: CardTransferResult) -> None:
        account = self._card_transfer_account[t.id]
        card = t.card_id or ""
        if t.direction == "fund":
            if account in self._balances:
                self._balances[account] -= t.amount_kobo
            self._card_state.add_balance(card, t.amount_kobo)
        else:
            self._card_state.add_balance(card, -t.amount_kobo)
            if account in self._balances:
                self._balances[account] += t.amount_kobo

    def _transfer_refusal(
        self, direction: CardTransferDirection, card_id: str, account: str, amount: int
    ) -> str | None:
        card = self._cards.get(card_id)
        if card is None or card.status not in ("ACTIVE", "INACTIVE"):
            return "CARD_NOT_ACTIVE"
        if direction == "fund":
            if card.status != "ACTIVE":
                return "CARD_NOT_ACTIVE"
            if account in self.frozen:
                return "ACCOUNT_FROZEN"
            if account in self._balances and self._balances[account] < amount:
                return "INSUFFICIENT_BALANCE"
        elif self._card_balances.get(card_id, 0) < amount:
            return "INSUFFICIENT_BALANCE"
        return None

    # ── AnchorCardApi ────────────────────────────────────────────────────
    def card_details_url(self) -> str:
        """Our own fake details route, on the API's public base URL (the app
        only calls an https URL, so staging needs ``API_PUBLIC_BASE_URL``)."""
        base = (settings.API_PUBLIC_BASE_URL or settings.SERVER_HOST).rstrip("/")
        if self._card_shared and not base.startswith("https://"):
            log.warning("fake_card_details_url_not_https: set API_PUBLIC_BASE_URL")
        return f"{base}{FAKE_DETAILS_PATH}"

    def fake_card_details(self, token: str) -> dict[str, Any] | None:
        """Made up details for the card a live reveal token was issued for, in
        the shape the app reads from Anchor (JSON:API ``CardDetails``). The
        same card always gets the same details. None when the token is
        unknown or expired, or the card is gone."""
        card_id = self._card_state.get_reveal(token)
        card = self._cards.get(card_id) if card_id else None
        if card is None:
            return None
        digest = hashlib.sha256(f"fake-card-details:{card.id}".encode()).hexdigest()
        digits = "".join(str(int(ch, 16) % 10) for ch in digest)
        bin6 = (card.masked_pan or "")[:6]
        bin6 = bin6 if len(bin6) == 6 and bin6.isdigit() else "506099"
        last4 = card.last4 if card.last4 and card.last4.isdigit() else digits[6:10]
        return {
            "type": "CardDetails",
            "id": card.id,
            "attributes": {
                "pan": f"{bin6}{digits[:6]}{last4}",
                "cvv": digits[10:13],
                "expiryMonth": f"{int(digits[13:15]) % 12 + 1:02d}",
                "expiryYear": str(datetime.now(UTC).year + 3),
            },
        }

    async def create_card(
        self, customer_id: str, deposit_account_id: str, product_name: str, description: str
    ) -> AnchorCard:
        self._card_maybe_fail()
        card_id = self._card_new_id("fake-card")
        last4 = (
            f"{secrets.randbelow(10_000):04d}"
            if self._card_shared
            else f"{4000 + self._card_seq:04d}"[-4:]
        )
        card = AnchorCard(
            id=card_id,
            status=self._card_create_outcome,
            description=description,
            currency="NGN",
            product_name=product_name,
            last4=last4,
            masked_pan=f"506099******{last4}",
            customer_id=customer_id,
            account_id=deposit_account_id,
        )
        self._cards[card_id] = card
        self._card_balances.setdefault(card_id, 0)
        self.card_calls.append(("create_card", card_id))
        self._card_maybe_fail(recorded=True)
        return self._with_balance(card)

    async def get_card(self, card_id: str) -> AnchorCard | None:
        self._card_maybe_fail()
        card = self._cards.get(card_id)
        return self._with_balance(card) if card else None

    async def find_card_by_description(
        self, customer_id: str, description: str
    ) -> AnchorCard | None:
        self._card_maybe_fail()
        for card in self._cards.values():
            if card.customer_id == customer_id and card.description == description:
                return self._with_balance(card)
        return None

    async def freeze_card(self, card_id: str) -> AnchorCard:
        self._card_maybe_fail()
        card = self._cards.get(card_id)
        if card is None:
            raise AnchorError(404, "Card not found")
        card = card.model_copy(update={"status": "INACTIVE"})
        self._cards[card_id] = card
        self.card_calls.append(("freeze_card", card_id))
        return self._with_balance(card)

    async def unfreeze_card(self, card_id: str) -> AnchorCard:
        self._card_maybe_fail()
        card = self._cards.get(card_id)
        if card is None:
            raise AnchorError(404, "Card not found")
        if card_id not in self._card_unfreeze_refused:
            card = card.model_copy(update={"status": "ACTIVE"})
            self._cards[card_id] = card
        self.card_calls.append(("unfreeze_card", card_id))
        return self._with_balance(card)

    async def cancel_card(self, card_id: str) -> None:
        self._card_maybe_fail()
        card = self._cards.get(card_id)
        if card is not None:
            self._cards[card_id] = card.model_copy(update={"status": "CANCELLED"})
        self.card_calls.append(("cancel_card", card_id))

    async def create_reveal_token(self, card_id: str) -> RevealToken:
        self._card_maybe_fail()
        if card_id not in self._cards:
            raise AnchorError(404, "Card not found")
        self.reveal_tokens_issued += 1
        expires = datetime.now(UTC) + timedelta(seconds=_REVEAL_TTL_SECONDS)
        token = secrets.token_urlsafe(24)
        self._card_state.put_reveal(token, card_id, _REVEAL_TTL_SECONDS)
        return RevealToken(
            token=SecretStr(token),
            expires_at=expires.isoformat(),
            expires_in_seconds=_REVEAL_TTL_SECONDS,
        )

    async def create_card_transfer(
        self,
        direction: CardTransferDirection,
        card_id: str,
        deposit_account_id: str,
        amount_kobo: int,
        reference: str,
    ) -> CardTransferResult:
        if direction not in ("fund", "unfund"):
            raise ValueError("direction must be fund or unfund")
        if amount_kobo <= 0:
            raise ValueError("amount_kobo must be a positive int")
        fail = self._card_transfer_fail_next
        if fail is not None and not fail[1]:
            self._card_transfer_fail_next = None
            self._raise_for(fail[0])  # type: ignore[attr-defined]
        existing = self._card_transfers.get(reference)
        if existing is not None:
            raise AnchorError(400, "Reference already exists")
        transfer_id = self._card_new_id("fake-ctrf")
        refusal = self._transfer_refusal(direction, card_id, deposit_account_id, amount_kobo)
        status: CardTransferOutcome = "FAILED" if refusal else self._card_transfer_outcome
        t = CardTransferResult(
            id=transfer_id,
            reference=reference,
            status=status,
            direction=direction,
            amount_kobo=amount_kobo,
            failure_reason=refusal or (self._card_transfer_failure if status == "FAILED" else None),
            card_id=card_id,
        )
        self._card_transfer_account[t.id] = deposit_account_id
        if status == "COMPLETED":
            self._move(t)
        self._store_transfer(t)
        self.card_calls.append(("create_card_transfer", reference))
        if fail is not None:
            self._card_transfer_fail_next = None
            self._raise_for(fail[0])  # type: ignore[attr-defined]
        return t

    async def get_card_transfer(self, transfer_id: str) -> CardTransferResult | None:
        self._card_maybe_fail()
        return self._card_transfers_by_id.get(transfer_id)

    async def get_card_transfer_by_reference(self, reference: str) -> CardTransferResult | None:
        self._card_maybe_fail()
        return self._card_transfers.get(reference)

    async def get_card_payment(self, payment_id: str) -> CardPayment | None:
        self._card_maybe_fail()
        return self._card_payments.get(payment_id)

    async def list_card_payments(self, card_id: str, *, size: int = 20) -> list[CardPayment]:
        self._card_maybe_fail()
        rows = [p for p in self._card_payments.values() if p.card_id == card_id]
        if self._card_shared:  # a Redis hash keeps no insertion order
            rows.sort(key=lambda p: p.transaction_date or "")
        return rows[-size:][::-1]
