"""Request bodies for N18 (security settings and step-up)."""

from datetime import time
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class SecuritySettingsPatch(BaseModel):
    """Only the fields that change. Times are Lagos wall clock ``HH:MM``."""

    model_config = ConfigDict(extra="forbid")

    night_shield_enabled: bool | None = None
    night_start: time | None = None
    night_end: time | None = None
    night_amount: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    large_amount_enabled: bool | None = None
    large_amount: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)


class StepUpCompleteRequest(BaseModel):
    reference_id: str = Field(min_length=1, max_length=64)
