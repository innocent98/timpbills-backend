"""Redis key formats shared across services and dependencies (no service imports)."""

from uuid import UUID


def bio_pay_ok_key(user_id: UUID | str, bsid: str) -> str:
    """PIN-entered marker for one biometric sign-in session (``bsid`` claim).

    INVERTED, fail-closed semantics: a session that carries a ``bsid`` is blocked from
    paying unless this key exists. It is set by a successful PIN check made in that
    same session (TTL = refresh lifetime), so a lost, expired or evicted key costs one
    extra PIN prompt instead of silently letting the session pay without one. A PIN
    typed in any other session of the same user does not set it."""
    return f"bio_pay_ok:{user_id}:{bsid}"


def bio_pay_block_unbound_key(user_id: UUID | str) -> str:
    """UNBOUND first-payment block, one per user (the original key format).

    Set when a biometric sign in is gate-routed (no tokens issued, so no bsid
    exists); the follow-on OTP or PIN-setup session carries no bsid yet the
    device key still exists. It is presence-based and applies only to callers
    whose token has no bsid; any successful PIN check of the owner clears it.
    Also honours per-user keys left over from before the session-bound format."""
    return f"bio_pay_block:{user_id}"


def bsid_from_claims(claims: dict) -> str | None:
    """The biometric session id carried by a token, or None (any other session)."""
    bsid = claims.get("bsid")
    return bsid if isinstance(bsid, str) and bsid else None
