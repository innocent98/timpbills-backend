from decimal import Decimal

from pydantic import BaseModel, Field


class WalletResponse(BaseModel):
    balance: Decimal
    balance_cap: Decimal
    currency: str = "NGN"
    provider: str = "paystack"
    card_funding_enabled: bool = True
    frozen_until_bvn: bool = False
    bank_transfers_enabled: bool = False
    spend_locked: bool = False
    spend_locked_reason: str | None = None
    # AML Task 6b: balance minus the holds the customer was told about, and
    # those holds' total (a neutral line, no reason). A silent hold is in
    # neither; spending into it gets the plain 402 INSUFFICIENT_BALANCE.
    available_balance: Decimal | None = None
    amount_on_hold: Decimal = Decimal("0.00")
    # Savings pockets: money set aside (inside ``balance``, never spendable)
    # and whether the app may show Pockets. ``balance`` keeps meaning the
    # whole account so older builds do not break.
    pockets_total: Decimal = Decimal("0.00")
    pockets_enabled: bool = False


class FundWalletRequest(BaseModel):
    amount: Decimal = Field(gt=Decimal("0"))


class FundWalletResponse(BaseModel):
    reference: str
    authorization_url: str
    amount: Decimal
    fee: Decimal
