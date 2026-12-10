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
    open     = "open"
    resolved = "resolved"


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
