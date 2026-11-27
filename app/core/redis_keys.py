"""Redis key formats shared across services and dependencies (no service imports)."""

from uuid import UUID


def bio_pay_block_key(user_id: UUID | str, bsid: str) -> str:
    """Set on biometric sign in; the first money operation then needs the PIN.

    BOUND block: bound to the biometric sign-in session (``bsid`` claim), so a PIN typed in
    any other session of the same user does not clear it."""
    return f"bio_pay_block:{user_id}:{bsid}"


def bio_pay_block_unbound_key(user_id: UUID | str) -> str:
    """UNBOUND first-payment block, one per user (the original key format).

    Set when a biometric sign in is gate-routed (no tokens issued, so no bsid
    exists); the follow-on OTP or PIN-setup session carries no bsid yet the
    device key still exists. It applies only to callers whose token has no
    bsid, and any successful PIN check of the owner clears it. Also honours
    per-user keys left over from before the session-bound format."""
    return f"bio_pay_block:{user_id}"


def bsid_from_claims(claims: dict) -> str | None:
    """The biometric session id carried by a token, or None (any other session)."""
    bsid = claims.get("bsid")
    return bsid if isinstance(bsid, str) and bsid else None
