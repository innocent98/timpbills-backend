from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class EpinPurchaseRequest(BaseModel):
    """One buy contract for both tabs of the app's ePIN screen.

    ``airtime``: ``network`` (mtn, glo, airtel, 9mobile), ``value`` (100, 200,
    500, 1000), ``quantity`` is packs of 10 cards (1 to 5). ``exam``: ``item_id``
    from the catalogue (``<service_id>:<variation_code>``) and a quantity.
    ``expected_amount`` is the total the user saw.
    """

    tab: Literal["airtime", "exam"]
    network: str | None = Field(default=None, max_length=20)
    value: int | None = Field(default=None, ge=1, le=100000)
    item_id: str | None = Field(default=None, max_length=110)
    quantity: int = Field(ge=1, le=10)
    expected_amount: Decimal = Field(gt=Decimal("0"), le=Decimal("10000000"))

    @model_validator(mode="after")
    def _tab_fields(self) -> "EpinPurchaseRequest":
        if self.tab == "airtime":
            if not self.network or self.value is None:
                raise ValueError("network and value are required for airtime")
            self.network = self.network.strip().lower()
        elif not self.item_id or ":" not in self.item_id:
            raise ValueError("item_id is required for exam")
        return self


class EpinPurchaseResponse(BaseModel):
    reference: str
    status: str
    total: Decimal
    title: str
    quantity: int
