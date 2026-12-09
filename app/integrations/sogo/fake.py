"""Deterministic in-memory Sogo client for dev and tests."""

import secrets
import string
from decimal import Decimal

from app.integrations.sogo.errors import (
    SogoNotFound,
    SogoPermanentError,
    SogoTemporaryError,
)
from app.integrations.sogo.schemas import (
    SogoBetAccount,
    SogoCountry,
    SogoProduct,
    SogoQuote,
    SogoTransaction,
)

_RATES = {"USD": Decimal("1634"), "GBP": Decimal("2050")}

_COUNTRIES = [
    SogoCountry(code="US", name="United States"),
    SogoCountry(code="GB", name="United Kingdom"),
]

_PRODUCTS = [
    SogoProduct(
        id=18270,
        name="Amazon US Gift Card",
        brand="Amazon",
        country_code="US",
        currency="USD",
        denomination_type="fixed",
        fixed_amounts=[Decimal(x) for x in (10, 25, 50, 100)],
        redeem_instructions="Redeem at amazon.com/redeem",
    ),
    SogoProduct(
        id=18271,
        name="Steam US Gift Card",
        brand="Steam",
        country_code="US",
        currency="USD",
        denomination_type="range",
        min_amount=Decimal("5"),
        max_amount=Decimal("500"),
    ),
    SogoProduct(
        id=18272,
        name="Amazon UK Gift Card",
        brand="Amazon",
        country_code="GB",
        currency="GBP",
        denomination_type="fixed",
        fixed_amounts=[Decimal(x) for x in (10, 25, 50)],
    ),
]


def bet_outcome_for(account_id: str) -> str:
    """Sogo's sandbox rule for bills: the last four digits of ``account_id``
    pick the outcome (0000 refunded, 9999 stuck, anything else completed)."""
    tail = account_id[-4:]
    if tail == "0000":
        return "refunded"
    if tail == "9999":
        return "stuck"
    return "completed"


def _new_bill_reference() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "BILL" + "".join(secrets.choice(alphabet) for _ in range(10))


def _new_reference() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "SBXGC" + "".join(secrets.choice(alphabet) for _ in range(8))


class FakeSogoClient:
    def __init__(self) -> None:
        self.buy_calls: list[dict] = []
        self._transactions: dict[str, SogoTransaction] = {}
        self._fail: dict[str, str] = {}
        self._timeout: set[str] = set()
        self.bet_fund_calls: list[dict] = []
        self.bet_verify_calls: list[dict] = []
        self.bet_fund_raises: Exception | None = None

    # ── test hooks ───────────────────────────────────────────────────────
    def will_fail_buy(self, key: str, code: str) -> None:
        self._fail[key] = code

    def will_timeout_buy(self, key: str) -> None:
        self._timeout.add(key)

    def set_transaction(self, key_or_ref: str, tx: SogoTransaction) -> None:
        self._transactions[key_or_ref] = tx

    # ── client surface ───────────────────────────────────────────────────
    async def list_countries(self) -> list[SogoCountry]:
        return list(_COUNTRIES)

    async def list_products(
        self, *, country_code: str | None = None, search: str | None = None
    ) -> list[SogoProduct]:
        out = list(_PRODUCTS)
        if country_code:
            out = [p for p in out if p.country_code == country_code.upper()]
        if search:
            q = search.lower()
            out = [p for p in out if q in p.name.lower() or q in p.brand.lower()]
        return out

    async def calculate(self, *, product_id: int, amount: Decimal, quantity: int) -> SogoQuote:
        product = next((p for p in _PRODUCTS if p.id == product_id), None)
        if product is None:
            raise SogoNotFound("product_not_found")
        return SogoQuote(
            product_id=product_id,
            amount=amount,
            quantity=quantity,
            unit_price_ngn=amount * _RATES[product.currency],
        )

    async def buy(
        self,
        *,
        product_id: int,
        amount: Decimal,
        quantity: int,
        expected_amount_ngn: Decimal,
        idempotency_key: str,
    ) -> SogoTransaction:
        self.buy_calls.append(
            {
                "product_id": product_id,
                "amount": amount,
                "quantity": quantity,
                "expected_amount_ngn": expected_amount_ngn,
                "idempotency_key": idempotency_key,
            }
        )
        if idempotency_key in self._timeout:
            raise SogoTemporaryError(None, 0)
        if idempotency_key in self._fail:
            raise SogoPermanentError(self._fail[idempotency_key], 422)
        existing = self._transactions.get(idempotency_key)
        if existing is not None:
            return existing
        tx = SogoTransaction(
            reference=_new_reference(),
            idempotency_key=idempotency_key,
            status="processing",
            amount_ngn=expected_amount_ngn,
        )
        self._transactions[idempotency_key] = tx
        self._transactions[tx.reference] = tx
        return tx

    async def get_transaction(self, reference_or_key: str) -> SogoTransaction:
        tx = self._transactions.get(reference_or_key)
        if tx is None:
            raise SogoNotFound("not_found")
        return tx

    # ── bills (betting) ──────────────────────────────────────────────────
    async def bet_verify_account(self, *, provider: str, account_id: str) -> SogoBetAccount:
        self.bet_verify_calls.append({"provider": provider, "account_id": account_id})
        if account_id.endswith("0000"):
            # Sogo's sandbox answers 422 {message, errors} for this id.
            raise SogoPermanentError(None, 422)
        return SogoBetAccount(
            name="Sandbox Account",
            username=f"user{account_id[-4:]}",
            account_identifier=account_id,
            provider=provider,
            provider_label=provider.title(),
            min_payable_amount=Decimal("100"),
        )

    async def bet_fund(
        self, *, provider: str, account_id: str, amount: Decimal, idempotency_key: str
    ) -> SogoTransaction:
        self.bet_fund_calls.append(
            {
                "provider": provider,
                "account_id": account_id,
                "amount": amount,
                "idempotency_key": idempotency_key,
            }
        )
        if self.bet_fund_raises is not None:
            raise self.bet_fund_raises
        if idempotency_key in self._timeout:
            raise SogoTemporaryError(None, 0)
        if idempotency_key in self._fail:
            raise SogoPermanentError(self._fail[idempotency_key], 422)
        existing = self._transactions.get(idempotency_key)
        if existing is not None:
            return existing
        tx = SogoTransaction(
            reference=_new_bill_reference(),
            idempotency_key=idempotency_key,
            status="processing",  # Sogo's first answer for bills is always processing
            amount_ngn=amount,
            provider_cost=amount,
        )
        self._transactions[idempotency_key] = tx
        self._transactions[tx.reference] = tx
        return tx

    async def get_bill_transaction(self, ref_or_key: str, *, by_key: bool) -> SogoTransaction:
        tx = self._transactions.get(ref_or_key)
        if tx is None:
            raise SogoNotFound("not_found")
        return tx

    async def discount_rates(self) -> dict:
        return {"tier": "silver", "rates": {}}
