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


_ITEM_K1 = base64.b64encode(b"\x02" * 32).decode()


def install_pii_keys(monkeypatch) -> None:
    """PII keys for officer ids, and the item key ring that seals documents."""
    monkeypatch.setattr(settings, "ITEM_ENCRYPTION_KEYS", f"k1:{_ITEM_K1}")
    monkeypatch.setattr(settings, "ITEM_ACTIVE_KEY_ID", "k1")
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
        # A submit needs these (Anchor refuses an officer without them).
        "title": "CEO",
        "email": "officer@placeholder.example",
        "phone": "08000000000",
        "address": {"address_line1": "1 Placeholder Road", "city": "Ikeja", "state": "Lagos"},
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


OWNER_BVN = "22200000011"  # placeholder: the eligible owner's verified BVN
DIRECTOR_BVN = "22200000022"  # placeholder: another director
OWNER2_BVN = "22200000033"  # placeholder: a second owner


def make_eligible_owner(db, *, bvn: str = OWNER_BVN, **kw) -> User:
    """Tier 2, active, Anchor wallet, verified BVN (B1), verified names."""
    from app.core.pii_crypto import blind_index, encrypt_pii
    from app.db.models._enums import WalletProvider
    from app.db.models.anchor_account import AnchorAccount
    from app.db.models.user import KycLevel
    from app.db.models.wallet import Wallet

    fields = {
        "kyc_level": KycLevel.tier_2,
        "date_of_birth": date(1988, 3, 4),
        "email_verified": True,
        "is_phone_verified": True,
        "pin_hash": "x",
    }
    fields.update(kw)
    u = make_user(db, **fields)
    u.bvn_ciphertext = encrypt_pii(bvn)
    u.bvn_bidx = blind_index(bvn)
    db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor))
    db.add(AnchorAccount(user_id=u.id, first_name="Adaeze", last_name="Verified"))
    db.commit()
    db.refresh(u)
    return u


def business_payload(**kw) -> dict:
    addr = {"address_line1": "1 Placeholder Road", "city": "Ikeja", "state": "Lagos"}
    base = {
        "legal_name": "Placeholder Traders Ltd",
        "registration_type": "Private_Incorporated",
        "registration_number": "RC1234567",
        "date_of_registration": "2020-01-15",
        "industry": "commerce_physical_goods",
        "description": "Sells household goods",
        "email_general": "hello@placeholder.example",
        "email_support": "help@placeholder.example",
        "email_dispute": "disputes@placeholder.example",
        "phone": "08000000000",
        "registered_address": addr,
        "operating_address": addr,
        "expected_monthly_volume": "1m_to_10m",
    }
    base.update(kw)
    return base


def officer_payload(*, bvn: str, **kw) -> dict:
    base = {
        "is_director": True,
        "first_name": "Bola",
        "last_name": "Placeholder",
        "date_of_birth": "1985-07-09",
        "bvn": bvn,
        "id_type": "PASSPORT",
        "id_number": "A00000077",  # placeholder
        # Anchor refuses an officer without these (B10): a submit needs them.
        "title": "CEO",
        "email": "officer@placeholder.example",
        "phone": "08000000000",
        "address": {"address_line1": "1 Placeholder Road", "city": "Ikeja", "state": "Lagos"},
    }
    base.update(kw)
    return base
