"""Shared SQL enum types — one place so Alembic picks them up consistently."""
import enum


class TransactionStatus(str, enum.Enum):
    pending        = "pending"
    processing     = "processing"
    success        = "success"
    failed         = "failed"
    refund_pending = "refund_pending"
    refunded       = "refunded"
    refund_failed  = "refund_failed"


class TransactionType(str, enum.Enum):
    wallet_funding = "wallet_funding"
    airtime        = "airtime"
    data           = "data"
    electricity    = "electricity"
    cable          = "cable"
    flight         = "flight"
    refund         = "refund"
    education      = "education"
    international_airtime = "international_airtime"
    gift_card      = "gift_card"


class VirtualAccountStatus(str, enum.Enum):
    pending_identity = "pending_identity"
    pending_assign   = "pending_assign"
    active           = "active"
    failed           = "failed"
    deactivated      = "deactivated"


class SpendLockReason(str, enum.Enum):
    over_cap = "over_cap"


class WalletProvider(str, enum.Enum):
    paystack = "paystack"
    anchor   = "anchor"


class DriftStatus(str, enum.Enum):
    suspect      = "suspect"
    open         = "open"
    acknowledged = "acknowledged"
    cleared      = "cleared"
