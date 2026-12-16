"""Live capture of the business onboarding journey (Task B3) against a running app.

Run from the repo root with the app served by uvicorn on a scratch Postgres and
Redis, ``business_anchor_mode = fake``. Seeds two throwaway users straight into
the database (an eligible owner and a tier 1 user), mints their access tokens,
then calls the real HTTP API and writes one JSON file per step next to this
script. Tokens are never written. Every identity number is a placeholder.

    BASE_URL=http://127.0.0.1:8031 python docs/fe-integration-captures/business/capture_onboarding.py
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import date
from pathlib import Path

import httpx

from app.core.pii_crypto import blind_index, encrypt_pii
from app.core.security import create_access_token
from app.db.models._enums import WalletProvider
from app.db.models.anchor_account import AnchorAccount
from app.db.models.app_setting import AppSetting
from app.db.models.user import KycLevel, User
from app.db.models.wallet import Wallet
from app.db.session import SessionLocal

OUT = Path(__file__).parent / "onboarding"
BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8031") + "/api/v1"
OWNER_BVN = "22200000011"  # placeholder
DIRECTOR_BVN = "22200000022"  # placeholder
OWNER2_BVN = "22200000033"  # placeholder
PDF = b"%PDF-1.4\n% placeholder document for a capture\n"


def _seed() -> tuple[str, str]:
    db = SessionLocal()
    tag = uuid.uuid4().hex[:6]

    def user(tier: KycLevel, bvn: str | None) -> User:
        u = User(
            email=f"capture_{tag}_{tier.value}@example.com",
            phone=f"+2348{uuid.uuid4().int % 10**9:09d}",
            full_name="Adaeze Verified",
            password_hash="x",
            pin_hash="x",
            email_verified=True,
            is_phone_verified=True,
            kyc_level=tier,
            date_of_birth=date(1988, 3, 4),
        )
        if bvn:
            u.bvn_ciphertext, u.bvn_bidx = encrypt_pii(bvn), blind_index(bvn)
        db.add(u)
        db.flush()
        db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor))
        db.add(AnchorAccount(user_id=u.id, first_name="Adaeze", last_name="Verified"))
        return u

    owner = user(KycLevel.tier_2, OWNER_BVN)
    tier1 = user(KycLevel.tier_1, None)
    db.commit()
    return str(owner.id), str(tier1.id)


def _set_status(business_id: str, status: str) -> None:
    """Stands in for B4/B5 (KYB approval), which do not exist yet."""
    from app.db.models.business import Business

    db = SessionLocal()
    db.get(Business, uuid.UUID(business_id)).status = status
    db.commit()
    db.close()


def _flag(value: str) -> None:
    db = SessionLocal()
    db.merge(AppSetting(key="business_enabled", value=value))
    db.commit()
    db.close()


class Recorder:
    def __init__(self, token: str) -> None:
        self.c = httpx.Client(
            base_url=BASE, headers={"Authorization": f"Bearer {token}"}, timeout=30
        )
        self.n = 0

    def call(self, name: str, method: str, path: str, *, json_body=None, data=None, files=None):
        self.n += 1
        r = self.c.request(method, path, json=json_body, data=data, files=files)
        request: dict = {"method": method, "path": "/api/v1" + path}
        if json_body is not None:
            request["json"] = json_body
        if data is not None:
            request["form"] = data
        if files:
            request["files"] = {
                k: {"filename": v[0], "bytes": len(v[1]), "content_type": v[2]}
                for k, v in files.items()
            }
        body = r.json()
        body.pop("request_id", None)
        record = {"request": request, "response": {"status": r.status_code, "body": body}}
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / f"{self.n:02d}-{name}.json").write_text(json.dumps(record, indent=2) + "\n")
        print(f"{self.n:02d} {name}: {r.status_code}")
        return body


def _business(**kw) -> dict:
    addr = {"address_line1": "1 Placeholder Road", "city": "Ikeja", "state": "Lagos"}
    body = {
        "legal_name": "Placeholder Traders Ltd",
        "registration_type": "Private_Incorporated",
        "registration_number": "RC1234567",
        "date_of_registration": "2020-01-15",
        "industry": "commerce_physical_goods",
        "description": "Sells household goods in Ikeja",
        "email_general": "hello@placeholder.example",
        "email_support": "help@placeholder.example",
        "email_dispute": "disputes@placeholder.example",
        "phone": "08000000000",
        "registered_address": addr,
        "operating_address": addr,
        "expected_monthly_volume": "1m_to_10m",
    }
    body.update(kw)
    return body


def _officer(bvn: str, **kw) -> dict:
    body = {
        "is_director": True,
        "first_name": "Bola",
        "last_name": "Placeholder",
        "date_of_birth": "1985-07-09",
        "bvn": bvn,
        "id_type": "PASSPORT",
        "id_number": "A00000077",
    }
    body.update(kw)
    return body


def main() -> None:
    owner_id, tier1_id = _seed()
    owner = Recorder(create_access_token(subject=owner_id))
    tier1 = Recorder(create_access_token(subject=tier1_id))
    tier1.n = 100  # tier 1 files sort apart

    _flag("false")
    owner.call("me-flag-off", "GET", "/businesses/me")
    _flag("true")
    tier1.call("create-not-eligible", "POST", "/businesses", json_body=_business())
    owner.call(
        "create-registration-type-not-allowed",
        "POST",
        "/businesses",
        json_body=_business(registration_type="Gov"),
    )
    owner.call("me-none-yet", "GET", "/businesses/me")
    biz = owner.call("create", "POST", "/businesses", json_body=_business())["data"]["business"]
    bid = biz["id"]
    owner.call("create-again-exists", "POST", "/businesses", json_body=_business())
    owner.call("required-documents", "GET", f"/businesses/{bid}/required-documents")
    owner.call(
        "officer-self-wrong-bvn",
        "POST",
        f"/businesses/{bid}/officers",
        json_body=_officer(DIRECTOR_BVN, is_self=True, is_owner=True, percentage_owned="60"),
    )
    owner.call(
        "officer-bvn-malformed-422",
        "POST",
        f"/businesses/{bid}/officers",
        json_body=_officer("2220000001X"),
    )
    me = owner.call(
        "officer-add-self-owner",
        "POST",
        f"/businesses/{bid}/officers",
        json_body=_officer(OWNER_BVN, is_self=True, is_owner=True, percentage_owned="60"),
    )
    self_id = me["data"]["officer"]["id"]
    owner.call("officer-remove-self-refused", "DELETE", f"/businesses/{bid}/officers/{self_id}")
    d = owner.call(
        "officer-add-director",
        "POST",
        f"/businesses/{bid}/officers",
        json_body=_officer(DIRECTOR_BVN, nin="70000000099", title="Director"),
    )
    owner.call(
        "officer-add-duplicate",
        "POST",
        f"/businesses/{bid}/officers",
        json_body=_officer(DIRECTOR_BVN),
    )
    owner.call(
        "officer-update",
        "PATCH",
        f"/businesses/{bid}/officers/{d['data']['officer']['id']}",
        json_body={"title": "Managing Director", "email": "bola@placeholder.example"},
    )
    owner.call("submit-incomplete", "POST", f"/businesses/{bid}/submit")
    owner.call(
        "document-wrong-type-415",
        "POST",
        f"/businesses/{bid}/documents",
        data={"doc_type": "FORM_CAC_2"},
        files={"file": ("cac2.pdf", b"MZ\x90\x00 not a pdf", "application/pdf")},
    )
    owner.call(
        "document-not-needed-422",
        "POST",
        f"/businesses/{bid}/documents",
        data={"doc_type": "BANK_STATEMENT"},
        files={"file": ("x.pdf", PDF, "application/pdf")},
    )
    owner.call(
        "document-text-rc-number",
        "POST",
        f"/businesses/{bid}/documents",
        data={"doc_type": "RC_NUMBER", "text_value": "RC1234567"},
    )
    owner.call(
        "document-text-tin",
        "POST",
        f"/businesses/{bid}/documents",
        data={"doc_type": "TIN", "text_value": "12345678"},
    )
    first = True
    for doc_type in (
        "CERTIFICATE_OF_INCORPORATION",
        "FORM_CAC_2",
        "FORM_CAC_3",
        "FORM_CAC_7",
        "MEMORANDUM_OF_ASSOCIATION",
        "PROOF_OF_ADDRESS",
    ):
        name = "document-file-upload" if first else f"document-file-{doc_type.lower()}"
        owner.call(
            name,
            "POST",
            f"/businesses/{bid}/documents",
            data={"doc_type": doc_type},
            files={"file": (f"{doc_type.lower()}.pdf", PDF, "application/pdf")},
        )
        first = False
    owner.call(
        "document-too-large-413",
        "POST",
        f"/businesses/{bid}/documents",
        data={"doc_type": "PROOF_OF_ADDRESS"},
        files={"file": ("big.pdf", PDF + b"0" * (11 * 1024 * 1024), "application/pdf")},
    )
    owner.call(
        "document-replace",
        "POST",
        f"/businesses/{bid}/documents",
        data={"doc_type": "PROOF_OF_ADDRESS"},
        files={"file": ("proof_of_address_v2.pdf", PDF, "application/pdf")},
    )
    owner.call("required-documents-after-uploads", "GET", f"/businesses/{bid}/required-documents")
    owner.call("submit-ownership-incomplete", "POST", f"/businesses/{bid}/submit")
    second = owner.call(
        "officer-add-second-owner",
        "POST",
        f"/businesses/{bid}/officers",
        json_body=_officer(
            OWNER2_BVN,
            is_director=False,
            is_owner=True,
            percentage_owned="40",
            first_name="Chidi",
            last_name="Placeholder",
        ),
    )
    owner.call(
        "update-business",
        "PATCH",
        f"/businesses/{bid}",
        json_body={"trading_name": "Placeholder Mart"},
    )
    owner.call("me-ready", "GET", "/businesses/me")
    owner.call("submit", "POST", f"/businesses/{bid}/submit")
    owner.call(
        "update-after-submit-409",
        "PATCH",
        f"/businesses/{bid}",
        json_body={"trading_name": "Other"},
    )
    owner.call("other-business-id-404", "GET", f"/businesses/{uuid.uuid4()}/required-documents")

    # After verification (status set directly: B4/B5 not built yet).
    _set_status(bid, "active")
    second_id = second["data"]["officer"]["id"]
    owner.call(
        "active-remove-owner-change-incomplete",
        "DELETE",
        f"/businesses/{bid}/officers/{second_id}",
    )
    owner.call(
        "active-update-goes-under-review",
        "PATCH",
        f"/businesses/{bid}",
        json_body={"website": "https://placeholder.example"},
    )


if __name__ == "__main__":
    main()
