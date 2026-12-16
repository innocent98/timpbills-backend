"""Data migration core: seal legacy plaintext items, idempotent and reversible."""
import base64
import os
import uuid
from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.services.delivered_items import reveal_meta
from app.services.delivered_items_backfill import backfill


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(
        settings, "ITEM_ENCRYPTION_KEYS", "k1:" + base64.b64encode(os.urandom(32)).decode()
    )
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")


def _tx(db, user, meta, type_=TransactionType.education):
    tx = Transaction(
        user_id=user.id,
        reference=f"ref-{uuid.uuid4().hex[:10]}",
        type=type_,
        status=TransactionStatus.success,
        amount=Decimal("100.00"),
        fee=Decimal("0.00"),
        meta=meta,
    )
    db.add(tx)
    db.flush()
    return tx


@pytest.fixture
def user(db_session):
    u = User(
        id=uuid.uuid4(), email=f"bf-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}", full_name="BF",
        password_hash="x", is_active=True,
    )
    db_session.add(u)
    db_session.flush()
    return u


def _meta(db, tx):
    db.expire_all()
    return db.get(Transaction, tx.id).meta


PLAIN = [{"kind": "pin", "value": "1234567890", "serial": "S1", "pin": None, "url": None}]


def test_seals_plaintext_rows_and_leaves_other_rows_alone(db_session, user, keyed):
    a = _tx(db_session, user, {"service_id": "waec", "delivered_items": [dict(i) for i in PLAIN]})
    b = _tx(db_session, user, {"service_id": "airtime", "network": "mtn"}, TransactionType.airtime)
    db_session.commit()
    counts = backfill(db_session.connection(), direction="seal")
    db_session.commit()
    assert counts["changed"] == 1
    assert "1234567890" not in repr(_meta(db_session, a))
    assert reveal_meta(_meta(db_session, a))["delivered_items"] == PLAIN
    assert _meta(db_session, a)["service_id"] == "waec"
    assert _meta(db_session, b) == {"service_id": "airtime", "network": "mtn"}


def test_second_run_changes_nothing(db_session, user, keyed):
    _tx(db_session, user, {"delivered_items": [dict(i) for i in PLAIN]})
    db_session.commit()
    backfill(db_session.connection(), direction="seal")
    again = backfill(db_session.connection(), direction="seal")
    assert again["changed"] == 0


def test_unseal_restores_exact_plaintext_and_is_idempotent(db_session, user, keyed):
    a = _tx(db_session, user, {"service_id": "waec", "delivered_items": [dict(i) for i in PLAIN]})
    db_session.commit()
    backfill(db_session.connection(), direction="seal")
    back = backfill(db_session.connection(), direction="unseal")
    assert back["changed"] == 1
    assert _meta(db_session, a) == {"service_id": "waec", "delivered_items": PLAIN}
    assert backfill(db_session.connection(), direction="unseal")["changed"] == 0


def test_batches_cover_every_row(db_session, user, keyed):
    txs = [_tx(db_session, user, {"delivered_items": [dict(i) for i in PLAIN]}) for _ in range(7)]
    db_session.commit()
    counts = backfill(db_session.connection(), direction="seal", batch_size=3)
    assert counts["changed"] == 7
    assert all("1234567890" not in repr(_meta(db_session, t)) for t in txs)


def test_weird_shapes_are_skipped_not_crashed(db_session, user, keyed):
    odd = [
        _tx(db_session, user, {"delivered_items": []}),
        _tx(db_session, user, {"delivered_items": None}),
        _tx(db_session, user, {"delivered_items": "oops"}),
        _tx(db_session, user, {"delivered_items": [{"kind": "pin"}, "str", 5]}),
    ]
    db_session.commit()
    before = [_meta(db_session, t) for t in odd]
    counts = backfill(db_session.connection(), direction="seal")
    assert counts["changed"] == 0
    assert [_meta(db_session, t) for t in odd] == before


def test_seal_without_key_outside_dev_raises_and_changes_nothing(db_session, user, monkeypatch):
    from app.core.item_keyring import ItemCryptoNotConfigured

    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    a = _tx(db_session, user, {"delivered_items": [dict(i) for i in PLAIN]})
    db_session.commit()
    with pytest.raises(ItemCryptoNotConfigured):
        backfill(db_session.connection(), direction="seal")
    assert _meta(db_session, a)["delivered_items"] == PLAIN


def test_seal_without_key_in_dev_is_a_noop(db_session, user, monkeypatch):
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    a = _tx(db_session, user, {"delivered_items": [dict(i) for i in PLAIN]})
    db_session.commit()
    assert backfill(db_session.connection(), direction="seal")["changed"] == 0
    assert _meta(db_session, a)["delivered_items"] == PLAIN


def test_unseal_with_undecryptable_item_aborts_without_writing(db_session, user, keyed):
    a = _tx(db_session, user, {"delivered_items": [dict(i) for i in PLAIN]})
    db_session.commit()
    backfill(db_session.connection(), direction="seal")
    row = db_session.get(Transaction, a.id)
    broken = dict(row.meta)
    broken["delivered_items"] = [{**broken["delivered_items"][0], "enc": "k1:" + "A" * 60}]
    row.meta = broken
    db_session.commit()
    with pytest.raises(RuntimeError, match="undecryptable"):
        backfill(db_session.connection(), direction="unseal")
    assert "enc" in _meta(db_session, a)["delivered_items"][0]
