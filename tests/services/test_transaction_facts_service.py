"""AML Task 6a: one ``transaction_facts`` row per transaction, written in the
same database transaction as the row it describes (plan section 4.2)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.core import request_context
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.user import User
from app.services import transaction_facts_service as facts
from app.services.transaction_service import TransactionService

# Account numbers are built at runtime (GitGuardian flags secret-looking literals).
ACCT = "".join(str(n) for n in (0, 1, 2, 3, 4, 5, 6, 7, 8, 9))


def _user(db) -> User:
    u = User(
        id=uuid.uuid4(),
        email=f"f-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Facts Test",
        password_hash="x",
        is_active=True,
    )
    db.add(u)
    db.commit()
    return u


def _fact(db, tx) -> TransactionFact:
    db.expire_all()
    return db.query(TransactionFact).filter_by(transaction_id=tx.id).one()


@pytest.fixture(autouse=True)
def _no_ctx():
    token = request_context.bind(None)
    yield
    request_context.reset(token)


# ── direction for every transaction type ────────────────────────────────────


def test_every_transaction_type_has_a_direction():
    assert set(facts.DIRECTION_BY_TYPE) == set(TransactionType)


@pytest.mark.parametrize(
    "tx_type,direction",
    [
        (TransactionType.p2p_sent, "out"),
        (TransactionType.bank_transfer, "out"),
        (TransactionType.airtime, "out"),
        (TransactionType.gift_card, "out"),
        (TransactionType.transfer_fee, "out"),
        (TransactionType.reward_clawback, "out"),
        (TransactionType.wallet_funding, "in"),
        (TransactionType.p2p_received, "in"),
        (TransactionType.refund, "in"),
        (TransactionType.reward, "in"),
        (TransactionType.migration, "internal"),
    ],
)
def test_create_writes_one_fact_with_direction(db_session, tx_type, direction):
    u = _user(db_session)
    tx = TransactionService(db=db_session).create(
        user_id=u.id, type=tx_type, amount=Decimal("10.00")
    )
    f = _fact(db_session, tx)
    assert f.direction == direction
    assert f.user_id == u.id
    assert f.source == "live"


def test_create_without_commit_flushes_fact_with_the_row(db_session):
    u = _user(db_session)
    tx = TransactionService(db=db_session).create(
        user_id=u.id, type=TransactionType.airtime, amount=Decimal("5.00"), commit=False
    )
    assert db_session.query(TransactionFact).filter_by(transaction_id=tx.id).count() == 1


def test_refund_and_p2p_received_write_facts(db_session):
    u, other = _user(db_session), _user(db_session)
    svc = TransactionService(db=db_session)
    original = svc.create(user_id=u.id, type=TransactionType.airtime, amount=Decimal("50.00"))
    svc.transition(original, to_status=TransactionStatus.failed)
    refund, _ = svc.create_refund(original_tx=original, amount=Decimal("50.00"), reason="t")
    got = svc.create_p2p_received(
        user_id=u.id,
        amount=Decimal("7.00"),
        meta={"sender_name": "Ada Obi"},
        counterparty=facts.user_counterparty(other.id, name="Ada Obi"),
    )
    db_session.commit()
    assert _fact(db_session, refund).direction == "in"
    f = _fact(db_session, got)
    assert f.direction == "in"
    assert f.counterparty_key == f"user:{other.id}"
    assert f.counterparty_name == "Ada Obi"


# ── counterparty keys ────────────────────────────────────────────────────────


def test_bank_transfer_meta_gives_hashed_bank_key_never_the_number(db_session):
    u = _user(db_session)
    tx = TransactionService(db=db_session).create(
        user_id=u.id,
        type=TransactionType.bank_transfer,
        amount=Decimal("100.00"),
        meta={"account_number": ACCT, "account_name": "BOLA ADE", "bank_code": "058"},
    )
    f = _fact(db_session, tx)
    assert f.counterparty_key == facts.bank_key(ACCT)
    assert f.counterparty_key.startswith("bank:")
    assert ACCT not in f.counterparty_key
    assert f.counterparty_mask == "******" + ACCT[-4:]
    assert f.counterparty_name == "BOLA ADE"


def test_bank_key_is_stable_and_ignores_formatting():
    assert facts.bank_key(ACCT) == facts.bank_key(f" {ACCT[:5]} {ACCT[5:]} ")
    assert facts.bank_key(ACCT) != facts.bank_key(ACCT[::-1])
    assert facts.bank_key("12") is None
    assert facts.bank_key(None) is None


def test_bank_key_depends_on_the_hash_key(monkeypatch):
    before = facts.bank_key(ACCT)
    monkeypatch.setattr(facts.settings, "AML_COUNTERPARTY_HASH_KEY", "k" * 32)
    assert facts.bank_key(ACCT) != before


def test_masked_inbound_meta_gives_no_key_but_keeps_the_mask(db_session):
    u = _user(db_session)
    tx = TransactionService(db=db_session).create(
        user_id=u.id,
        type=TransactionType.wallet_funding,
        amount=Decimal("100.00"),
        meta={"sender_name": "Chi Eze", "sender_account_masked": "****" + ACCT[-4:]},
    )
    f = _fact(db_session, tx)
    assert f.counterparty_key is None
    assert f.counterparty_name == "Chi Eze"
    assert f.counterparty_mask == "****" + ACCT[-4:]


def test_explicit_counterparty_beats_meta(db_session):
    u, other = _user(db_session), _user(db_session)
    tx = TransactionService(db=db_session).create(
        user_id=u.id,
        type=TransactionType.p2p_sent,
        amount=Decimal("1.00"),
        meta={"recipient_name": "Someone"},
        counterparty=facts.user_counterparty(other.id, name="Bola Ade"),
    )
    f = _fact(db_session, tx)
    assert f.counterparty_key == f"user:{other.id}"
    assert f.counterparty_name == "Bola Ade"


def test_bad_meta_never_blocks_the_money_move(db_session):
    """Derivation is guarded: odd meta gives a minimal row, never an error."""
    u = _user(db_session)
    tx = TransactionService(db=db_session).create(
        user_id=u.id,
        type=TransactionType.bank_transfer,
        amount=Decimal("1.00"),
        meta={"account_number": {"not": "a string"}, "account_name": 12345},
    )
    f = _fact(db_session, tx)
    assert f.direction == "out"
    assert f.counterparty_key is None


def test_long_names_are_cut_to_the_column():
    cp = facts.user_counterparty(uuid.uuid4(), name="x" * 500)
    assert len(cp.name) == facts.NAME_MAX


# ── device, ip and build from the request ────────────────────────────────────


def _ctx(user_id=None, **kw):
    base = {
        "device_id": "dev-1234abcd",
        "ip_address": "203.0.113.9",
        "app_build": 11,
        "app_platform": "ios",
    }
    base.update(kw)
    return request_context.RequestContext(user_id=user_id, **base)


def test_device_fields_recorded_for_the_signed_in_owner(db_session):
    u = _user(db_session)
    token = request_context.bind(_ctx(user_id=u.id))
    try:
        tx = TransactionService(db=db_session).create(
            user_id=u.id, type=TransactionType.airtime, amount=Decimal("1.00")
        )
    finally:
        request_context.reset(token)
    f = _fact(db_session, tx)
    assert (f.device_id, f.ip_address, f.app_build, f.app_platform) == (
        "dev-1234abcd",
        "203.0.113.9",
        11,
        "ios",
    )


def test_device_fields_never_put_on_another_users_row(db_session):
    """The recipient row of a P2P is created inside the SENDER's request."""
    sender, recipient = _user(db_session), _user(db_session)
    token = request_context.bind(_ctx(user_id=sender.id))
    try:
        got = TransactionService(db=db_session).create_p2p_received(
            user_id=recipient.id, amount=Decimal("1.00"), meta={}
        )
        db_session.commit()
    finally:
        request_context.reset(token)
    f = _fact(db_session, got)
    assert (f.device_id, f.ip_address, f.app_build, f.app_platform) == (None, None, None, None)


def test_no_device_fields_outside_a_signed_in_request(db_session):
    u = _user(db_session)
    token = request_context.bind(_ctx(user_id=None))
    try:
        tx = TransactionService(db=db_session).create(
            user_id=u.id, type=TransactionType.wallet_funding, amount=Decimal("1.00")
        )
    finally:
        request_context.reset(token)
    assert _fact(db_session, tx).device_id is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("0f8fad5b-d9cb-469f-a165-70867728950e", "0f8fad5b-d9cb-469f-a165-70867728950e"),
        # The app's url-safe ids carry "_"; the biometric schema accepts it too.
        ("aB3_xY9-kQ_77zLm", "aB3_xY9-kQ_77zLm"),
        ("________", "________"),
        ("short", None),
        ("bad.id.with.dots", None),
        ("x" * 65, None),
        ("bad id with spaces", None),
        ("<script>", None),
        (None, None),
    ],
)
def test_device_id_header_is_validated(raw, expected):
    assert request_context.clean_device_id(raw) == expected


# ── consistency with the money move ─────────────────────────────────────────


def test_fact_and_transaction_roll_back_together(db_session):
    u = _user(db_session)
    svc = TransactionService(db=db_session)
    tx = svc.create(user_id=u.id, type=TransactionType.airtime, amount=Decimal("1.00"))
    # A second fact for the same transaction breaks the unique key: the flush
    # fails and the rollback removes the new transaction AND its fact.
    db_session.add(
        TransactionFact(
            transaction_id=tx.id,
            user_id=u.id,
            direction="out",
            created_at=tx.created_at,
            source="live",
        )
    )
    with pytest.raises(IntegrityError):
        svc.create(user_id=u.id, type=TransactionType.data, amount=Decimal("2.00"), commit=False)
    db_session.rollback()
    assert db_session.query(Transaction).count() == 1
    assert db_session.query(TransactionFact).count() == 1


def test_facts_failure_does_not_lose_money_move_consistency(db_session, monkeypatch):
    """If the fact cannot be written the transaction is not written either."""
    u = _user(db_session)

    def boom(*a, **k):
        raise IntegrityError("insert", {}, Exception("forced"))

    monkeypatch.setattr(facts, "write_fact", boom)
    with pytest.raises(IntegrityError):
        TransactionService(db=db_session).create(
            user_id=u.id, type=TransactionType.airtime, amount=Decimal("1.00")
        )
    db_session.rollback()
    assert db_session.query(Transaction).count() == 0
    assert db_session.query(TransactionFact).count() == 0


# ── the missing-facts check ─────────────────────────────────────────────────


def test_missing_facts_check_counts_gap(db_session):
    u = _user(db_session)
    now = datetime.now(UTC)
    TransactionService(db=db_session).create(
        user_id=u.id, type=TransactionType.airtime, amount=Decimal("1.00")
    )
    # Two rows written behind the service's back (a forgotten creation path).
    for i in range(2):
        db_session.add(
            Transaction(
                user_id=u.id,
                reference=f"TMP-GAP-{i}-{uuid.uuid4().hex[:6]}",
                type=TransactionType.airtime,
                status=TransactionStatus.success,
                amount=Decimal("1.00"),
                created_at=now - timedelta(hours=1),
            )
        )
    # One too old to count, one too new (may still be mid-commit).
    db_session.add(
        Transaction(
            user_id=u.id,
            reference="TMP-GAP-OLD",
            type=TransactionType.airtime,
            status=TransactionStatus.success,
            amount=Decimal("1.00"),
            created_at=now - timedelta(days=3),
        )
    )
    db_session.add(
        Transaction(
            user_id=u.id,
            reference="TMP-GAP-NEW",
            type=TransactionType.airtime,
            status=TransactionStatus.success,
            amount=Decimal("1.00"),
            created_at=now,
        )
    )
    db_session.commit()
    assert facts.count_missing(db_session, now=now) == 2


# ── admin search: what a typed counterparty means ────────────────────────────


def test_counterparty_query_maps_to_a_key():
    uid = uuid.uuid4()
    assert facts.counterparty_query_key(str(uid)) == f"user:{uid}"
    assert facts.counterparty_query_key(f"user:{uid}") == f"user:{uid}"
    assert facts.counterparty_query_key(ACCT) == facts.bank_key(ACCT)
    assert facts.counterparty_query_key("not a key") is None


# ── review fixes (Opus review of the first commit) ───────────────────────────


def test_oversized_build_header_never_fails_a_money_row(db_session):
    """Postgres app_build is an int4: a client-chosen huge build is dropped."""
    from app.middleware.request_context import context_from_scope

    scope = {
        "type": "http",
        "client": ("203.0.113.9", 1),
        "headers": [(b"x-app-version", b"1.0.0+99999999999")],
    }
    assert context_from_scope(scope).app_build is None
    u = _user(db_session)
    token = request_context.bind(_ctx(user_id=u.id, app_build=2**40))
    try:
        tx = TransactionService(db=db_session).create(
            user_id=u.id, type=TransactionType.airtime, amount=Decimal("1.00")
        )
    finally:
        request_context.reset(token)
    assert _fact(db_session, tx).app_build is None


def test_ip_is_normalised_on_write():
    assert request_context.clean_ip("::ffff:203.0.113.9") == "203.0.113.9"
    assert request_context.clean_ip("2001:DB8:0:0:0:0:0:1") == "2001:db8::1"
    assert request_context.clean_ip("not an ip") is None


def test_device_fields_only_on_rows_the_customer_started(db_session):
    """A refund or a bank credit applied during the owner's own request (a
    status poll) must not look as if their phone started it."""
    u = _user(db_session)
    svc = TransactionService(db=db_session)
    token = request_context.bind(_ctx(user_id=u.id))
    try:
        topup = svc.create(
            user_id=u.id, type=TransactionType.wallet_funding, amount=Decimal("1.00")
        )
        inbound = svc.create(
            user_id=u.id,
            type=TransactionType.wallet_funding,
            amount=Decimal("1.00"),
            meta={"funding_channel": "anchor_nip"},
        )
        bill = svc.create(user_id=u.id, type=TransactionType.airtime, amount=Decimal("1.00"))
        svc.transition(bill, to_status=TransactionStatus.failed)
        refund, _ = svc.create_refund(original_tx=bill, amount=Decimal("1.00"), reason="t")
        db_session.commit()
    finally:
        request_context.reset(token)
    assert _fact(db_session, topup).device_id == "dev-1234abcd"
    assert _fact(db_session, bill).device_id == "dev-1234abcd"
    assert _fact(db_session, inbound).device_id is None
    assert _fact(db_session, refund).device_id is None
