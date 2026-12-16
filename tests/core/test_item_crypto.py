"""AES-256-GCM envelope for delivered items (PINs, vouchers, gift-card codes)."""
import base64
import os

import pytest

from app.core import item_crypto
from app.core.config import settings


def _key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


@pytest.fixture
def ring(monkeypatch):
    k1, k2 = _key(), _key()
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", f"k1:{k1},k2:{k2}")
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")
    return k1, k2


def test_round_trip_and_key_id_prefix(ring):
    token = item_crypto.encrypt_text("secret-pin-123")
    assert token.startswith("k1:")
    assert "secret-pin-123" not in token
    assert item_crypto.decrypt_text(token) == "secret-pin-123"


def test_same_plaintext_gives_different_tokens(ring):
    assert item_crypto.encrypt_text("x") != item_crypto.encrypt_text("x")


def test_rotation_old_key_still_decrypts(ring, monkeypatch):
    old = item_crypto.encrypt_text("rotate-me")
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k2")
    new = item_crypto.encrypt_text("rotate-me")
    assert new.startswith("k2:")
    assert item_crypto.decrypt_text(old) == "rotate-me"
    assert item_crypto.decrypt_text(new) == "rotate-me"


def test_relabelled_key_id_fails_authentication(ring):
    token = item_crypto.encrypt_text("abc")
    relabelled = "k2:" + token.split(":", 1)[1]
    with pytest.raises(ValueError):
        item_crypto.decrypt_text(relabelled)


@pytest.mark.parametrize("bad", ["", "nocolon", "k1:", "k1:!!!notb64", "k1:AAAA", "k9:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"])
def test_malformed_or_unknown_tokens_raise_value_error(ring, bad):
    with pytest.raises(ValueError):
        item_crypto.decrypt_text(bad)


def test_error_messages_never_echo_token_or_plaintext(ring):
    token = item_crypto.encrypt_text("very-secret")
    tampered = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
    with pytest.raises(ValueError) as ei:
        item_crypto.decrypt_text(tampered)
    assert "very-secret" not in str(ei.value) and tampered not in str(ei.value)


def test_configured_flag(monkeypatch):
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", None)
    assert item_crypto.is_configured() is False
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", f"k1:{_key()}")
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")
    assert item_crypto.is_configured() is True


@pytest.mark.parametrize(
    "raw",
    ["k1", "k1:", ":abc", "k1:not-base64!!", f"k1:{base64.b64encode(b'short').decode()}",
     f"k1:{_key()},k1:{_key()}"],
)
def test_malformed_ring_raises_not_configured(monkeypatch, raw):
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", raw)
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")
    with pytest.raises(item_crypto.ItemCryptoNotConfigured):
        item_crypto.encrypt_text("x")


def test_active_key_missing_from_ring_raises(monkeypatch):
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", f"k1:{_key()}")
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k7")
    with pytest.raises(item_crypto.ItemCryptoNotConfigured):
        item_crypto.encrypt_text("x")
