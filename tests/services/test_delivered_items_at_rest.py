"""Delivered items are encrypted in the stored ``tx.meta`` and readable through every view."""
import base64
import os

import pytest

from app.core.config import settings
from app.db.models.transaction import Transaction
from app.services.delivered_items import reveal_meta, seal_meta
from app.utils.masking import mask_tx_meta
from tests.services.test_gift_card_finalise import _setup, sent  # noqa: F401


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(
        settings, "ITEM_ENCRYPTION_KEYS", "k1:" + base64.b64encode(os.urandom(32)).decode()
    )
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")


def _raw_meta_text(db, tx) -> str:
    db.expire_all()
    return repr(db.get(Transaction, tx.id).meta)


def test_gift_card_codes_are_sealed_in_the_row(db_session, keyed, sent):  # noqa: F811
    _, tx, fin = _setup(db_session)
    assert fin.store_codes(
        tx, [{"code": "AMZN-SECRET-77", "pin": "4455", "claim_url": "https://c.example/z"}]
    )
    raw = _raw_meta_text(db_session, tx)
    for secret in ("AMZN-SECRET-77", "4455", "c.example"):
        assert secret not in raw
    stored = db_session.get(Transaction, tx.id).meta
    assert stored["codes_status"] == "delivered"
    assert reveal_meta(stored)["delivered_items"][0]["value"] == "AMZN-SECRET-77"


def test_admin_mask_gift_card_fully_masked_when_sealed(db_session, keyed, sent):  # noqa: F811
    _, tx, fin = _setup(db_session)
    fin.store_codes(tx, [{"code": "AMZN-SECRET-7788"}])
    masked = mask_tx_meta(db_session.get(Transaction, tx.id).meta)
    item = masked["delivered_items"][0]
    assert item["value"] == "****" and "enc" not in item
    assert "AMZN-SECRET" not in repr(masked)


def test_admin_mask_keeps_last_four_for_sealed_pin(keyed):
    sealed = seal_meta(
        {"delivered_items": [{"kind": "pin", "value": "3678251321392432", "serial": "WRN1"}]}
    )
    item = mask_tx_meta(sealed)["delivered_items"][0]
    assert item == {"kind": "pin", "value": "****2432", "serial": "WRN1"}


def test_first_write_still_wins_when_sealed(db_session, keyed, sent):  # noqa: F811
    _, tx, fin = _setup(db_session)
    fin.store_codes(tx, [{"code": "FIRST-1111"}])
    fin.store_codes(tx, [{"code": "SECOND-2222"}])
    items = reveal_meta(db_session.get(Transaction, tx.id).meta)["delivered_items"]
    assert [i["value"] for i in items] == ["FIRST-1111"]
