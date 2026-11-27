"""Redis key formats shared across services and dependencies (no service imports)."""

from uuid import UUID


def bio_pay_block_key(user_id: UUID | str) -> str:
    """Set on biometric sign in; the first money operation then needs the PIN."""
    return f"bio_pay_block:{user_id}"
