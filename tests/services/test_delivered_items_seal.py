"""seal_items / reveal_items: encryption at rest for delivered items."""
import base64
import os

import pytest

from app.core.config import settings
from app.services.delivered_items import (
    reveal_items,
    reveal_meta,
    seal_items,
    seal_meta,
    unseal_meta,
)


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", "k1:" + base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")


ITEMS = [
    {"kind": "pin", "value": "9999999999999999", "serial": "WRN999999999", "pin": None, "url": None},
    {"kind": "gift_card", "value": "AAAA-BBBB", "serial": "S1", "pin": "4321",
     "url": "https://claim.example/x", "expires_at": "2027-01-01"},
    {"kind": "voucher", "value": "VCH-1", "serial": None},
]


def test_seal_hides_secrets_but_keeps_kind_serial_expiry(keyed):
    sealed = seal_items(ITEMS)
    blob = repr(sealed)
    for secret in ("9999999999999999", "AAAA-BBBB", "4321", "claim.example", "VCH-1"):
        assert secret not in blob
    assert [i["kind"] for i in sealed] == ["pin", "gift_card", "voucher"]
    assert sealed[0]["serial"] == "WRN999999999"
    assert sealed[1]["expires_at"] == "2027-01-01"
    assert all("enc" in i and "value" not in i and "pin" not in i and "url" not in i for i in sealed)


def test_round_trip_restores_every_field(keyed):
    assert reveal_items(seal_items(ITEMS)) == ITEMS


def test_seal_is_idempotent_on_sealed_items(keyed):
    once = seal_items(ITEMS)
    assert seal_items(once) == once


def test_reveal_passes_legacy_plaintext_through(keyed):
    assert reveal_items(ITEMS) == ITEMS


def test_mixed_list_reveals_both(keyed):
    mixed = [seal_items([ITEMS[0]])[0], ITEMS[1]]
    assert reveal_items(mixed) == [ITEMS[0], ITEMS[1]]


def test_reveal_does_not_mutate_input(keyed):
    sealed = seal_items(ITEMS)
    snapshot = repr(sealed)
    reveal_items(sealed)
    assert repr(sealed) == snapshot


def test_undecryptable_item_is_withheld_not_raised(keyed, caplog):
    sealed = seal_items([ITEMS[0]])
    sealed[0]["enc"] = "k1:" + "A" * 60
    out = reveal_items(sealed)
    assert out == [{"kind": "pin", "serial": "WRN999999999", "value": None, "pin": None,
                    "url": None, "unavailable": True}]
    assert "9999999999999999" not in caplog.text


def test_dev_without_key_stores_plaintext(monkeypatch):
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    assert seal_items(ITEMS) == ITEMS


def test_outside_dev_without_key_refuses_to_store_plaintext(monkeypatch):
    from app.core.item_crypto import ItemCryptoNotConfigured

    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    with pytest.raises(ItemCryptoNotConfigured):
        seal_items(ITEMS)


def test_empty_and_non_list_inputs():
    assert seal_items([]) == []
    assert reveal_items([]) == []
    assert reveal_items(None) == []


def test_non_dict_elements_survive_reveal(keyed):
    assert reveal_items(["raw-string"]) == ["raw-string"]


def test_meta_helpers_only_touch_delivered_items(keyed):
    meta = {"service_id": "waec", "token": "elec-token", "delivered_items": ITEMS}
    sealed = seal_meta(meta)
    assert sealed["token"] == "elec-token" and sealed["service_id"] == "waec"
    assert "9999999999999999" not in repr(sealed)
    assert meta["delivered_items"] is ITEMS  # input untouched
    assert reveal_meta(sealed)["delivered_items"] == ITEMS
    assert unseal_meta(sealed)["delivered_items"] == ITEMS


def test_meta_helpers_tolerate_missing_or_none(keyed):
    assert seal_meta(None) == {}
    assert reveal_meta(None) == {}
    assert seal_meta({"a": 1}) == {"a": 1}
    assert reveal_meta({"a": 1}) == {"a": 1}
