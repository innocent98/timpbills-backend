"""Request bodies for the savings pocket routes.

Fields are loose on purpose (``Any`` where a value is validated): the pocket
service checks them and answers with the pocket error codes the app handles
(``POCKET_NAME_INVALID``, ``POCKET_TARGET_TOO_LOW`` and so on) instead of a
generic validation error.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict


class PocketCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Any = None
    target_amount: Any = None
    colour: Any = None
    # Both optional. ``target_date`` is display only; ``lock_until`` is the free
    # lock (a ``YYYY-MM-DD`` day, Africa/Lagos).
    target_date: Any = None
    lock_until: Any = None


class PocketUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Any = None
    target_amount: Any = None
    colour: Any = None
    # Sent as ``null`` it clears the target date; left out it is unchanged.
    target_date: Any = None


class PocketLockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    until: Any = None


class PocketDepositRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Any = None


class PocketWithdrawRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Any = None
