"""Capture of the business account (Task B7): before it opens, after, and errors.

Runs the real ``app.main.app`` in this process through Starlette's
``TestClient``, like the KYB and admin captures (the fake Anchor business
client keeps its state per process in development). Writes
``account/NN-name.json``.

Not from the API, and labelled so in the README:
* compliance's approval: the script calls ``BusinessKybService.send_to_anchor``
  (as ``capture_kyb.py`` does); the fake answers ``approved`` at once;
* the account opening: the script runs the business sweep step
  (``BusinessAccountService.open_due``), which is what the Celery beat runs
  every 15 minutes;
* the money in the "with balance" capture: recorded through the ledger
  ``credit`` the merchant QR payment (Task B8) will call. B8 is not built yet.

    python docs/fe-integration-captures/business/capture_account.py
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import capture_kyb as kyb  # noqa: E402
import capture_onboarding as base  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.security import create_access_token  # noqa: E402
from app.db.models._enums import TransactionStatus, TransactionType  # noqa: E402
from app.db.models.transaction import Transaction  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.integrations.anchor.business import select_anchor_business_client  # noqa: E402
from app.main import app  # noqa: E402
from app.services.business_account_service import (  # noqa: E402
    BusinessAccountService,
    account_for,
    credit,
)

base.OUT = Path(__file__).parent / "account"


def _open_due() -> int:
    """The sweep step the Celery beat runs every 15 minutes."""
    db = SessionLocal()
    try:
        return asyncio.run(BusinessAccountService(db, select_anchor_business_client(db)).open_due())
    finally:
        db.close()


def _receive(business_id: str, owner_id: str, amount: str) -> None:
    """Stands in for Task B8: a paying transaction, then the ledger credit."""
    db = SessionLocal()
    try:
        tx = Transaction(
            user_id=uuid.UUID(owner_id),
            reference=f"CAPTURE-{uuid.uuid4().hex[:12]}",
            type=TransactionType.p2p_sent,
            status=TransactionStatus.success,
            amount=Decimal(amount),
            meta={"source": "capture_b7_stand_in"},
        )
        db.add(tx)
        db.flush()
        account = account_for(db, uuid.UUID(business_id))
        assert account is not None
        credit(
            db,
            account_id=account.id,
            amount=Decimal(amount),
            source="merchant_qr",
            payer_user_id=None,
            payer_transaction_id=tx.id,
        )
        db.commit()
    finally:
        db.close()


def main() -> None:
    base._flag("true")
    with TestClient(app, base_url="http://test/api/v1") as client:
        kyb._CLIENT = client
        _run()
    base._flag("false")


def _run() -> None:
    bvn = kyb._placeholder_bvn()
    owner_id = kyb._owner(bvn)
    owner = kyb.Recorder(create_access_token(subject=owner_id))
    bid = kyb._submitted(owner, "approved", bvn)
    kyb._approve(bid)  # compliance approves; the fake Anchor approves at once

    owner.call("verified-view", "GET", "/businesses/me")
    owner.call("account-not-open-404", "GET", f"/businesses/{bid}/account")

    assert _open_due() >= 1
    owner.call("active-view", "GET", "/businesses/me")
    owner.call("account-open", "GET", f"/businesses/{bid}/account")

    _receive(bid, owner_id, "2500.00")
    owner.call("account-with-balance", "GET", f"/businesses/{bid}/account")

    stranger = kyb.Recorder(create_access_token(subject=kyb._owner(kyb._placeholder_bvn())))
    stranger.n = 20
    stranger.call("someone-elses-account-404", "GET", f"/businesses/{bid}/account")

    base._flag("false")
    owner.n = 30
    owner.call("switched-off-403", "GET", f"/businesses/{bid}/account")


if __name__ == "__main__":
    main()
