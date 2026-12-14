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
    # Virtual cards (plan 2026-12-10-virtual-cards, 4.2). Card payments are
    # not transactions: they spend the card balance, not the wallet. A fee
    # refund is an ordinary ``refund`` row (refund_router), like every refund.
    card_fee        = "card_fee"
    card_funding    = "card_funding"
    card_unfunding  = "card_unfunding"
    # Savings pockets (plan 4.2): money moved between the balance and a pocket
    # inside the same account. Recorded ``success`` at once; they never change
    # ``wallets.balance`` and never count toward sending limits.
    pocket_deposit    = "pocket_deposit"
    pocket_withdrawal = "pocket_withdrawal"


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
    open               = "open"
    investigating      = "investigating"
    awaiting_recipient = "awaiting_recipient"
    resolved           = "resolved"


class RecallResolution(str, enum.Enum):
    """How a transfer report was closed (AML Task 9). Only
    ``forced_reversal`` moves money, and only through a two-person approval."""

    returned_by_recipient   = "returned_by_recipient"
    no_action               = "no_action"
    refunded_by_us          = "refunded_by_us"
    forced_reversal         = "forced_reversal"
    referred_to_anchor      = "referred_to_anchor"
    referred_to_authorities = "referred_to_authorities"
    duplicate               = "duplicate"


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


# Moves between the balance and a pocket. No money enters or leaves the account,
# so statements, spend summaries, cashback, limits, transfer reports and admin
# money totals leave them out (savings pockets plan 4.3, decision P15). History
# lists them ("Saved to Rent").
POCKET_TX_TYPES: frozenset[TransactionType] = frozenset(
    {TransactionType.pocket_deposit, TransactionType.pocket_withdrawal}
)


class PocketColour(str, enum.Enum):
    """The five pocket colours of the 2026-12-09 handoff, stored by name."""
    violet = "violet"
    green  = "green"
    amber  = "amber"
    pink   = "pink"
    ink    = "ink"


# Hex values the app paints for each colour (handoff swatches).
POCKET_COLOUR_HEX: dict[PocketColour, str] = {
    PocketColour.violet: "#5B3FE6",
    PocketColour.green:  "#067647",
    PocketColour.amber:  "#B54708",
    PocketColour.pink:   "#C11574",
    PocketColour.ink:    "#1D2939",
}


class PocketStatus(str, enum.Enum):
    open   = "open"
    closed = "closed"


class PocketEntryKind(str, enum.Enum):
    deposit    = "deposit"      # balance -> pocket (user, PIN)
    withdrawal = "withdrawal"   # pocket -> balance (user)
    close      = "close"        # pocket deleted; whatever was in it -> balance
    shortfall  = "shortfall"    # taken back to cover a debit we could not refuse
