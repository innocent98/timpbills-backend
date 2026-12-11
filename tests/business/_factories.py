"""Builders for business customer rows (business plan, Tasks B1 onwards).

Placeholder identity numbers only: every BVN, NIN and ID number here is made
up and labelled as such.
"""

from __future__ import annotations

import base64
import uuid
from datetime import date
from decimal import Decimal

from app.core.config import settings
from app.db.models.business import Business
from app.db.models.business_officer import BusinessOfficer
from app.db.models.user import User

PLACEHOLDER_BVN = "22200000001"  # placeholder, not a real BVN
PLACEHOLDER_NIN = "70000000001"  # placeholder, not a real NIN
PLACEHOLDER_ID_NUMBER = "A00000001"  # placeholder passport number

_K1 = base64.b64encode(b"\x01" * 32).decode()
_BLIND = "b" * 40


def install_pii_keys(monkeypatch) -> None:
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", f"k1:{_K1}")
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", _BLIND)


def make_user(db, **kw) -> User:
    s = uuid.uuid4().hex[:8]
    u = User(
        email=f"biz_{s}@example.com",
        phone=f"+234803{s[:7]}",
        full_name="Ada Placeholder",
        password_hash="x",
        **kw,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def business_fields(owner: User, **kw) -> dict:
    base = {
        "owner_user_id": owner.id,
        "legal_name": "Placeholder Traders Ltd",
        "registration_type": "Private_Incorporated",
        "registration_number": "RC0000001",
        "date_of_registration": date(2020, 1, 15),
        "industry": "retail",
        "description": "Sells household goods",
        "email_general": "hello@placeholder.example",
        "email_support": "help@placeholder.example",
        "email_dispute": "disputes@placeholder.example",
        "phone": "+2348000000000",
        "registered_address": {"line1": "1 Placeholder Road", "state": "Lagos", "country": "NG"},
        "operating_address": {"line1": "1 Placeholder Road", "state": "Lagos", "country": "NG"},
        "expected_monthly_volume": "1m_to_10m",
    }
    base.update(kw)
    return base


def make_business(db, owner: User, **kw) -> Business:
    b = Business(**business_fields(owner, **kw))
    db.add(b)
    db.commit()
    db.refresh(b)
    return b


def make_officer(
    db, business: Business, *, bvn: str = PLACEHOLDER_BVN, nin: str | None = None, **kw
) -> BusinessOfficer:
    fields = {
        "business_id": business.id,
        "is_director": True,
        "is_owner": False,
        "first_name": "Ada",
        "last_name": "Placeholder",
        "date_of_birth": date(1990, 5, 1),
        "nationality": "NG",
    }
    fields.update(kw)
    o = BusinessOfficer(**fields)
    o.set_bvn(bvn)
    o.set_id_number("PASSPORT", PLACEHOLDER_ID_NUMBER)
    o.set_nin(nin)
    if o.is_owner and o.percentage_owned is None:
        o.percentage_owned = Decimal("100.00")
    db.add(o)
    db.commit()
    db.refresh(o)
    return o
