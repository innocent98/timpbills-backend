"""Capture of what the app sees while Anchor runs KYB (Task B4).

Admin review (Task B5) is not built yet, so this script stands in for it: it
sets ``in_review`` and calls ``BusinessKybService.send_to_anchor`` itself.
The fake Anchor business client keeps its state per process in dev, so the
app runs **in this process**: the real ``app.main.app`` through Starlette's
``TestClient`` (every middleware and route, the scratch Postgres from
``DATABASE_URL``), not uvicorn. Everything the app does goes through its HTTP
API. Writes ``kyb/NN-name.json``.

    python docs/fe-integration-captures/business/capture_kyb.py
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import capture_onboarding as base  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.pii_crypto import blind_index, encrypt_pii  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.db.models._enums import WalletProvider  # noqa: E402
from app.db.models.anchor_account import AnchorAccount  # noqa: E402
from app.db.models.business import Business  # noqa: E402
from app.db.models.user import KycLevel, User  # noqa: E402
from app.db.models.wallet import Wallet  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.integrations.anchor.business import select_anchor_business_client  # noqa: E402
from app.main import app  # noqa: E402
from app.services.business_kyb import BusinessKybService  # noqa: E402

base.OUT = Path(__file__).parent / "kyb"


# One client for the whole run: one event loop, so the app's async Redis
# clients (token revocation) stay on the loop they were made on.
_CLIENT: TestClient | None = None


class _Authed:
    """The shared in-process client, with one user's bearer token."""

    def __init__(self, token: str) -> None:
        self._headers = {"Authorization": f"Bearer {token}"}

    def request(self, method: str, path: str, **kw):  # noqa: ANN201
        assert _CLIENT is not None
        return _CLIENT.request(method, path, headers=self._headers, **kw)

    def post(self, path: str, **kw):  # noqa: ANN201
        return self.request("POST", path, **kw)


class Recorder(base.Recorder):
    """The onboarding recorder, on the in-process app."""

    def __init__(self, token: str) -> None:
        super().__init__(token)
        self.c = _Authed(token)  # type: ignore[assignment]


FILES = (
    "CERTIFICATE_OF_INCORPORATION",
    "FORM_CAC_2",
    "FORM_CAC_3",
    "FORM_CAC_7",
    "MEMORANDUM_OF_ASSOCIATION",
    "PROOF_OF_ADDRESS",
)


def _placeholder_bvn() -> str:
    """A fake BVN per run (222 then zeros: never a real one)."""
    return f"2220000{uuid.uuid4().int % 10**4:04d}"


def _owner(bvn: str) -> str:
    db = SessionLocal()
    u = User(
        email=f"capture_kyb_{uuid.uuid4().hex[:6]}@example.com",
        phone=f"+2348{uuid.uuid4().int % 10**9:09d}",
        full_name="Adaeze Verified",
        password_hash="x",
        pin_hash="x",
        email_verified=True,
        is_phone_verified=True,
        kyc_level=KycLevel.tier_2,
        date_of_birth=date(1988, 3, 4),
    )
    u.bvn_ciphertext, u.bvn_bidx = encrypt_pii(bvn), blind_index(bvn)
    db.add(u)
    db.flush()
    db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor))
    db.add(AnchorAccount(user_id=u.id, first_name="Adaeze", last_name="Verified"))
    db.commit()
    return str(u.id)


def _approve(business_id: str) -> None:
    """Stands in for Task B5: claim (in_review), then compliance approves."""
    db = SessionLocal()
    try:
        db.get(Business, uuid.UUID(business_id)).status = "in_review"
        db.commit()
        kyb = BusinessKybService(db, select_anchor_business_client(db))
        asyncio.run(kyb.send_to_anchor(uuid.UUID(business_id)))
    finally:
        db.close()


def _submitted(rec: Recorder, outcome: str, bvn: str) -> str:
    """Create, complete and submit a business without recording each step
    (the onboarding captures have those)."""
    body = base._business(description=f"Sells household goods in Ikeja [kyb:{outcome}]")
    r = rec.c.post("/businesses", json=body)
    bid = r.json()["data"]["business"]["id"]
    rec.c.post(
        f"/businesses/{bid}/officers",
        json=base._officer(bvn, is_self=True, is_owner=True, percentage_owned="100"),
    )
    for doc_type in FILES:
        rec.c.post(
            f"/businesses/{bid}/documents",
            data={"doc_type": doc_type},
            files={"file": (f"{doc_type.lower()}.pdf", base.PDF, "application/pdf")},
        )
    rec.c.post(
        f"/businesses/{bid}/documents", data={"doc_type": "RC_NUMBER", "text_value": "RC1234567"}
    )
    rec.c.post(f"/businesses/{bid}/documents", data={"doc_type": "TIN", "text_value": "12345678"})
    r = rec.c.post(f"/businesses/{bid}/submit")
    assert r.status_code == 200, r.text
    return bid


def main() -> None:
    global _CLIENT
    base._flag("true")
    with TestClient(app, base_url="http://test/api/v1") as client:
        _CLIENT = client
        _run()


def _run() -> None:
    # Anchor asks for a document again, the owner uploads it, KYB completes.
    bvn = _placeholder_bvn()
    owner = Recorder(create_access_token(subject=_owner(bvn)))
    bid = _submitted(owner, "awaiting_documents", bvn)
    owner.call("submitted", "GET", "/businesses/me")
    _approve(bid)
    owner.call("awaiting-documents-view", "GET", "/businesses/me")
    owner.call(
        "awaiting-upload-other-type-422",
        "POST",
        f"/businesses/{bid}/documents",
        data={"doc_type": "FORM_CAC_2"},
        files={"file": ("form_cac_2.pdf", base.PDF, "application/pdf")},
    )
    owner.call(
        "awaiting-upload-requested",
        "POST",
        f"/businesses/{bid}/documents",
        data={"doc_type": "PROOF_OF_ADDRESS"},
        files={"file": ("proof_of_address_v2.pdf", base.PDF, "application/pdf")},
    )
    owner.call("verified-view", "GET", "/businesses/me")

    # Anchor asks for details to be entered again: back to the owner.
    bvn2 = _placeholder_bvn()
    owner2 = Recorder(create_access_token(subject=_owner(bvn2)))
    owner2.n = 50
    bid2 = _submitted(owner2, "reenter_information", bvn2)
    _approve(bid2)
    owner2.call("reenter-information-view", "GET", "/businesses/me")

    # Anchor refuses: compliance decides; the owner sees it as in review.
    bvn3 = _placeholder_bvn()
    owner3 = Recorder(create_access_token(subject=_owner(bvn3)))
    owner3.n = 60
    bid3 = _submitted(owner3, "rejected", bvn3)
    _approve(bid3)
    owner3.call("rejected-by-partner-view", "GET", "/businesses/me")


if __name__ == "__main__":
    main()
