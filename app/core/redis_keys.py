"""Redis key formats shared across services and dependencies (no service imports)."""

from uuid import UUID


def bio_pay_block_key(user_id: UUID | str, bsid: str) -> str:
    """Set on biometric sign in; the first money operation then needs the PIN.

    Bound to the biometric sign-in session (``bsid`` claim), so a PIN typed in
    any other session of the same user does not clear it."""
    return f"bio_pay_block:{user_id}:{bsid}"


def bsid_from_claims(claims: dict) -> str | None:
    """The biometric session id carried by a token, or None (any other session)."""
    bsid = claims.get("bsid")
    return bsid if isinstance(bsid, str) and bsid else None
