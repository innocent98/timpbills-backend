"""Task B1: business tables, identity encryption, one open profile per owner.

Review Focus 4: an officer's BVN, NIN and ID number exist only as ciphertext,
a blind index and a last four, and nothing printable shows more than a mask.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.core.pii_crypto import blind_index, decrypt_pii
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_document import BusinessDocument
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models.business_officer import BusinessOfficer
from tests.business._factories import (
    PLACEHOLDER_BVN,
    PLACEHOLDER_ID_NUMBER,
    PLACEHOLDER_NIN,
    business_fields,
    make_business,
    make_officer,
    make_user,
)


def _raw_row(db, table: str, row_id) -> dict:
    row = (
        db.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": row_id.hex})
        .mappings()
        .one()
    )
    return dict(row.items())


def test_officer_bvn_only_ciphertext_bidx_last4(db_session):
    owner = make_user(db_session)
    biz = make_business(db_session, owner)
    officer = make_officer(db_session, biz, nin=PLACEHOLDER_NIN)

    raw = _raw_row(db_session, "business_officers", officer.id)
    stored = json.dumps({k: str(v) for k, v in raw.items()})
    for secret in (PLACEHOLDER_BVN, PLACEHOLDER_NIN, PLACEHOLDER_ID_NUMBER):
        assert secret not in stored, "a full identity number reached a column"

    assert decrypt_pii(raw["bvn_ciphertext"]) == PLACEHOLDER_BVN
    assert raw["bvn_bidx"] == blind_index(PLACEHOLDER_BVN)
    assert raw["bvn_last4"] == PLACEHOLDER_BVN[-4:]
    assert decrypt_pii(raw["id_number_ciphertext"]) == PLACEHOLDER_ID_NUMBER
    assert raw["id_number_last4"] == PLACEHOLDER_ID_NUMBER[-4:]
    assert decrypt_pii(raw["nin_ciphertext"]) == PLACEHOLDER_NIN
    assert raw["nin_bidx"] == blind_index(PLACEHOLDER_NIN)
    assert raw["nin_last4"] == PLACEHOLDER_NIN[-4:]
    # No column is named for a plaintext number.
    cols = {c["name"] for c in inspect(db_session.bind).get_columns("business_officers")}
    assert not cols & {"bvn", "nin", "id_number"}


def test_officer_repr_and_audit_mask_ids(db_session):
    owner = make_user(db_session)
    biz = make_business(db_session, owner)
    officer = make_officer(db_session, biz, nin=PLACEHOLDER_NIN, is_owner=True)

    view = officer.audit_view()
    printable = repr(officer) + json.dumps(view)
    for secret in (PLACEHOLDER_BVN, PLACEHOLDER_NIN, PLACEHOLDER_ID_NUMBER):
        assert secret not in printable
    assert officer.bvn_ciphertext not in printable
    assert view["bvn"] == "****" + PLACEHOLDER_BVN[-4:]
    assert view["id_number"] == "****" + PLACEHOLDER_ID_NUMBER[-4:]
    assert view["nin"] == "****" + PLACEHOLDER_NIN[-4:]
    assert view["roles"] == ["director", "owner"]


def test_set_nin_none_clears_both_columns(db_session):
    owner = make_user(db_session)
    officer = make_officer(db_session, make_business(db_session, owner), nin=PLACEHOLDER_NIN)
    officer.set_nin(None)
    assert officer.nin_ciphertext is None and officer.nin_bidx is None
    assert officer.nin_last4 is None


def test_blank_identity_number_refused(db_session):
    officer = BusinessOfficer()
    with pytest.raises(ValueError):
        officer.set_bvn("   ")


def test_one_open_business_per_owner(db_session):
    owner = make_user(db_session)
    first = make_business(db_session, owner)
    db_session.add(Business(**business_fields(owner)))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # A closed (or rejected) profile frees the owner to start again (B3).
    first.status = "closed"
    db_session.commit()
    again = make_business(db_session, owner)
    assert again.status == "draft"
    assert again.risk_rating == "medium"
    assert again.merchant_epoch == 0


def test_business_status_check_refuses_unknown(db_session):
    owner = make_user(db_session)
    db_session.add(Business(**business_fields(owner, status="approved_ish")))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_anchor_customer_id_unique(db_session):
    a = make_business(db_session, make_user(db_session), anchor_customer_id="cust-1")
    assert a.anchor_customer_id == "cust-1"
    db_session.add(Business(**business_fields(make_user(db_session), anchor_customer_id="cust-1")))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_officer_needs_a_role_and_a_sane_share(db_session):
    biz = make_business(db_session, make_user(db_session))
    with pytest.raises(IntegrityError):
        make_officer(db_session, biz, is_director=False, is_owner=False)
    db_session.rollback()
    with pytest.raises(IntegrityError):
        make_officer(db_session, biz, is_owner=True, percentage_owned=Decimal("100.01"))
    db_session.rollback()


def _account(db, biz, **kw) -> BusinessAccount:
    acct = BusinessAccount(
        business_id=biz.id,
        anchor_deposit_account_id=kw.pop("anchor_id", "dep-1"),
        account_number_masked="******7890",
        **kw,
    )
    db.add(acct)
    db.commit()
    return acct


def test_business_account_balance_non_negative(db_session):
    biz = make_business(db_session, make_user(db_session))
    acct = _account(db_session, biz)
    assert acct.balance == Decimal("0.00") and acct.status == "active"
    acct.balance = Decimal("-0.01")
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_one_account_per_business(db_session):
    biz = make_business(db_session, make_user(db_session))
    _account(db_session, biz)
    with pytest.raises(IntegrityError):
        _account(db_session, biz, anchor_id="dep-2")
    db_session.rollback()


def test_ledger_is_receive_only(db_session):
    biz = make_business(db_session, make_user(db_session))
    acct = _account(db_session, biz)
    db_session.add(
        BusinessLedgerEntry(
            business_account_id=acct.id, direction="out", amount=Decimal("10"), source="merchant_qr"
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    db_session.add(
        BusinessLedgerEntry(business_account_id=acct.id, amount=Decimal("0"), source="merchant_qr")
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_document_file_or_text_and_size_cap(db_session):
    biz = make_business(db_session, make_user(db_session))
    db_session.add(
        BusinessDocument(
            business_id=biz.id, doc_type="RC_NUMBER", text_value="RC1", file_ciphertext=b"x"
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    db_session.add(
        BusinessDocument(
            business_id=biz.id,
            doc_type="TIN",
            file_ciphertext=b"x",
            size_bytes=10 * 1024 * 1024 + 1,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    doc = BusinessDocument(business_id=biz.id, doc_type="RC_NUMBER", text_value="RC0000001")
    db_session.add(doc)
    db_session.commit()
    assert doc.status == "missing"
    assert "RC0000001" not in repr(doc)
