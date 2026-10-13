"""Biometric device-key revocation helper.

Biometrics approve payments of any amount, so whenever the account owner
re-asserts control (credential change/reset, phone change, logout,
revoke-all, admin edit, account deletion) the device key must be gone.

Kept in its own module (no service imports) so every auth/admin/worker
site can call it without import cycles.
"""
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models.biometric_key import BiometricKey


def delete_biometric_key(db: Session, user_id: UUID) -> None:
    """Delete the user's biometric key row. Does NOT commit: callers commit
    inside their own existing transaction."""
    db.query(BiometricKey).filter(BiometricKey.user_id == user_id).delete(
        synchronize_session=False
    )
