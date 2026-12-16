"""Sealed bytes (ePIN pack images): AES-GCM with the item key ring, owner-bound."""

import base64
import os

import pytest

from app.core.config import settings
from app.core.item_keyring import ItemCryptoNotConfigured
from app.core.sealed_bytes import open_bytes, seal_bytes

IMG = b"RIFF....WEBPVP8 fake image bytes " + bytes(range(64))


def _ring(*ids):
    return ",".join(f"{i}:{base64.b64encode(os.urandom(32)).decode()}" for i in ids)


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", _ring("k1", "k2"))
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")


def test_round_trip_and_ciphertext_hides_the_image(keys):
    blob = seal_bytes(IMG, owner="TMP-1")
    assert blob.startswith(b"v1|k1|")
    assert IMG not in blob and b"WEBP" not in blob
    assert open_bytes(blob, owner="TMP-1") == IMG


def test_two_seals_of_the_same_image_differ(keys):
    assert seal_bytes(IMG, owner="TMP-1") != seal_bytes(IMG, owner="TMP-1")


def test_blob_is_bound_to_its_owner(keys):
    blob = seal_bytes(IMG, owner="TMP-1")
    with pytest.raises(ValueError):
        open_bytes(blob, owner="TMP-2")


def test_tampered_blob_fails_and_error_holds_no_bytes(keys):
    blob = bytearray(seal_bytes(IMG, owner="TMP-1"))
    blob[-1] ^= 1
    with pytest.raises(ValueError) as e:
        open_bytes(bytes(blob), owner="TMP-1")
    assert "WEBP" not in str(e.value)


@pytest.mark.parametrize("blob", [b"", b"v1|", b"v1|k1|short", b"junk", b"v1|zz|" + b"x" * 40])
def test_malformed_blobs_raise_valueerror(keys, blob):
    with pytest.raises(ValueError):
        open_bytes(blob, owner="TMP-1")


def test_rotation_old_key_still_opens(monkeypatch):
    ring = _ring("k1", "k2")
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", ring)
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")
    old = seal_bytes(IMG, owner="TMP-1")
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k2")
    assert seal_bytes(IMG, owner="TMP-1").startswith(b"v1|k2|")
    assert open_bytes(old, owner="TMP-1") == IMG


def test_dev_without_a_key_stores_marked_plaintext(monkeypatch):
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    blob = seal_bytes(IMG, owner="TMP-1")
    assert blob.startswith(b"plain|")
    assert open_bytes(blob, owner="TMP-1") == IMG


def test_non_dev_without_a_key_refuses_to_store(monkeypatch):
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    with pytest.raises(ItemCryptoNotConfigured):
        seal_bytes(IMG, owner="TMP-1")


def test_non_dev_refuses_to_open_a_plain_blob(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    with pytest.raises(ValueError):
        open_bytes(b"plain|" + IMG, owner="TMP-1")
