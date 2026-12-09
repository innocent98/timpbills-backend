"""Sessions survive the python-jose to PyJWT swap.

The tokens below are built in jose's exact wire format (see ``_jose_style``). If
PyJWT can still verify them and read the same claims, every access token, refresh token and pin-setup
token already in users' hands keeps working after deploy."""
import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import settings
from app.core.security import (
    create_access_token,
    create_refresh_token,
    create_pin_setup_token,
    decode_token,
    token_issued_at_or_before,
    verify_pin_setup_token,
)

_SECRET = "compat-" + "x" * 40  # placeholder, built at runtime

# python-jose 3.5.0 emits: base64url(compact header) . base64url(compact payload) .
# base64url(HMAC-SHA256). The header segment is the fixed string below and claim
# order is insertion order. Output was compared byte-for-byte against jose 3.5.0 on
# 2026-12-09 (identical header segment, identical payload JSON), so building the
# token here is the same bytes jose produced, without committing literal tokens.
_FAR = 4102444800  # 2100-01-01
_IAT = 1796000000


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jose_style(claims: dict) -> str:
    head = _b64(b'{"alg":"HS256","typ":"JWT"}')
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"


ACCESS = _jose_style({"sub": "user-1", "jti": "a" * 32, "iat": _IAT, "exp": _FAR,
                      "iat_ms": _IAT * 1000 + 123, "scope": "pin"})
REFRESH = _jose_style({"sub": "user-1", "jti": "b" * 32, "typ": "refresh", "iat": _IAT,
                       "exp": _FAR, "iat_ms": _IAT * 1000 + 456, "bsid": "sess-9"})
PIN_SETUP = _jose_style({"sub": "user-1", "scope": "pin_setup", "jti": "c" * 32,
                         "iat": _IAT, "exp": _FAR})
EXPIRED = _jose_style({"sub": "user-1", "jti": "d" * 32, "iat": _IAT, "exp": _IAT + 60})
FUTURE_IAT = _jose_style({"sub": "user-1", "jti": "e" * 32, "iat": _FAR - 1000, "exp": _FAR})


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(settings, "SECRET_KEY", _SECRET)


def test_jose_minted_access_token_decodes_with_identical_claims():
    c = decode_token(ACCESS)
    assert c == {"sub": "user-1", "jti": "a" * 32, "iat": 1796000000, "exp": 4102444800,
                 "iat_ms": 1796000000123, "scope": "pin"}


def test_jose_minted_refresh_token_keeps_typ_bsid_and_iat_ms():
    c = decode_token(REFRESH)
    assert (c["typ"], c["bsid"], c["jti"], c["iat_ms"]) == ("refresh", "sess-9", "b" * 32, 1796000000456)


def test_jose_minted_pin_setup_token_verifies():
    assert verify_pin_setup_token(PIN_SETUP)["sub"] == "user-1"


def test_revocation_stamp_logic_reads_jose_minted_iat_ms():
    c = decode_token(REFRESH)
    stamp = datetime.fromtimestamp(1796000000.456, tz=UTC)
    assert token_issued_at_or_before(c, stamp) is True
    assert token_issued_at_or_before(c, stamp - timedelta(milliseconds=1)) is False


def test_expired_jose_token_is_rejected_as_a_token_error():
    with pytest.raises(jwt.PyJWTError):
        decode_token(EXPIRED)


def test_token_with_iat_ahead_of_this_clock_is_still_accepted():
    """python-jose never checked iat; replicas with skewed clocks must not sign users out."""
    assert decode_token(FUTURE_IAT)["sub"] == "user-1"


@pytest.mark.parametrize("bad", ["", "abc", "a.b.c", None])
def test_garbage_is_a_token_error_not_a_crash(bad):
    with pytest.raises(jwt.PyJWTError):
        decode_token(bad)


def test_tampered_signature_is_rejected():
    head, body, sig = ACCESS.split(".")
    flipped = sig[:-2] + ("AA" if not sig.endswith("AA") else "BB")
    with pytest.raises(jwt.PyJWTError):
        decode_token(f"{head}.{body}.{flipped}")


def test_alg_none_and_wrong_alg_are_rejected():
    forged = jwt.encode({"sub": "user-1"}, "", algorithm="none")
    with pytest.raises(jwt.PyJWTError):
        decode_token(forged)
    hs512 = jwt.encode({"sub": "user-1"}, _SECRET, algorithm="HS512")
    with pytest.raises(jwt.PyJWTError):
        decode_token(hs512)


def test_tokens_we_mint_have_the_same_header_and_claim_shape():
    """Rollback safety: what we mint now is the same compact HS256 JWS jose produced."""
    import base64
    import json

    def seg(t, i):
        s = t.split(".")[i]
        return json.loads(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)))

    mine = create_access_token(subject="user-1", extra={"scope": "pin"})
    assert seg(mine, 0) == seg(ACCESS, 0) == {"alg": "HS256", "typ": "JWT"}
    assert set(seg(mine, 1)) == set(seg(ACCESS, 1)) and isinstance(seg(mine, 1)["iat"], int)
    refresh = create_refresh_token(subject="user-1", jti="x" * 32, bsid="s")
    assert set(seg(refresh, 1)) == set(seg(REFRESH, 1))
    assert set(seg(create_pin_setup_token(user_id="user-1"), 1)) >= {"sub", "scope", "jti", "iat", "exp"}
