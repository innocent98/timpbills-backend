"""Sessions survive the python-jose to PyJWT swap.

The constants below were minted by python-jose 3.5.0 with the secret below
(placeholder, not a real key) BEFORE the migration. If PyJWT can still verify
them and read the same claims, every access token, refresh token and pin-setup
token already in users' hands keeps working after deploy."""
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

_SECRET = "compat-secret-compat-secret-compat-secret-00"  # placeholder
ACCESS = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyLTEiLCJqdGkiOiJhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYSIsImlhdCI6MTc5NjAwMDAwMCwiZXhwIjo0MTAyNDQ0ODAwLCJpYXRfbXMiOjE3OTYwMDAwMDAxMjMsInNjb3BlIjoicGluIn0.J24wt4F8YpY92bp6AzU6y98J1CXC0jIFQazHUAzwlks'
REFRESH = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyLTEiLCJqdGkiOiJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYiIsInR5cCI6InJlZnJlc2giLCJpYXQiOjE3OTYwMDAwMDAsImV4cCI6NDEwMjQ0NDgwMCwiaWF0X21zIjoxNzk2MDAwMDAwNDU2LCJic2lkIjoic2Vzcy05In0.bYdqxaX22WVL4PAiU76_KzLC7c9_s6jqDxccimYUsHc'
PIN_SETUP = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyLTEiLCJzY29wZSI6InBpbl9zZXR1cCIsImp0aSI6ImNjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjY2NjIiwiaWF0IjoxNzk2MDAwMDAwLCJleHAiOjQxMDI0NDQ4MDB9.5zQEuUp7APmtyzfvyDKX3UCHxReLco6TM1kcoJ5fSRI'
EXPIRED = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyLTEiLCJqdGkiOiJkZGRkZGRkZGRkZGRkZGRkZGRkZGRkZGRkZGRkZGRkZCIsImlhdCI6MTc5NjAwMDAwMCwiZXhwIjoxNzk2MDAwMDYwfQ.zRNCZppIFMuuFZWpPZMkZ7JkGdoSFx922QmmoNrSwak'
FUTURE_IAT = 'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyLTEiLCJqdGkiOiJlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZSIsImlhdCI6NDEwMjQ0MzgwMCwiZXhwIjo0MTAyNDQ0ODAwfQ.swGnVwOag56li2ZUhIpTrT8cw4CMilHleTdNxR6FfLg'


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
