from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class SogoCountry(_Frozen):
    code: str
    name: str
    flag_url: str | None = None


class SogoProduct(_Frozen):
    id: int
    name: str
    brand: str
    country_code: str
    currency: str
    logo_url: str | None = None
    denomination_type: Literal["fixed", "range"]
    fixed_amounts: list[Decimal] = []
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None
    redeem_instructions: str | None = None


class SogoQuote(_Frozen):
    product_id: int
    amount: Decimal
    quantity: int
    unit_price_ngn: Decimal


class SogoTransaction(_Frozen):
    reference: str
    idempotency_key: str | None = None
    status: Literal["processing", "completed", "failed", "refunded", "cancelled"]
    amount_ngn: Decimal | None = None
    failure_reason: str | None = None
    gift_card_codes: list[dict] = []
    # Bills (betting, ePIN): what Sogo debited us, after our agent discount.
    provider_cost: Decimal | None = None
    epin_cards: list[dict] = []


class SogoEpinStock(_Frozen):
    """Packs in stock per network and denomination (``stock["MTN"][100] == 45``).
    Network keys are upper case; Sogo calls 9mobile ``T2MOBILE``."""

    stock: dict[str, dict[int, int]]
    pack_size: int = 10
    max_packs: int = 5

    def available(self, network: str, denomination: int) -> int:
        return self.stock.get(network.upper(), {}).get(denomination, 0)


class SogoBetAccount(_Frozen):
    """A betting account as Sogo's verify step reports it."""

    name: str
    username: str | None = None
    account_identifier: str
    provider: str
    provider_label: str | None = None
    min_payable_amount: Decimal | None = None
