"""Anchor webhook signature verification (HMAC-SHA1, Base64 of the hex digest)."""

import base64
import hashlib
import hmac

from app.integrations.anchor.signature import verify_anchor_signature

SECRET = "test-anchor-webhook-secret"
BODY = b'{"id":"evt-1","type":"nip.inbound.completed"}'


def _digest(body: bytes = BODY, secret: str = SECRET) -> hmac.HMAC:
    return hmac.new(secret.encode(), body, hashlib.sha1)


def _b64_of_hex(body: bytes = BODY, secret: str = SECRET) -> str:
    return base64.b64encode(_digest(body, secret).hexdigest().encode()).decode()


def _b64_of_raw(body: bytes = BODY, secret: str = SECRET) -> str:
    return base64.b64encode(_digest(body, secret).digest()).decode()


def test_b64_of_hex_form():
    assert verify_anchor_signature(BODY, _b64_of_hex(), SECRET) == "b64_of_hex"


def test_b64_of_raw_form_rejected():
    # Removed after the first real staging event matched b64_of_hex only.
    assert verify_anchor_signature(BODY, _b64_of_raw(), SECRET) is None


def test_plain_hex_form_rejected():
    assert verify_anchor_signature(BODY, _digest().hexdigest(), SECRET) is None


def test_wrong_secret():
    assert verify_anchor_signature(BODY, _b64_of_hex(secret="other"), SECRET) is None


def test_missing_header():
    assert verify_anchor_signature(BODY, None, SECRET) is None
    assert verify_anchor_signature(BODY, "", SECRET) is None
    assert verify_anchor_signature(BODY, "   ", SECRET) is None


def test_overlong_header():
    assert verify_anchor_signature(BODY, "a" * 257, SECRET) is None


def test_empty_secret_never_verifies():
    assert verify_anchor_signature(BODY, _b64_of_hex(secret=""), "") is None
    assert verify_anchor_signature(BODY, _digest(secret="").hexdigest(), "") is None
    assert verify_anchor_signature(BODY, _b64_of_raw(secret=""), "") is None


def test_tampered_body():
    assert verify_anchor_signature(BODY + b" ", _b64_of_hex(), SECRET) is None


def test_whitespace_stripped_header():
    assert verify_anchor_signature(BODY, f"  {_b64_of_hex()}\n", SECRET) == "b64_of_hex"
