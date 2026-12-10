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
    betting_funding = "betting_funding"
    epin           = "epin"
    reward         = "reward"
    reward_clawback = "reward_clawback"
    p2p_sent       = "p2p_sent"
    p2p_received   = "p2p_received"
    bank_transfer  = "bank_transfer"
    transfer_fee   = "transfer_fee"
    levy           = "levy"
    migration      = "migration"


class VirtualAccountStatus(str, enum.Enum):
    pending_identity = "pending_identity"
    pending_assign   = "pending_assign"
    active           = "active"
    failed           = "failed"
    deactivated      = "deactivated"


# A DVA in any of these can still fund (or later fund) the wallet through
# Paystack, so the wallet must not move to Anchor. Only failed and deactivated
# are clear.
DVA_BLOCKING_STATUSES = (
    VirtualAccountStatus.pending_identity,
    VirtualAccountStatus.pending_assign,
    VirtualAccountStatus.active,
)


class SpendLockReason(str, enum.Enum):
    over_cap = "over_cap"
    migrating = "migrating"


class UserAccessState(str, enum.Enum):
    """AML plan 4.1. Separate from ``users.is_active`` (account deletion owns that
    flag, and ``cancel_deletion`` must never undo a suspension)."""
    active     = "active"
    restricted = "restricted"   # signs in, receives money, cannot send or pay
    suspended  = "suspended"    # cannot sign in; every session revoked
    closed     = "closed"       # terminal


class WalletProvider(str, enum.Enum):
    paystack = "paystack"
    anchor   = "anchor"


class DriftStatus(str, enum.Enum):
    suspect      = "suspect"
    open         = "open"
    acknowledged = "acknowledged"
    cleared      = "cleared"


class BookDirection(str, enum.Enum):
    debit  = "debit"    # user -> Master
    credit = "credit"   # Master -> user
    transfer = "transfer"  # user -> user (P2P)


class BookPurpose(str, enum.Enum):
    purchase = "purchase"
    refund   = "refund"
    reward   = "reward"
    clawback = "clawback"
    external = "external"
    p2p      = "p2p"
    fee      = "fee"
    migration   = "migration"
    dva_forward = "dva_forward"


class MigrationStatus(str, enum.Enum):
    staged    = "staged"
    completed = "completed"
    # Counting failed checks (balance mismatch, negative delta); no money staged.
    retrying  = "retrying"
    # Past the attempt cap: ops must look. Skipped by the task and the script.
    needs_ops = "needs_ops"


class BookStatus(str, enum.Enum):
    queued         = "queued"
    sending        = "sending"
    completed      = "completed"
    failed         = "failed"
    late_completed = "late_completed"


class NipStatus(str, enum.Enum):
    sending    = "sending"     # create outcome unknown, looked up by reference
    pending    = "pending"     # accepted by Anchor, money held
    successful = "successful"
    failed     = "failed"
    reversed   = "reversed"


class MoneyRequestStatus(str, enum.Enum):
    pending   = "pending"
    paid      = "paid"
    declined  = "declined"
    cancelled = "cancelled"
    expired   = "expired"


class TransferReportReason(str, enum.Enum):
    wrong_person = "wrong_person"
    wrong_amount = "wrong_amount"
    suspicious   = "suspicious"
    other        = "other"


class TransferReportStatus(str, enum.Enum):
    open     = "open"
    resolved = "resolved"


# ── Business customers (plan 2026-12-10-business-customers, 4.1 and 4.2) ──
# Stored as VARCHAR plus a CHECK built from these values (``values_sql``), not
# as native Postgres enums: Anchor's lists may grow, and a CHECK is one
# migration to widen where ``ALTER TYPE ... ADD VALUE`` is not.


def values_sql(enum_cls: type[enum.Enum]) -> str:
    """``'a', 'b'`` for a CHECK ``IN (...)``; the values are our own literals."""
    return ", ".join(f"'{m.value}'" for m in enum_cls)


class BusinessStatus(str, enum.Enum):
    draft              = "draft"
    submitted          = "submitted"
    in_review          = "in_review"
    changes_requested  = "changes_requested"
    rejected           = "rejected"
    kyb_submitted      = "kyb_submitted"
    awaiting_documents = "awaiting_documents"
    kyb_manual_review  = "kyb_manual_review"
    kyb_rejected       = "kyb_rejected"
    verified           = "verified"
    active             = "active"
    suspended          = "suspended"
    under_review       = "under_review"
    closed             = "closed"


class BusinessRegistrationType(str, enum.Enum):
    """Anchor's eight values, spelled as Anchor spells them. B2 allows two."""

    Private_Incorporated     = "Private_Incorporated"
    Incorporated_Trustees    = "Incorporated_Trustees"
    Business_Name            = "Business_Name"
    Free_Zone                = "Free_Zone"
    Gov                      = "Gov"
    Private_Incorporated_Gov = "Private_Incorporated_Gov"
    Cooperative_Society      = "Cooperative_Society"
    Public_Incorporated      = "Public_Incorporated"


class BusinessRiskRating(str, enum.Enum):
    low    = "low"
    medium = "medium"
    high   = "high"


class BusinessVolumeBand(str, enum.Enum):
    under_1m    = "under_1m"
    m1_to_10m   = "1m_to_10m"
    m10_to_50m  = "10m_to_50m"
    over_50m    = "over_50m"


class OfficerIdType(str, enum.Enum):
    DRIVERS_LICENSE = "DRIVERS_LICENSE"
    VOTERS_CARD     = "VOTERS_CARD"
    PASSPORT        = "PASSPORT"
    NATIONAL_ID     = "NATIONAL_ID"
    NIN_SLIP        = "NIN_SLIP"


class OfficerIdentityCheck(str, enum.Enum):
    not_run  = "not_run"
    pending  = "pending"
    matched  = "matched"
    mismatch = "mismatch"
    failed   = "failed"


class OfficerScreening(str, enum.Enum):
    not_run               = "not_run"
    clear                 = "clear"
    possible_match        = "possible_match"
    confirmed_match       = "confirmed_match"
    cleared_by_compliance = "cleared_by_compliance"


class BusinessDocumentStatus(str, enum.Enum):
    missing  = "missing"
    uploaded = "uploaded"
    sent     = "sent"
    approved = "approved"
    rejected = "rejected"


class BusinessAccountStatus(str, enum.Enum):
    active = "active"
    frozen = "frozen"
    closed = "closed"


class BusinessActorType(str, enum.Enum):
    """Who moved a business: the owner, an admin, Anchor, or a job."""

    user   = "user"
    admin  = "admin"
    anchor = "anchor"
    system = "system"
