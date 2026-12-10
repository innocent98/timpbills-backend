"""AML Task 6a: facts rows for transactions created before the facts table.

Dry run writes nothing; --apply writes one row per missing transaction; a rerun
is a no-op; the output is counts only (no names, account numbers or ids)."""

import uuid
from decimal import Decimal

from app.db.models._enums import (
    BookDirection,
    BookPurpose,
    BookStatus,
    TransactionStatus,
    TransactionType,
)
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.user import User
from app.services import transaction_facts_service as facts
from scripts import backfill_transaction_facts as bf

ACCT = "".join(str(n) for n in (2, 0, 1, 9, 2, 8, 3, 7, 4, 6))


def _user(db, name="Back Fill") -> User:
    u = User(
        id=uuid.uuid4(),
        email=f"b-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name=name,
        password_hash="x",
    )
    db.add(u)
    db.commit()
    return u


def _tx(db, user, tx_type, meta=None, ref=None) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        reference=ref or f"TMP-BF-{uuid.uuid4().hex[:8]}",
        type=tx_type,
        status=TransactionStatus.success,
        amount=Decimal("100.00"),
        meta=meta or {},
    )
    db.add(tx)
    db.commit()
    return tx


def _seed(db):
    a, b = _user(db, "Ada Obi"), _user(db, "Bola Ade")
    bank = _tx(
        db,
        a,
        TransactionType.bank_transfer,
        {"account_number": ACCT, "account_name": "CHI EZE", "bank_code": "058"},
    )
    sent = _tx(db, a, TransactionType.p2p_sent, {"recipient_name": "Bola Ade"})
    got = _tx(
        db,
        b,
        TransactionType.p2p_received,
        {"sender_name": "Ada Obi", "counterparty_reference": sent.reference},
    )
    db.add(
        AnchorBookTransfer(
            id=uuid.uuid4(),
            user_id=a.id,
            counterparty_user_id=b.id,
            transaction_id=sent.id,
            direction=BookDirection.transfer,
            purpose=BookPurpose.p2p,
            status=BookStatus.completed,
            amount_kobo=10000,
            base_reference=f"bk-{uuid.uuid4().hex[:8]}",
            last_attempt=1,
        )
    )
    inbound = _tx(
        db,
        a,
        TransactionType.wallet_funding,
        {"sender_name": "Dayo K", "sender_account_masked": "****" + ACCT[-4:]},
    )
    bill = _tx(db, a, TransactionType.airtime, {"phone": "+2348030000000"})
    db.commit()
    return {
        "a": a,
        "b": b,
        "bank": bank,
        "sent": sent,
        "got": got,
        "inbound": inbound,
        "bill": bill,
    }


def _fact(db, tx):
    return db.query(TransactionFact).filter_by(transaction_id=tx.id).one()


def test_backfill_dry_run_changes_nothing(db_session):
    _seed(db_session)
    c = bf.run(db_session, apply=False)
    assert c["missing"] == 5
    assert c["would_write"] == 5
    assert db_session.query(TransactionFact).count() == 0


def test_backfill_apply_writes_each_missing_row_once(db_session):
    s = _seed(db_session)
    c = bf.run(db_session, apply=True)
    assert c["written"] == 5 and c["failed"] == 0
    db_session.expire_all()
    f = _fact(db_session, s["bank"])
    assert (f.direction, f.counterparty_key, f.source) == ("out", facts.bank_key(ACCT), "backfill")
    assert _fact(db_session, s["sent"]).counterparty_key == f"user:{s['b'].id}"
    assert _fact(db_session, s["got"]).counterparty_key == f"user:{s['a'].id}"
    fi = _fact(db_session, s["inbound"])
    assert (fi.direction, fi.counterparty_key, fi.counterparty_mask) == (
        "in",
        None,
        "****" + ACCT[-4:],
    )
    fb = _fact(db_session, s["bill"])
    assert (fb.direction, fb.counterparty_key, fb.device_id) == ("out", None, None)
    assert fb.created_at is not None
    again = bf.run(db_session, apply=True)
    assert again["missing"] == 0 and again["written"] == 0
    assert db_session.query(TransactionFact).count() == 5


def test_backfill_skips_rows_that_already_have_facts(db_session):
    a = _user(db_session)
    from app.services.transaction_service import TransactionService

    TransactionService(db=db_session).create(
        user_id=a.id, type=TransactionType.airtime, amount=Decimal("1.00")
    )
    _tx(db_session, a, TransactionType.data)
    c = bf.run(db_session, apply=True)
    assert c["missing"] == 1 and c["written"] == 1


def test_backfill_counts_only_no_pii_in_output(db_session, capsys):
    s = _seed(db_session)
    assert bf.main(["--apply"], db=db_session) == 0
    out = capsys.readouterr().out
    for secret in (
        ACCT,
        ACCT[-4:],
        "CHI EZE",
        "Ada Obi",
        "Bola Ade",
        "Dayo K",
        str(s["a"].id),
        s["bank"].reference,
    ):
        assert secret not in out
    assert "written: 5" in out


def test_backfill_small_batches_cover_everything(db_session):
    _seed(db_session)
    c = bf.run(db_session, apply=True, batch=2)
    assert c["written"] == 5
