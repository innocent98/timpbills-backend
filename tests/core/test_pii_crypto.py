"""PII encryption: AES-256-GCM key ring + keyed blind index."""

import base64

import pytest

from app.core import pii_crypto
from app.core.config import settings
from app.core.pii_crypto import (
    PiiCryptoNotConfigured,
    blind_index,
    decrypt_pii,
    encrypt_pii,
)

K1 = base64.b64encode(b"\x01" * 32).decode()
K2 = base64.b64encode(b"\x02" * 32).decode()
BLIND = "test-blind-index-key-not-real-0123456789"


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", f"k1:{K1}")
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", BLIND)


def test_round_trip():
    assert decrypt_pii(encrypt_pii("22222222200")) == "22222222200"


def test_ciphertext_differs_each_call():
    assert encrypt_pii("22222222200") != encrypt_pii("22222222200")


def test_token_has_key_id_prefix():
    assert encrypt_pii("22222222200").startswith("k1:")


def test_plaintext_not_in_token():
    assert "22222222200" not in encrypt_pii("22222222200")


def test_rotation_old_key_still_decrypts(monkeypatch):
    old = encrypt_pii("22222222200")
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", f"k1:{K1},k2:{K2}")
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k2")
    assert decrypt_pii(old) == "22222222200"
    assert encrypt_pii("x").startswith("k2:")


def test_tampered_token_raises():
    token = encrypt_pii("22222222200")
    key_id, b64 = token.split(":", 1)
    raw = bytearray(base64.b64decode(b64))
    raw[-1] ^= 0x01
    bad = f"{key_id}:{base64.b64encode(bytes(raw)).decode()}"
    with pytest.raises(ValueError):
        decrypt_pii(bad)


def test_swapped_key_id_raises(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", f"k1:{K1},k2:{K2}")
    token = encrypt_pii("22222222200")
    with pytest.raises(ValueError):
        decrypt_pii("k2:" + token.split(":", 1)[1])


@pytest.mark.parametrize("bad", ["", "nocolon", "k1:", "k1:!!!notbase64", "k1:AAAA"])
def test_malformed_token_raises(bad):
    with pytest.raises(ValueError):
        decrypt_pii(bad)


def test_unknown_key_id_does_not_echo_prefix():
    with pytest.raises(ValueError) as exc:
        decrypt_pii("evil-prefix:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    assert "evil-prefix" not in str(exc.value)
    assert K1 not in str(exc.value)


def test_errors_never_contain_key_or_plaintext(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", "k1:not-base64-key!!")
    with pytest.raises(PiiCryptoNotConfigured) as exc:
        encrypt_pii("22222222200")
    assert "not-base64-key" not in str(exc.value)
    assert "22222222200" not in str(exc.value)


def test_blind_index_stable_and_keyed(monkeypatch):
    a = blind_index("22222222200")
    assert a == blind_index("22222222200")
    assert len(a) == 64 and a != "22222222200"
    assert blind_index(" 222 ") == blind_index("222")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "another-blind-key-not-real-0123456789")
    assert blind_index("22222222200") != a


def test_missing_keys_raise_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", None)
    with pytest.raises(PiiCryptoNotConfigured):
        encrypt_pii("x")
    with pytest.raises(PiiCryptoNotConfigured):
        decrypt_pii("k1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", None)
    with pytest.raises(PiiCryptoNotConfigured):
        blind_index("x")


def test_active_key_missing_from_ring_raises(monkeypatch):
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k7")
    with pytest.raises(PiiCryptoNotConfigured):
        encrypt_pii("x")


@pytest.mark.parametrize(
    "ring",
    [
        "k1:" + base64.b64encode(b"\x01" * 16).decode(),  # 16 bytes
        "k1:" + base64.b64encode(b"\x01" * 33).decode(),  # 33 bytes
        "k1",  # no colon
        "k1:%%%",  # not base64
    ],
)
def test_bad_key_ring_raises(monkeypatch, ring):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", ring)
    with pytest.raises(PiiCryptoNotConfigured):
        encrypt_pii("x")


def test_module_exports():
    assert issubclass(PiiCryptoNotConfigured, RuntimeError)
    assert pii_crypto.encrypt_pii is encrypt_pii


def test_duplicate_key_ids_raise(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", f"k1:{K1},k1:{K2}")
    with pytest.raises(PiiCryptoNotConfigured):
        encrypt_pii("x")


@pytest.mark.parametrize("key", ["", "   ", "short-key", " " * 40])
def test_weak_blind_index_key_raises(monkeypatch, key):
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", key)
    with pytest.raises(PiiCryptoNotConfigured):
        blind_index("x")


def test_blind_index_key_whitespace_is_stripped(monkeypatch):
    expected = blind_index("22222222200")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", BLIND + "\n")
    assert blind_index("22222222200") == expected
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "  " + BLIND + " ")
    assert blind_index("22222222200") == expected
