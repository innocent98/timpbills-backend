"""Capture of the compliance review API (Task B5) and what the owner sees.

Runs the real ``app.main.app`` in this process through Starlette's
``TestClient`` (every middleware and route, the scratch Postgres from
``DATABASE_URL``, the scratch Redis from ``REDIS_URL``), because the fake
Anchor business client keeps its state per process in dev. Writes
``admin/NN-name.json``.

Admin sign in: each admin row is seeded in the database and given a real
server side session through the app's own ``AdminSessionStore`` (the same
code the login and 2FA routes call), with a fresh second factor time unless
the capture is about a stale one. Password and 2FA screens are not part of
this capture (they are the existing admin auth flow).

The send to Anchor: approve queues the Celery task ``send_business_to_anchor``
after its commit. There is no broker in this capture, so the queue call is
recorded and the **same task** is then run here, synchronously, right after
the call (``task.apply``). Captures after an approve show its result.

    python docs/fe-integration-captures/business/capture_admin.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import capture_kyb as kyb  # noqa: E402
import capture_onboarding as base  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from redis.asyncio import Redis  # noqa: E402

from app.api.deps import make_admin_session_store  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.db.models.admin_user import AdminRole, AdminUser  # noqa: E402
from app.db.models.business_officer import BusinessOfficer  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.services import business_admin_service as bas  # noqa: E402
from app.workers.tasks.business_tasks import send_business_to_anchor  # noqa: E402

OUT = Path(__file__).parent / "admin"
base.OUT = OUT  # the owner's calls in this run land here too
CSRF = "capture-csrf-token"  # placeholder csrf secret, per run session only
_CLIENT: TestClient | None = None
QUEUED: list[tuple[str, str | None]] = []
_n = 0


def _admin(role: AdminRole, *, fresh_step_up: bool = True) -> dict[str, str]:
    """Seed an admin and a server side session; return the request headers."""
    db = SessionLocal()
    a = AdminUser(
        email=f"capture_{role.value}_{uuid.uuid4().hex[:4]}@placeholder.example",
        password_hash=hash_password(uuid.uuid4().hex),
        full_name=f"Placeholder {role.value.title()}",
        role=role,
    )
    db.add(a)
    db.commit()
    admin_id = str(a.id)
    db.close()

    async def _session() -> str:
        redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
        store = make_admin_session_store(redis)
        mfa_at = store.now() if fresh_step_up else store.now() - 3600
        sid = await store.create(admin_id=admin_id, role=role.value, mfa_at=mfa_at, csrf=CSRF)
        await redis.aclose()
        return sid

    sid = asyncio.run(_session())
    return {
        "Cookie": f"{settings.ADMIN_SESSION_COOKIE_NAME}={sid}; "
        f"{settings.ADMIN_CSRF_COOKIE_NAME}={CSRF}",
        "X-CSRF-Token": CSRF,
        "X-Capture-Admin-Id": admin_id,  # ignored by the app; read below
    }


def call(name: str, who: dict[str, str], method: str, path: str, *, json_body=None) -> dict:
    """One admin call, recorded. Binary bodies are summarised, not stored."""
    global _n
    _n += 1
    assert _CLIENT is not None
    headers = {k: v for k, v in who.items() if not k.startswith("X-Capture")}
    r = _CLIENT.request(method, path, headers=headers, json=json_body)
    request: dict = {"method": method, "path": "/api/v1" + path}
    if json_body is not None:
        request["json"] = json_body
    if r.headers.get("content-type", "").startswith("application/json"):
        body = r.json()
        body.pop("request_id", None)
    else:
        body = {
            "binary": True,
            "bytes": len(r.content),
            "sha256": hashlib.sha256(r.content).hexdigest(),
        }
    response = {"status": r.status_code, "body": body}
    if not r.headers.get("content-type", "").startswith("application/json"):
        response["headers"] = {
            k: r.headers[k]
            for k in (
                "content-type",
                "content-disposition",
                "cache-control",
                "x-content-type-options",
            )
            if k in r.headers
        }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_n:02d}-{name}.json").write_text(
        json.dumps({"request": request, "response": response}, indent=2) + "\n"
    )
    print(f"{_n:02d} {name}: {r.status_code}")
    return body


def _run_queued_send() -> None:
    """Stand in for the Celery worker: run the queued task, here and now."""
    while QUEUED:
        business_id, admin_id = QUEUED.pop(0)
        result = send_business_to_anchor.apply(args=[business_id, admin_id]).get()
        print(f"   send_business_to_anchor -> {result}")


def _set_screening(business_id: str, value: str) -> None:
    """Screening runs in Task B6 (not built): the match is set in the database."""
    db = SessionLocal()
    o = (
        db.query(BusinessOfficer)
        .filter_by(business_id=uuid.UUID(business_id), removed_at=None)
        .first()
    )
    o.screening = value
    db.commit()
    officer_id = str(o.id)
    db.close()
    return officer_id  # type: ignore[return-value]


def _first_doc(detail: dict, doc_type: str) -> str:
    return next(d["id"] for d in detail["documents"] if d["doc_type"] == doc_type)


def main() -> None:
    global _CLIENT

    def _record(business_id, admin_id):  # noqa: ANN001, ANN202
        QUEUED.append((str(business_id), str(admin_id) if admin_id else None))
        return True

    bas.enqueue_kyb_send = _record  # type: ignore[assignment]
    base._flag("true")
    with TestClient(app, base_url="http://test/api/v1") as client:
        _CLIENT = client
        kyb._CLIENT = client
        _run()


def _run() -> None:
    comp = _admin(AdminRole.compliance)
    comp2 = _admin(AdminRole.compliance)
    support = _admin(AdminRole.support)
    sup_admin = _admin(AdminRole.superadmin)
    stale = _admin(AdminRole.compliance, fresh_step_up=False)

    # 1. A plain business: queue, detail, claim, changes, resubmit, approve.
    bvn = kyb._placeholder_bvn()
    owner = kyb.Recorder(create_access_token(subject=kyb._owner(bvn)))
    owner.n = 100
    bid = kyb._submitted(owner, "approved", bvn)

    call("queue-submitted", comp, "GET", "/admin/businesses?status=submitted")
    call("queue-as-support", support, "GET", "/admin/businesses?status=submitted")
    call("queue-bad-filter-400", comp, "GET", "/admin/businesses?status=bogus")
    call("reasons", comp, "GET", "/admin/businesses/reasons")
    detail = call("detail", comp, "GET", f"/admin/businesses/{bid}")["data"]
    call("detail-as-support", support, "GET", f"/admin/businesses/{bid}")
    call("claim-as-support-403", support, "POST", f"/admin/businesses/{bid}/claim")
    call("claim", comp, "POST", f"/admin/businesses/{bid}/claim", json_body={"note": "taking this"})
    call("claim-again-409", comp, "POST", f"/admin/businesses/{bid}/claim")
    call(
        "request-changes-unknown-reason-422",
        comp,
        "POST",
        f"/admin/businesses/{bid}/request-changes",
        json_body={"reasons": ["SCREENING"], "note": "internal note"},
    )
    call(
        "request-changes",
        comp,
        "POST",
        f"/admin/businesses/{bid}/request-changes",
        json_body={
            "reasons": ["DOCUMENT_NOT_ACCEPTED", "ADDRESS_DETAILS"],
            "note": "proof of address is cut off at the bottom",
        },
    )
    owner.call("owner-view-changes-requested", "GET", "/businesses/me")
    owner.call(
        "owner-reupload",
        "POST",
        f"/businesses/{bid}/documents",
        data={"doc_type": "PROOF_OF_ADDRESS"},
        files={"file": ("proof_of_address_v2.pdf", base.PDF, "application/pdf")},
    )
    owner.call("owner-resubmit", "POST", f"/businesses/{bid}/submit")
    call("claim-resubmitted", comp, "POST", f"/admin/businesses/{bid}/claim")

    officer_id = _set_screening(bid, "possible_match")
    call(
        "approve-blocked-open-match-409",
        comp,
        "POST",
        f"/admin/businesses/{bid}/approve",
        json_body={"note": "checked documents and names"},
    )
    call(
        "screening-without-fresh-step-up-403",
        stale,
        "POST",
        f"/admin/businesses/{bid}/officers/{officer_id}/screening",
        json_body={"decision": "false_positive", "note": "different date of birth"},
    )
    call(
        "screening-false-positive",
        comp,
        "POST",
        f"/admin/businesses/{bid}/officers/{officer_id}/screening",
        json_body={"decision": "false_positive", "note": "different date of birth"},
    )
    doc = _first_doc(detail, "FORM_CAC_2")
    call("document-download", comp, "GET", f"/admin/businesses/{bid}/documents/{doc}")
    call(
        "document-download-as-support-403",
        support,
        "GET",
        f"/admin/businesses/{bid}/documents/{doc}",
    )
    call(
        "approve-as-support-403",
        support,
        "POST",
        f"/admin/businesses/{bid}/approve",
        json_body={"note": "abc"},
    )
    call(
        "approve",
        comp,
        "POST",
        f"/admin/businesses/{bid}/approve",
        json_body={"note": "checked documents and names"},
    )
    _run_queued_send()
    call("detail-after-send", comp, "GET", f"/admin/businesses/{bid}")
    owner.call("owner-view-after-send", "GET", "/businesses/me")

    # 2. A business with a PEP officer: compliance asks, a second person approves.
    bvn2 = kyb._placeholder_bvn()
    owner2 = kyb.Recorder(create_access_token(subject=kyb._owner(bvn2)))
    owner2.n = 150
    bid2 = kyb._submitted(owner2, "approved", bvn2)
    call("pep-claim", comp, "POST", f"/admin/businesses/{bid2}/claim")
    officer2 = _set_screening(bid2, "possible_match")
    call(
        "screening-pep",
        comp,
        "POST",
        f"/admin/businesses/{bid2}/officers/{officer2}/screening",
        json_body={"decision": "pep", "note": "serving local government official"},
    )
    req = call(
        "approve-pep-as-compliance-202",
        comp,
        "POST",
        f"/admin/businesses/{bid2}/approve",
        json_body={"note": "source of funds explained"},
    )
    approval_id = req["data"]["approval"]["id"]
    call(
        "approval-self-approve-403",
        comp,
        "POST",
        f"/admin/approvals/{approval_id}/approve",
        json_body={"reason": "self"},
    )
    call(
        "approval-approved-by-second-compliance",
        comp2,
        "POST",
        f"/admin/approvals/{approval_id}/approve",
        json_body={"reason": "agree, low exposure"},
    )
    _run_queued_send()
    call("pep-detail-after-send", comp, "GET", f"/admin/businesses/{bid2}")

    # 3. A rejected business, and what the owner sees.
    bvn3 = kyb._placeholder_bvn()
    owner3 = kyb.Recorder(create_access_token(subject=kyb._owner(bvn3)))
    owner3.n = 170
    bid3 = kyb._submitted(owner3, "approved", bvn3)
    call("reject-claim", sup_admin, "POST", f"/admin/businesses/{bid3}/claim")
    call(
        "reject-unknown-reason-422",
        sup_admin,
        "POST",
        f"/admin/businesses/{bid3}/reject",
        json_body={"reason_code": "nope", "note": "abc"},
    )
    call(
        "reject",
        sup_admin,
        "POST",
        f"/admin/businesses/{bid3}/reject",
        json_body={
            "reason_code": "registration_not_confirmed",
            "note": "CAC search shows another owner",
        },
    )
    call("rejected-detail-as-support", support, "GET", f"/admin/businesses/{bid3}")
    owner3.call("owner-view-rejected", "GET", "/businesses/me")
    owner3.call(
        "owner-create-again-cooldown-409", "POST", "/businesses", json_body=base._business()
    )
    call("queue-all", comp, "GET", "/admin/businesses")


if __name__ == "__main__":
    main()
