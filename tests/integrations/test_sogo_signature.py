import hashlib
import hmac

from app.integrations.sogo.signature import verify_sogo_signature

BODY = b'{"event":"transaction.completed"}'
SECRET = "whsec_test"


def _sig(body: bytes = BODY, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_valid():
    assert verify_sogo_signature(BODY, _sig(), SECRET) is True


def test_wrong_secret():
    assert verify_sogo_signature(BODY, _sig(secret="other"), SECRET) is False


def test_tampered_body():
    assert verify_sogo_signature(BODY + b" ", _sig(), SECRET) is False


def test_missing_prefix():
    bare = _sig().removeprefix("sha256=")
    assert verify_sogo_signature(BODY, bare, SECRET) is False


def test_missing_header():
    assert verify_sogo_signature(BODY, None, SECRET) is False
    assert verify_sogo_signature(BODY, "", SECRET) is False


def test_non_ascii_header_is_false_not_error():
    assert verify_sogo_signature(BODY, "sha256=éé", SECRET) is False
