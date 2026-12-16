"""Capture of the merchant QR and paying a business (Task B8).

Runs the real ``app.main.app`` in this process through Starlette's
``TestClient``, like the KYB and account captures (the fake Anchor clients
keep their state per process in development). Writes ``merchant/NN-name.json``.

Not from the API, and labelled so in the README:
* the business reaching ``active``: the same steps as ``capture_account.py``
  (compliance approval stand in, the fake approves, the sweep step opens the
  account);
* the payer's PIN token: minted in process with the same function the PIN
  endpoint uses (the captured PIN flow is elsewhere); token values are never
  written to a capture;
* the switches and limits (``business_qr_enabled``, the receive limit, a
  frozen account) are set in the database between calls, as an admin would;
* ``recipient_ref`` (a signed JWT) is written as ``PLACEHOLDER_RECIPIENT_REF``;
  the script uses the real value between calls;
* the "pending then settled" case: the fake business client is told to answer
  PENDING, then settled, then the sweep step runs (what Celery runs each minute).

    python docs/fe-integration-captures/business/capture_merchant.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import capture_account as acct  # noqa: E402
import capture_kyb as kyb  # noqa: E402
import capture_onboarding as base  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.security import create_access_token  # noqa: E402
from app.db.models._enums import WalletProvider  # noqa: E402
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus  # noqa: E402
from app.db.models.app_setting import AppSetting  # noqa: E402
from app.db.models.business_account import BusinessAccount  # noqa: E402
from app.db.models.business_payment import BusinessPayment  # noqa: E402
from app.db.models.user import KycLevel, User  # noqa: E402
from app.db.models.wallet import Wallet  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.integrations.anchor.factory import get_fake_anchor  # noqa: E402
from app.integrations.anchor.fake_business import get_fake_business_anchor  # noqa: E402
from app.main import app  # noqa: E402
from app.services.business_account_service import account_for  # noqa: E402
from app.services.pin_service import PIN_TOKEN_TTL  # noqa: E402

OUT = Path(__file__).parent / "merchant"
# A signed JWT: never written (secret scanners flag it, and it means nothing
# outside the run). Same placeholder as the phase 5 P2P captures.
REF_PLACEHOLDER = "PLACEHOLDER_RECIPIENT_REF"


def _scrub(node):
    if isinstance(node, dict):
        return {
            k: (REF_PLACEHOLDER if k == "recipient_ref" else _scrub(v)) for k, v in node.items()
        }
    if isinstance(node, list):
        return [_scrub(v) for v in node]
    return node


_CLIENT: TestClient | None = None
_REDACT = ("authorization", "x-pin-token")


class Caller:
    """One user: bearer token, optional PIN token, numbered capture files."""

    n = 0  # shared numbering across callers, so files sort in run order

    def __init__(self, user_id: str, *, pin: bool = False) -> None:
        self.headers = {"Authorization": f"Bearer {create_access_token(subject=user_id)}"}
        if pin:
            self.headers["X-Pin-Token"] = create_access_token(
                subject=user_id, extra={"scope": "money-ops"}, expires_in=PIN_TOKEN_TTL
            )

    def call(self, name: str, method: str, path: str, *, json_body=None, key: str | None = None):
        assert _CLIENT is not None
        Caller.n += 1
        headers = dict(self.headers)
        if key:
            headers["Idempotency-Key"] = key
        r = _CLIENT.request(method, path, json=json_body, headers=headers)
        request: dict = {
            "method": method,
            "path": "/api/v1" + path,
            "headers": {
                k: ("<placeholder>" if k.lower() in _REDACT else v) for k, v in headers.items()
            },
        }
        if json_body is not None:
            request["json"] = _scrub(json_body)
        body = r.json()
        body.pop("request_id", None)
        record = {"request": request, "response": {"status": r.status_code, "body": _scrub(body)}}
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / f"{Caller.n:02d}-{name}.json").write_text(json.dumps(record, indent=2) + "\n")
        print(f"{Caller.n:02d} {name}: {r.status_code}")
        return body


def _setting(key: str, value: str) -> None:
    db = SessionLocal()
    db.merge(AppSetting(key=key, value=value))
    db.commit()
    db.close()


def _anchor_ready(user_id: str, dep: str, balance: str | None = None) -> None:
    """An active Anchor account (the owner's from the KYB capture has none yet)."""
    db = SessionLocal()
    a = db.query(AnchorAccount).filter(AnchorAccount.user_id == uuid.UUID(user_id)).one()
    a.status = AnchorAccountStatus.active
    a.deposit_account_id = dep
    a.account_number = f"55{uuid.uuid4().int % 10**8:08d}"
    if balance is not None:
        w = db.query(Wallet).filter(Wallet.user_id == uuid.UUID(user_id)).one()
        w.balance = Decimal(balance)
        w.balance_cap = Decimal("300000.00")
    db.commit()
    db.close()


def _payer() -> str:
    db = SessionLocal()
    u = User(
        email=f"capture_payer_{uuid.uuid4().hex[:6]}@example.com",
        phone=f"+2348{uuid.uuid4().int % 10**9:09d}",
        full_name="Bola Payer",
        password_hash="x",
        pin_hash="x",
        email_verified=True,
        is_phone_verified=True,
        kyc_level=KycLevel.tier_2,
    )
    db.add(u)
    db.flush()
    db.add(Wallet(user_id=u.id, provider=WalletProvider.anchor))
    db.add(AnchorAccount(user_id=u.id, first_name="Bola", last_name="Payer"))
    db.commit()
    uid = str(u.id)
    db.close()
    return uid


def _account_status(business_id: str, status: str) -> None:
    db = SessionLocal()
    a = account_for(db, uuid.UUID(business_id))
    db.get(BusinessAccount, a.id).status = status
    db.commit()
    db.close()


def _sweep_payments() -> dict:
    from app.workers.tasks.business_tasks import sweep_payments

    db = SessionLocal()
    try:
        db.query(BusinessPayment).update({BusinessPayment.next_attempt_at: None})
        db.commit()
        return asyncio.run(sweep_payments(db))
    finally:
        db.close()


def _key() -> str:
    return str(uuid.uuid4())


def main() -> None:
    global _CLIENT
    settings.ANCHOR_ENABLED = True  # this process only: the fake money client
    base._flag("true")
    _setting("business_qr_enabled", "true")
    _setting("anchor_rollout", "public")
    with TestClient(app, base_url="http://test/api/v1") as client:
        _CLIENT = client
        kyb._CLIENT = client
        _run()
    _setting("business_qr_enabled", "false")
    base._flag("false")


def _run() -> None:
    # The business, through to active with its account (see capture_account.py).
    bvn = kyb._placeholder_bvn()
    owner_id = kyb._owner(bvn)
    bid = kyb._submitted(kyb.Recorder(create_access_token(subject=owner_id)), "approved", bvn)
    kyb._approve(bid)
    assert acct._open_due() >= 1
    _anchor_ready(owner_id, f"dep-capture-owner-{uuid.uuid4().hex[:6]}")

    payer_id = _payer()
    payer_dep = f"dep-capture-payer-{uuid.uuid4().hex[:6]}"
    _anchor_ready(payer_id, payer_dep, balance="50000.00")
    get_fake_anchor().set_balance(payer_dep, 5_000_000)

    owner = Caller(owner_id)
    payer = Caller(payer_id, pin=True)

    # The owner's code, and a reset.
    old = owner.call("merchant-code", "GET", "/transfers/scan/merchant-code")["data"]["code"]
    code = owner.call("merchant-code-reset", "POST", "/transfers/scan/merchant-code/reset")["data"][
        "code"
    ]

    # A payer scans and pays.
    ref = payer.call(
        "resolve-merchant", "POST", "/transfers/scan/resolve", json_body={"code": code}
    )["data"]["recipient_ref"]
    payer.call(
        "pay-merchant",
        "POST",
        "/transfers/p2p",
        json_body={"recipient_ref": ref, "amount": "1500.00", "narration": "Two bags of rice"},
        key=_key(),
    )
    owner.call("business-account-after-payment", "GET", f"/businesses/{bid}/account")

    # A request QR for a set amount, paid once.
    req = owner.call(
        "merchant-request-create",
        "POST",
        "/transfers/scan/request-code",
        json_body={"amount": "700.00", "merchant": True},
    )["data"]
    rref = payer.call(
        "resolve-merchant-request",
        "POST",
        "/transfers/scan/resolve",
        json_body={"code": req["code"]},
    )["data"]["recipient_ref"]
    payer.call(
        "pay-merchant-request",
        "POST",
        "/transfers/p2p",
        json_body={"recipient_ref": rref, "amount": "700.00"},
        key=_key(),
    )
    owner.call("merchant-request-paid", "GET", f"/transfers/scan/requests/{req['id']}")
    payer.call(
        "pay-merchant-request-again-409",
        "POST",
        "/transfers/p2p",
        json_body={"recipient_ref": rref, "amount": "700.00"},
        key=_key(),
    )

    # Pending at Anchor, then settled; the same key replayed shows the new status.
    get_fake_business_anchor().hold_next_transfer()
    pending_key = _key()
    body = {"recipient_ref": ref, "amount": "200.00"}
    payer.call("pay-merchant-pending", "POST", "/transfers/p2p", json_body=body, key=pending_key)
    db = SessionLocal()
    row = db.query(BusinessPayment).filter(BusinessPayment.status == "submitted").one()
    reference = row.reference
    db.close()
    get_fake_business_anchor().settle_transfer(reference)
    assert _sweep_payments() == {"completed": 1}
    payer.call(
        "pay-merchant-pending-replayed-after-settle",
        "POST",
        "/transfers/p2p",
        json_body=body,
        key=pending_key,
    )

    # Errors.
    payer.call(
        "resolve-old-code-after-reset-400",
        "POST",
        "/transfers/scan/resolve",
        json_body={"code": old},
    )
    _setting("business_daily_receive_limit", "2500")
    ref2 = payer.call(
        "resolve-merchant-again", "POST", "/transfers/scan/resolve", json_body={"code": code}
    )["data"]["recipient_ref"]
    payer.call(
        "pay-over-business-receive-limit-422",
        "POST",
        "/transfers/p2p",
        json_body={"recipient_ref": ref2, "amount": "500.00"},
        key=_key(),
    )
    _setting("business_daily_receive_limit", "10000000")
    _account_status(bid, "frozen")
    payer.call(
        "resolve-frozen-account-400", "POST", "/transfers/scan/resolve", json_body={"code": code}
    )
    payer.call(
        "pay-frozen-account-404",
        "POST",
        "/transfers/p2p",
        json_body={"recipient_ref": ref2, "amount": "100.00"},
        key=_key(),
    )
    _account_status(bid, "active")
    payer.call("payer-has-no-business-404", "GET", "/transfers/scan/merchant-code")
    _setting("business_qr_enabled", "false")
    owner.call("merchant-code-switched-off-403", "GET", "/transfers/scan/merchant-code")
    payer.call(
        "resolve-switched-off-400", "POST", "/transfers/scan/resolve", json_body={"code": code}
    )


if __name__ == "__main__":
    main()
