"""Anchor webhook signature: HMAC-SHA1 of the RAW request body, keyed with the
webhook token, carried in ``x-anchor-signature``.

Anchor's prose says Base64(HMAC_SHA1(body)) but every code sample Base64-encodes
the lowercase HEX digest string. The first real event delivered to staging
(2026-12-02, dashboard test event from 18.133.55.102) matched ``b64_of_hex``, so
that is the only form accepted. The other two candidate encodings (base64 of the
raw digest, plain hex) were removed after that evidence.
"""

import base64
import hashlib
import hmac

MAX_HEADER_LEN = 256


def verify_anchor_signature(raw_body: bytes, header: str | None, secret: str) -> str | None:
    """Return ``"b64_of_hex"`` when the header matches, else None."""
    if not secret or not header:
        return None
    presented = header.strip()
    if not presented or len(presented) > MAX_HEADER_LEN:
        return None
    hex_digest = hmac.new(secret.encode(), raw_body, hashlib.sha1).hexdigest()
    expected = base64.b64encode(hex_digest.encode()).decode()
    if hmac.compare_digest(presented.encode(), expected.encode()):
        return "b64_of_hex"
    return None
