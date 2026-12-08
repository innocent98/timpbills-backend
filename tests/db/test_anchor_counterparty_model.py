from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models.anchor_counterparty import AnchorCounterparty


def _cp(**kw):
    base = {
        "bank_code": "000014",
        "account_number": "0123456789",
        "account_name": "TEST NAME",
        "anchor_counterparty_id": f"cp_{uuid4().hex}",
    }
    base.update(kw)
    return AnchorCounterparty(**base)


def test_counterparty_unique_per_bank_and_number(db_session):
    db_session.add(_cp())
    db_session.commit()
    db_session.add(_cp(anchor_counterparty_id="other"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    # same number at another bank is a different counterparty
    db_session.add(_cp(bank_code="000023"))
    db_session.commit()
