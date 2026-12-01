"""Anchor webhook signature: HMAC-SHA1 of the RAW request body, keyed with the
webhook token, carried in ``x-anchor-signature``.

Anchor's prose says Base64(HMAC_SHA1(body)) but every code sample Base64-encodes
the lowercase HEX digest string. Until a dashboard sample event settles it, all
three plausible encodings are accepted and the matched form name is returned so
it can be logged and the other two dropped later.
"""

import base64
import hashlib
import hmac

MAX_HEADER_LEN = 256


def verify_anchor_signature(raw_body: bytes, header: str | None, secret: str) -> str | None:
    """Return the matched form (``b64_of_hex``, ``b64_of_raw``, ``hex``) or None."""
    if not secret or not header:
        return None
    presented = header.strip()
    if not presented or len(presented) > MAX_HEADER_LEN:
        return None
    mac = hmac.new(secret.encode(), raw_body, hashlib.sha1)
    hex_digest = mac.hexdigest()
    candidates = (
        ("b64_of_hex", base64.b64encode(hex_digest.encode()).decode()),
        ("b64_of_raw", base64.b64encode(mac.digest()).decode()),
        ("hex", hex_digest),
    )
    presented_b = presented.encode()
    matched: str | None = None
    # Evaluate every candidate (no early exit) so timing does not reveal which
    # form was close.
    for name, expected in candidates:
        if hmac.compare_digest(presented_b, expected.encode()) and matched is None:
            matched = name
    return matched
