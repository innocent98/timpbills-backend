"""Termii delivery-report signature.

Termii's docs say the request carries ``X-Termii-Signature``, an HMAC SHA512
of the event payload signed with the account secret. They do not state the
digest encoding or where the secret is shown in the console, so we accept the
two usual encodings (hex and base64) and key it with ``TERMII_WEBHOOK_SECRET``.
Verification is over the RAW request bytes, before any JSON parsing.
"""

import base64
import hashlib
import hmac


def verify_termii_signature(raw_body: bytes, header: str | None, secret: str) -> bool:
    if not header or not secret:
        return False
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha512).digest()
    candidate = header.strip()
    hex_ok = hmac.compare_digest(candidate.lower().encode(), digest.hex().encode())
    b64_ok = hmac.compare_digest(candidate.encode(), base64.b64encode(digest))
    return hex_ok or b64_ok
