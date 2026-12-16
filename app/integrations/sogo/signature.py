"""Sogo webhook signature: ``X-Sogo-Signature-256: sha256=<hex>`` where hex is
HMAC-SHA256 of the raw request body keyed with the webhook secret."""

import hashlib
import hmac


def verify_sogo_signature(raw_body: bytes, header: str | None, secret: str) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header.encode(), expected.encode())
