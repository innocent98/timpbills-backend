"""Erroneous transfer recall (AML Task 9): report, hold, decide, reverse.

The transfer under test is made with the real ``send_p2p`` against the fake
Anchor, and every staff action goes through the admin routes.
"""

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.api.deps import get_anchor_money_service, make_admin_session_store
from app.core.config import settings
from app.core.security import hash_password
from app.db.models._enums import (
    BookDirection,
    BookStatus,
    MoneyRequestStatus,
    TransactionStatus,
    TransactionType,
    TransferReportReason,
    TransferReportStatus,
)
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_note import AdminNote
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.aml_case import AmlCase
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.money_request import MoneyRequest
from app.db.models.transaction import Transaction
from app.db.models.transfer_report import TransferReport
from app.db.models.transfer_reversal import TransferReversal
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.db.models.wallet_hold import WalletHold
from app.integrations.anchor.errors import AnchorUnavailable
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.email.factory import get_fake_singleton
from app.main import app
from app.services import notification_service, recall_reversal
from app.services.aml.rules.base import first_paid, load_events
from app.services.anchor_money_service import AnchorMoneyService
from app.services.earn_program import is_transfer_to_someone_else
from app.services.outbound_limit_service import OutboundLimitService
from app.services.recall_reference import is_return, not_return
from app.services.recent_recipients_service import RecentRecipientsService
from app.services.transfer_report_service import TransferReportService
from app.utils.business_hours import add_business_hours
from tests.api.conftest import admin_ctx, login_admin  # noqa: F401 - fixtures
from tests.services.test_anchor_money_service_p2p import (
    DEP_A,
    DEP_B,
    MASTER,
    _mk_user,
)

BASE = "/api/v1/admin/transfer-reports"
APPROVALS = "/api/v1/admin/approvals"
NAIRA = Decimal("1000.00")
_LAGOS = ZoneInfo("Africa/Lagos")


@pytest.fixture
def notices(monkeypatch):
    """Every push/email request as (user_id, event, email)."""
    sent: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        notification_service,
        "_dispatch_safely",
        lambda user_id, email, event, context: sent.append((str(user_id), event.value, email)),
    )
    return sent


@pytest_asyncio.fixture
async def env(admin_ctx, notices, monkeypatch):  # noqa: F811
    client, db, redis = admin_ctx
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: None)
    a = _mk_user(db, "Ada", "Obi", DEP_A, "5500000001", "5000.00")
    b = _mk_user(db, "Bola", "Ade", DEP_B, "5500000002", "100.00")
    for u in (a, b):
        u.email_verified = True
    db.commit()
    fake = FakeAnchorClient()
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP_A, 500_000)
    fake.set_balance(DEP_B, 10_000)
    fake.set_balance(MASTER, 10_000_000)
    clock = {"now": datetime.now(UTC)}
    money = AnchorMoneyService(db, fake, redis, now=lambda: clock["now"])
    app.dependency_overrides[get_anchor_money_service] = lambda: money
    sent = await money.send_p2p(
        sender_id=a.id, recipient_id=b.id, amount=NAIRA, narration=None, idem_key="k1"
    )
    original = db.query(Transaction).filter_by(reference=sent.tx_reference).one()
    notices.clear()
    e = SimpleNamespace(
        client=client,
        db=db,
        redis=redis,
        fake=fake,
        money=money,
        clock=clock,
        a=a.id,
        b=b.id,
        ref=original.reference,
        original_id=original.id,
        notices=notices,
        sessions={},
    )
    return e


def _enable(env, value="true"):
    row = env.db.get(AppSetting, "recall_forced_reversal_enabled")
    if row is None:
        env.db.add(AppSetting(key="recall_forced_reversal_enabled", value=value))
    else:
        row.value = value
    env.db.commit()


async def _as(env, name="c1", role=AdminRole.compliance, *, step_up=True) -> dict:
    """Sign the shared client in as ``name`` and return the CSRF header."""
    admin = env.db.query(AdminUser).filter_by(email=f"{name}@x.com").first()
    if admin is None:
        admin = AdminUser(
            email=f"{name}@x.com", password_hash=hash_password("pw"), full_name=name, role=role
        )
        env.db.add(admin)
        env.db.commit()
    store = make_admin_session_store(env.redis)
    csrf = "x" * 16
    sid = await store.create(
        admin_id=str(admin.id),
        role=admin.role.value,
        mfa_at=store.now() if step_up else None,
        csrf=csrf,
    )
    env.client.cookies.clear()
    env.client.cookies.set(settings.ADMIN_SESSION_COOKIE_NAME, sid)
    env.client.cookies.set(settings.ADMIN_CSRF_COOKIE_NAME, csrf)
    env.sessions[name] = admin.id
    return {"X-CSRF-Token": csrf}


def _report(env, user_id=None, reference=None, reason=TransferReportReason.wrong_person) -> str:
    user = env.db.get(User, user_id or env.a)
    report = TransferReportService(env.db).report_transaction(
        user, reference or env.ref, reason, "secret note"
    )
    return str(report.id)


def _recipient_reference(env) -> str:
    env.db.expire_all()
    return env.db.get(Transaction, env.original_id).meta["counterparty_reference"]


def _row(env, report_id) -> TransferReport:
    env.db.expire_all()
    return env.db.get(TransferReport, UUID(report_id))


def _wallet(env, user_id) -> Wallet:
    env.db.expire_all()
    return env.db.query(Wallet).filter_by(user_id=user_id).one()


def _returns(env) -> list[Transaction]:
    """Sender side debits of forced reversals."""
    env.db.expire_all()
    return [
        t
        for t in env.db.query(Transaction).filter_by(type=TransactionType.p2p_sent).all()
        if is_return(t.reference)
    ]


def _anchor_books(env) -> int:
    return len({t.id for t in env.fake._transfers.values() if t.source_account_id == DEP_B})


def _err(response) -> tuple[int, str, dict | None]:
    error = response.json()["error"]
    return response.status_code, error["code"], error.get("details")


async def _decide(env, report_id, code="forced_reversal", note="checked with both", **body):
    headers = await _as(env)
    return await env.client.post(
        f"{BASE}/{report_id}/decision",
        json={"resolution_code": code, "note": note, **body},
        headers=headers,
    )


async def _hold(env, report_id, **body):
    headers = await _as(env)
    return await env.client.post(
        f"{BASE}/{report_id}/hold",
        json={"note": "disputed", "confirmed_unintended_recipient": True, **body},
        headers=headers,
    )


async def _approve(env, approval_id, name="c2", role=AdminRole.compliance, **body):
    headers = await _as(env, name, role)
    return await env.client.post(f"{APPROVALS}/{approval_id}/approve", json=body, headers=headers)


async def _request(env, report_id, **body) -> str:
    _enable(env)
    r = await _decide(env, report_id, **body)
    assert r.status_code == 202, r.text
    return r.json()["data"]["id"]


def _events(env, user_id) -> list[str]:
    return [event for uid, event, _email in env.notices if uid == str(user_id)]


# ── business hours ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("start", "due"),
    [
        # Monday mid morning: same day.
        ((2026, 12, 14, 10, 0), (2026, 12, 14, 14, 0)),
        # Exactly four hours before close.
        ((2026, 12, 14, 13, 0), (2026, 12, 14, 17, 0)),
        # Before opening counts from 09:00.
        ((2026, 12, 14, 6, 30), (2026, 12, 14, 13, 0)),
        # After close: next working day.
        ((2026, 12, 14, 18, 0), (2026, 12, 15, 13, 0)),
        ((2026, 12, 14, 17, 0), (2026, 12, 15, 13, 0)),
        # Friday afternoon spills into Monday.
        ((2026, 12, 11, 16, 0), (2026, 12, 14, 12, 0)),
        # Friday evening and the weekend start on Monday.
        ((2026, 12, 11, 20, 0), (2026, 12, 14, 13, 0)),
        ((2026, 12, 12, 11, 0), (2026, 12, 14, 13, 0)),
        ((2026, 12, 13, 23, 0), (2026, 12, 14, 13, 0)),
    ],
)
def test_sla_counts_four_business_hours(start, due):
    got = add_business_hours(datetime(*start, tzinfo=_LAGOS), 4)
    assert got == datetime(*due, tzinfo=_LAGOS)
    assert got.tzinfo is UTC


def test_return_prefix_is_read_after_the_timestamp(db_session):
    assert is_return("202612141030TMRVab12cd0123456789")
    assert not is_return("202612141030TMPTab12cd0123456789")
    assert not is_return("TMRV")
    assert not is_return(None)
    for ref in ("202612141030TMRVx", "202612141030TMPTx"):
        db_session.add(
            Transaction(
                user_id=uuid4(),
                reference=ref,
                type=TransactionType.p2p_sent,
                status=TransactionStatus.success,
                amount=NAIRA,
                meta={},
            )
        )
    db_session.commit()
    kept = db_session.query(Transaction.reference).filter(not_return(Transaction.reference))
    assert [r for (r,) in kept] == ["202612141030TMPTx"]


# ── opening a report ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_report_notifies_reporter_and_compliance(env, monkeypatch):
    mail = get_fake_singleton()
    mail.sent.clear()
    monkeypatch.setattr(settings, "OPS_ALERT_EMAIL", "ops@timp.test")
    monkeypatch.setattr(settings, "COMPLIANCE_ALERT_EMAIL", "compliance@timp.test")
    report = _row(env, _report(env))
    assert [m.to for m in mail.sent] == ["compliance@timp.test"]
    body = mail.sent[0].code_or_body
    assert str(report.id) in body and "wrong_person" in body and "respond_by:" in body
    assert "secret note" not in body and "Ada" not in body
    assert _events(env, env.a) == ["transfer_report_received"]
    assert env.notices[0][2] == env.db.get(User, env.a).email
    due = report.sla_due_at.replace(tzinfo=UTC)
    created = report.created_at.replace(tzinfo=UTC)
    assert abs(due - add_business_hours(created, 4)) < timedelta(seconds=5)


@pytest.mark.asyncio
async def test_compliance_mail_falls_back_to_ops_and_never_breaks_the_report(env, monkeypatch):
    from app.workers.tasks import ops_tasks

    mail = get_fake_singleton()
    mail.sent.clear()
    monkeypatch.setattr(settings, "OPS_ALERT_EMAIL", "ops@timp.test")
    monkeypatch.setattr(settings, "COMPLIANCE_ALERT_EMAIL", None)
    _report(env)
    assert [m.to for m in mail.sent] == ["ops@timp.test"]

    def boom(**_):
        raise RuntimeError("broker down")

    monkeypatch.setattr(ops_tasks.send_compliance_email, "delay", boom)
    other = _report(env, env.b, _recipient_reference(env))
    assert _row(env, other).status is TransferReportStatus.open


@pytest.mark.asyncio
async def test_no_automatic_hold_on_open(env):
    before = env.money.spendable_now(env.b)
    report = _row(env, _report(env, reason=TransferReportReason.suspicious))
    assert env.db.query(WalletHold).count() == 0
    assert report.hold_id is None
    assert env.money.spendable_now(env.b) == before
    assert _events(env, env.b) == []


@pytest.mark.asyncio
async def test_one_report_until_resolved_not_just_open(env):
    from app.services.transfer_report_service import ReportAlreadyOpen

    report_id = _report(env)
    headers = await _as(env)
    r = await env.client.post(
        f"{BASE}/{report_id}/status", json={"status": "investigating"}, headers=headers
    )
    assert r.status_code == 200, r.text
    with pytest.raises(ReportAlreadyOpen):
        _report(env)


# ── status, contact, view ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_status_records_note_assignee_and_keeps_case_for_compliance(env):
    report_id = _report(env)
    await _as(env, "sup", AdminRole.support)
    headers = await _as(env)
    case = AmlCase(
        id=uuid4(),
        case_number="CASE-2026-0001",
        user_id=env.db.query(User.id).limit(1).scalar(),
        source="transfer_report",
    )
    env.db.add(case)
    env.db.commit()
    case_id = str(case.id)
    r = await env.client.post(
        f"{BASE}/{report_id}/status",
        json={"status": "investigating", "case_id": str(uuid4())},
        headers=headers,
    )
    assert _err(r)[:2] == (404, "CASE_NOT_FOUND")
    r = await env.client.post(
        f"{BASE}/{report_id}/status",
        json={
            "status": "investigating",
            "assigned_to": str(env.sessions["sup"]),
            "case_id": case_id,
            "note": "called the sender",
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "investigating" and data["case_id"] == case_id
    assert data["first_response_at"] and data["assigned_to"] == str(env.sessions["sup"])
    note = env.db.query(AdminNote).filter_by(target_type="report", target_id=report_id).one()
    assert note.body == "called the sender"

    headers = await _as(env, "sup", AdminRole.support)
    r = await env.client.post(
        f"{BASE}/{report_id}/status",
        json={"status": "investigating", "case_id": str(uuid4())},
        headers=headers,
    )
    assert _err(r) == (403, "ADMIN_FORBIDDEN", {"permission": "recall.decide"})
    r = await env.client.get(BASE)
    assert r.json()["data"]["items"][0]["case_id"] is None
    r = await env.client.post(
        f"{BASE}/{report_id}/status",
        json={"status": "investigating", "assigned_to": str(uuid4())},
        headers=headers,
    )
    assert _err(r)[:2] == (422, "ASSIGNEE_NOT_FOUND")


@pytest.mark.asyncio
async def test_recipient_notice_has_no_aml_words(env):
    report_id = _report(env)
    env.notices.clear()
    headers = await _as(env, "sup", AdminRole.support)
    r = await env.client.post(f"{BASE}/{report_id}/contact-recipient", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "awaiting_recipient"
    assert env.notices == [(str(env.b), "transfer_review_recipient", env.db.get(User, env.b).email)]
    assert _row(env, report_id).recipient_contacted_at is not None
    r = await env.client.post(f"{BASE}/{report_id}/contact-recipient", headers=headers)
    assert _err(r)[:2] == (409, "RECALL_ALREADY_CONTACTED")

    banned = re.compile(
        r"suspicio|fraud|\baml\b|compliance|investigat|watch ?list|flag|[–—]|\w-\w",
        re.IGNORECASE,
    )
    templates = Path("app/integrations/email/templates/files")
    for event, (title, body) in notification_service.RECALL_COPY.items():
        texts = [title, body, (templates / f"{event.value}.txt").read_text()]
        for text in texts:
            assert not banned.search(text), (event.value, text)
        html = (templates / f"{event.value}.html").read_text()
        assert title in html and body in html
    assert len(notification_service.RECALL_COPY) == 5


@pytest.mark.asyncio
async def test_detail_view_hides_aml_data_from_support(env):
    _enable(env)
    report_id = _report(env)
    assert (await _hold(env, report_id)).status_code == 200

    await _as(env)
    r = await env.client.get(f"{BASE}/{report_id}")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["transfer"]["reference"] == env.ref
    assert data["sender"]["name"] == "Ada Obi" and data["recipient"]["name"] == "Bola Ade"
    assert data["recall"]["reversible"] is True and data["recall"]["blocked_reason"] is None
    assert data["recall"]["recipient_can_cover"] is True
    assert data["recall"]["recoverable_amount"] == "1000.00"
    assert data["recall"]["hold_blocks_voluntary_return"] is True
    assert data["hold"]["reason_code"] == "transfer_recall" and data["hold_id"]
    assert data["reversal"]["state"] == "none"

    await _as(env, "sup", AdminRole.support)
    data = (await env.client.get(f"{BASE}/{report_id}")).json()["data"]
    assert data["hold"] is None and data["hold_id"] is None and data["case_id"] is None
    for key in (
        "recoverable_amount",
        "sent_back_amount",
        "sent_back_payments",
        "hold_blocks_voluntary_return",
    ):
        assert key not in data["recall"], key
    assert "disputed_amount" not in data and "earlier_reports" not in data
    listed = (await env.client.get(BASE)).json()["data"]["items"][0]
    assert "disputed_amount" not in listed
    headers = await _as(env, "sup", AdminRole.support)
    r = await env.client.post(
        f"{BASE}/{report_id}/status", json={"status": "investigating"}, headers=headers
    )
    assert "disputed_amount" not in r.json()["data"]


@pytest.mark.asyncio
async def test_support_cannot_tell_a_compliance_freeze_from_an_unavailable_account(env):
    _enable(env)
    report_id = _report(env)
    env.db.query(AnchorAccount).filter(AnchorAccount.user_id == env.b).update(
        {"compliance_frozen_at": datetime.now(UTC)}
    )
    env.db.commit()
    await _as(env)
    recall = (await env.client.get(f"{BASE}/{report_id}")).json()["data"]["recall"]
    assert recall["blocked_reason"] == "recipient_account_frozen"
    await _as(env, "sup", AdminRole.support)
    recall = (await env.client.get(f"{BASE}/{report_id}")).json()["data"]["recall"]
    assert recall["blocked_reason"] == "recipient_unavailable"
    assert "frozen" not in recall["message"]


@pytest.mark.asyncio
async def test_support_does_not_see_a_frozen_failure_code(env):
    report_id = _report(env)
    approval_id = await _request(env, report_id)
    env.fake.freeze(DEP_B)
    assert (await _approve(env, approval_id)).status_code == 200
    await _as(env)
    reversal = (await env.client.get(f"{BASE}/{report_id}")).json()["data"]["reversal"]
    assert reversal["failure_code"] == "ACCOUNT_FROZEN"
    await _as(env, "sup", AdminRole.support)
    reversal = (await env.client.get(f"{BASE}/{report_id}")).json()["data"]["reversal"]
    assert reversal["state"] == "failed" and reversal["failure_code"] is None


@pytest.mark.asyncio
async def test_sla_overdue_flagged(env):
    late = _report(env)
    fresh = _report(env, env.b, _recipient_reference(env))
    env.db.get(TransferReport, UUID(late)).sla_due_at = datetime.now(UTC) - timedelta(hours=1)
    env.db.get(TransferReport, UUID(fresh)).sla_due_at = datetime.now(UTC) + timedelta(hours=1)
    env.db.commit()
    headers = await _as(env)
    items = {i["id"]: i for i in (await env.client.get(BASE)).json()["data"]["items"]}
    assert items[late]["sla_overdue"] is True and items[fresh]["sla_overdue"] is False
    assert items[late]["sla_due_at"].endswith("+00:00")
    only = (await env.client.get(BASE, params={"overdue": "true"})).json()["data"]
    assert [i["id"] for i in only["items"]] == [late] and only["total"] == 1

    # Answered, but late: still flagged.
    await env.client.post(
        f"{BASE}/{late}/status", json={"status": "investigating"}, headers=headers
    )
    items = {i["id"]: i for i in (await env.client.get(BASE)).json()["data"]["items"]}
    assert items[late]["sla_overdue"] is True
    only = (await env.client.get(BASE, params={"overdue": "true"})).json()["data"]
    assert [i["id"] for i in only["items"]] == [late]
    r = await env.client.get(BASE, params={"status": "investigating"})
    assert [i["id"] for i in r.json()["data"]["items"]] == [late]


# ── holding the money ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_hold_limited_to_disputed_amount(env):
    report_id = _report(env)
    other = _report(env, env.b, _recipient_reference(env))
    r = await _hold(env, report_id, amount="1000.01")
    assert _err(r)[:2] == (409, "RECALL_AMOUNT_TOO_HIGH")

    env.notices.clear()
    r = await _hold(env, report_id, amount="600.00")
    assert r.status_code == 200, r.text
    assert r.json()["data"]["hold"]["amount"] == "600.00"
    assert r.json()["data"]["disputed_amount"] == "600.00"
    assert _events(env, env.b) == ["funds_on_hold"]
    assert env.money.spendable_now(env.b) == Decimal("500.00")

    # One live recall hold per transfer, whichever report asks.
    for rid in (report_id, other):
        assert _err(await _hold(env, rid))[:2] == (409, "RECALL_ALREADY_HELD")
    _enable(env)
    r = await _decide(env, report_id, amount="600.01")
    assert _err(r)[:2] == (409, "RECALL_AMOUNT_TOO_HIGH")


@pytest.mark.asyncio
async def test_hold_keeps_the_balance_check(env):
    env.db.query(Wallet).filter_by(user_id=env.b).update({"balance": Decimal("10.00")})
    env.db.commit()
    r = await _hold(env, _report(env))
    assert _err(r)[:2] == (409, "HOLD_EXCEEDS_BALANCE")
    assert env.db.query(WalletHold).count() == 0


@pytest.mark.asyncio
async def test_hold_requires_compliance_role(env):
    report_id = _report(env)
    body = {"note": "disputed", "confirmed_unintended_recipient": True}
    for role in (AdminRole.support, AdminRole.finance):
        headers = await _as(env, role.value, role)
        r = await env.client.post(f"{BASE}/{report_id}/hold", json=body, headers=headers)
        assert _err(r)[:2] == (403, "ADMIN_FORBIDDEN")
        r = await env.client.post(
            f"{BASE}/{report_id}/decision",
            json={"resolution_code": "no_action", "note": "abc"},
            headers=headers,
        )
        assert _err(r)[:2] == (403, "ADMIN_FORBIDDEN")
    headers = await _as(env, step_up=False)
    r = await env.client.post(f"{BASE}/{report_id}/hold", json=body, headers=headers)
    assert _err(r)[:2] == (403, "STEP_UP_REQUIRED")
    headers = await _as(env)
    for bad in (
        {**body, "confirmed_unintended_recipient": False},
        {"note": "disputed"},
        {**body, "note": "  "},
        {**body, "expires_in_days": 91},
    ):
        r = await env.client.post(f"{BASE}/{report_id}/hold", json=bad, headers=headers)
        assert r.status_code == 422, (bad, r.text)
    assert env.db.query(WalletHold).count() == 0


# ── closing without moving money ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolution_releases_hold_and_notifies_outcome(env):
    report_id = _report(env)
    assert (await _hold(env, report_id)).status_code == 200
    headers = await _as(env)
    r = await env.client.post(
        f"{BASE}/{report_id}/resolve", json={"resolution_note": "closing"}, headers=headers
    )
    assert _err(r)[:2] == (409, "RECALL_USE_DECISION")
    env.notices.clear()

    r = await _decide(env, report_id, code="no_action", note="intended payment")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "resolved" and data["resolution_code"] == "no_action"
    assert data["resolution_note"] == "intended payment" and data["resolved_by"]
    hold = env.db.query(WalletHold).one()
    assert hold.released_at is not None
    assert _events(env, env.a) == ["transfer_report_resolved"]
    assert _events(env, env.b) == ["funds_hold_released"]
    assert _wallet(env, env.b).balance == Decimal("1100.00")
    assert env.db.query(AdminAuditLog).filter_by(action="transfer_report.decision").count() == 1

    for call in (
        _decide(env, report_id, code="no_action"),
        _hold(env, report_id),
    ):
        assert _err(await call)[:2] == (409, "REPORT_NOT_OPEN")
    headers = await _as(env)
    for path, body in (("status", {"status": "investigating"}), ("contact-recipient", None)):
        r = await env.client.post(f"{BASE}/{report_id}/{path}", json=body, headers=headers)
        assert _err(r)[:2] == (409, "REPORT_NOT_OPEN")


@pytest.mark.asyncio
async def test_plain_resolve_notifies_the_reporter(env):
    report_id = _report(env)
    env.notices.clear()
    headers = await _as(env, "sup", AdminRole.support)
    r = await env.client.post(
        f"{BASE}/{report_id}/resolve", json={"resolution_note": "explained"}, headers=headers
    )
    assert r.status_code == 200, r.text
    assert _events(env, env.a) == ["transfer_report_resolved"]


@pytest.mark.asyncio
async def test_returned_by_recipient_needs_their_own_transfer_back(env):
    report_id = _report(env)
    other = _report(env, env.b, _recipient_reference(env))
    r = await _decide(env, report_id, code="returned_by_recipient")
    assert _err(r)[:2] == (422, "RECALL_RETURN_INVALID")
    for wrong in (env.ref, _recipient_reference(env), "nope"):
        r = await _decide(env, report_id, code="returned_by_recipient", return_reference=wrong)
        assert _err(r)[:2] == (422, "RECALL_RETURN_INVALID"), wrong

    back = await env.money.send_p2p(
        sender_id=env.b, recipient_id=env.a, amount=NAIRA, narration=None, idem_key="k2"
    )
    tx = env.db.query(Transaction).filter_by(reference=back.tx_reference).one()
    tx.created_at = env.db.get(Transaction, env.original_id).created_at + timedelta(minutes=5)
    env.db.commit()
    r = await _decide(
        env, report_id, code="returned_by_recipient", return_reference=back.tx_reference
    )
    assert r.status_code == 200, r.text
    assert _row(env, report_id).return_transaction_id == tx.id
    r = await _decide(env, other, code="returned_by_recipient", return_reference=back.tx_reference)
    assert _err(r)[:2] == (409, "RECALL_RETURN_INVALID")


# ── forced reversal ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_forced_reversal_needs_approval_and_executes_once(env):
    report_id = _report(env)
    assert (await _hold(env, report_id)).status_code == 200
    r = await _decide(env, report_id)
    assert _err(r)[:2] == (409, "RECALL_FORCED_DISABLED")

    approval_id = await _request(env, report_id, note="sent to the wrong person")
    # Asking changes nothing.
    assert _wallet(env, env.b).balance == Decimal("1100.00")
    assert _returns(env) == [] and _anchor_books(env) == 0
    assert _row(env, report_id).status is TransferReportStatus.open
    await _as(env)
    view = (await env.client.get(f"{BASE}/{report_id}")).json()["data"]["reversal"]
    assert view["state"] == "pending_approval" and view["approval_id"] == approval_id
    for code in ("no_action", "forced_reversal"):
        assert _err(await _decide(env, report_id, code=code))[:2] == (
            409,
            "RECALL_APPROVAL_PENDING",
        )
    headers = await _as(env)
    r = await env.client.post(
        f"{BASE}/{report_id}/resolve", json={"resolution_note": "closing"}, headers=headers
    )
    assert _err(r)[:2] == (409, "RECALL_USE_DECISION")

    r = await _approve(env, approval_id, "c1")
    assert _err(r)[:2] == (403, "APPROVAL_SELF_APPROVE")
    assert _returns(env) == []

    env.notices.clear()
    r = await _approve(env, approval_id)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "executed"
    assert data["reversal"]["state"] == "completed" and data["reversal"]["failure_code"] is None

    assert _wallet(env, env.a).balance == Decimal("5000.00")
    assert _wallet(env, env.b).balance == Decimal("100.00")
    (debit,) = _returns(env)
    assert debit.user_id == env.b and debit.status is TransactionStatus.success
    assert debit.reference == data["reversal"]["reference"]
    assert debit.meta["reversal_of"] == env.ref and debit.meta["narration"] == "Returned transfer"
    credit = (
        env.db.query(Transaction).filter_by(reference=debit.meta["counterparty_reference"]).one()
    )
    assert credit.user_id == env.a and is_return(credit.reference)
    assert _anchor_books(env) == 1

    report = _row(env, report_id)
    assert report.status is TransferReportStatus.resolved
    assert report.resolution_code == "forced_reversal"
    assert report.resolved_by == env.sessions["c2"]
    assert env.db.query(WalletHold).one().released_at is not None
    assert sorted(_events(env, env.b)) == ["funds_hold_released", "transfer_return_debited"]
    assert _events(env, env.a) == ["transfer_return_credited"]
    actions = {r.action for r in env.db.query(AdminAuditLog).all()}
    assert {"recall.reversal_started", "recall.reversal_completed"} <= actions

    r = await _approve(env, approval_id)
    assert _err(r)[:2] == (409, "APPROVAL_NOT_PENDING")
    assert _wallet(env, env.b).balance == Decimal("100.00") and _anchor_books(env) == 1
    await _as(env)
    view = (await env.client.get(f"{BASE}/{report_id}")).json()["data"]
    assert view["reversal"]["state"] == "completed"
    assert view["recall"]["blocked_reason"] == "already_reversed"


@pytest.mark.asyncio
async def test_break_glass_needs_a_written_reason(env):
    report_id = _report(env)
    _enable(env)
    headers = await _as(env, "boss", AdminRole.superadmin)
    r = await env.client.post(
        f"{BASE}/{report_id}/decision",
        json={"resolution_code": "forced_reversal", "note": "wrong person"},
        headers=headers,
    )
    assert r.status_code == 202, r.text
    approval_id = r.json()["data"]["id"]
    r = await _approve(env, approval_id, "boss", break_glass=True, reason="too short")
    assert _err(r)[:2] == (422, "BREAK_GLASS_REASON_REQUIRED")
    assert _returns(env) == []
    r = await _approve(
        env, approval_id, "boss", break_glass=True, reason="no second approver is available today"
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["self_approved"] is True and len(_returns(env)) == 1


@pytest.mark.asyncio
async def test_two_reports_on_one_transfer_make_one_reversal(env):
    mine = _report(env)
    theirs = _report(env, env.b, _recipient_reference(env))
    first = await _request(env, mine)
    second = await _request(env, theirs)
    assert first != second
    assert (await _approve(env, first)).status_code == 200
    env.fake.set_balance(DEP_B, 500_000)
    env.db.query(Wallet).filter_by(user_id=env.b).update({"balance": Decimal("5000.00")})
    env.db.commit()
    r = await _approve(env, second)
    assert _err(r)[:2] == (409, "RECALL_ALREADY_REVERSED")
    assert len(_returns(env)) == 1 and env.db.query(TransferReversal).count() == 1
    assert env.db.get(AdminApproval, UUID(second)).status == "pending"
    # The other report is closed by a decision that moves nothing.
    headers = await _as(env)
    r = await env.client.post(
        f"{APPROVALS}/{second}/reject", json={"reason": "already done"}, headers=headers
    )
    assert r.status_code == 200
    assert (await _decide(env, theirs, code="duplicate")).status_code == 200


@pytest.mark.asyncio
async def test_reversal_releases_the_hold_of_a_sibling_report(env):
    env.db.query(Wallet).filter_by(user_id=env.b).update({"balance": Decimal("2100.00")})
    env.db.commit()
    env.fake.set_balance(DEP_B, 210_000)
    holding = _report(env)
    reversing = _report(env, env.b, _recipient_reference(env))
    assert (await _hold(env, holding)).status_code == 200
    approval_id = await _request(env, reversing)
    env.notices.clear()
    r = await _approve(env, approval_id)
    assert r.status_code == 200, r.text
    assert env.db.query(WalletHold).one().released_at is not None
    assert env.money.spendable_now(env.b) == Decimal("1100.00")
    assert "funds_hold_released" in _events(env, env.b)
    # The holding report is left for staff to close; it holds nothing now.
    assert _row(env, holding).status is TransferReportStatus.open
    assert (await _decide(env, holding, code="duplicate")).status_code == 200


@pytest.mark.asyncio
async def test_the_unique_index_alone_stops_a_second_reversal(env, monkeypatch):
    """The last backstop, with the application check taken away."""
    mine = _report(env)
    theirs = _report(env, env.b, _recipient_reference(env))
    first = await _request(env, mine)
    second = await _request(env, theirs)
    assert (await _approve(env, first)).status_code == 200
    env.fake.set_balance(DEP_B, 500_000)
    env.db.query(Wallet).filter_by(user_id=env.b).update({"balance": Decimal("5000.00")})
    env.db.commit()
    monkeypatch.setattr(recall_reversal, "_clear_earlier_attempts", lambda *args: None)
    r = await _approve(env, second)
    assert _err(r)[:2] == (409, "RECALL_ALREADY_REVERSED")
    assert len(_returns(env)) == 1 and _anchor_books(env) == 1
    assert env.db.get(AdminApproval, UUID(second)).status == "pending"


@pytest.mark.asyncio
async def test_disabled_setting_refuses_at_approval_too(env):
    report_id = _report(env)
    approval_id = await _request(env, report_id)
    _enable(env, "false")
    assert _err(await _approve(env, approval_id))[:2] == (409, "RECALL_FORCED_DISABLED")
    assert _returns(env) == []


@pytest.mark.asyncio
async def test_funds_spent_is_refused(env):
    report_id = _report(env)
    approval_id = await _request(env, report_id)
    env.db.query(Wallet).filter_by(user_id=env.b).update({"balance": Decimal("999.99")})
    env.db.commit()
    r = await _approve(env, approval_id)
    assert _err(r) == (409, "RECALL_FUNDS_SPENT", {"available": "999.99"})
    assert env.db.get(AdminApproval, UUID(approval_id)).status == "pending"
    assert _returns(env) == [] and env.db.query(TransferReversal).count() == 0

    other = _report(env, env.b, _recipient_reference(env))
    r = await _decide(env, other)
    assert _err(r) == (409, "RECALL_NOT_POSSIBLE", {"reason": "funds_spent"})
    await _as(env)
    recall = (await env.client.get(f"{BASE}/{other}")).json()["data"]["recall"]
    assert recall["recipient_can_cover"] is False and recall["recoverable_amount"] == "999.99"


@pytest.mark.asyncio
async def test_money_in_savings_pockets_is_refused(env):
    report_id = _report(env)
    _enable(env)
    env.db.query(Wallet).filter_by(user_id=env.b).update({"pockets_total": Decimal("500.00")})
    env.db.commit()
    r = await _decide(env, report_id)
    assert _err(r) == (409, "RECALL_NOT_POSSIBLE", {"reason": "money_in_savings_pockets"})


@pytest.mark.asyncio
async def test_other_holds_count_against_the_money(env):
    """Only this report's own recall hold is set aside."""
    report_id = _report(env)
    assert (await _hold(env, report_id)).status_code == 200
    other = _report(env, env.b, _recipient_reference(env))
    _enable(env)
    r = await _decide(env, other)
    assert _err(r) == (409, "RECALL_NOT_POSSIBLE", {"reason": "funds_spent"})
    assert (await _decide(env, report_id)).status_code == 202


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"who": "a", "account": {"status": AnchorAccountStatus.frozen}}, "sender_unavailable"),
        ({"who": "a", "user": {"deleted_at": datetime.now(UTC)}}, "sender_unavailable"),
        ({"who": "b", "user": {"anonymized_at": datetime.now(UTC)}}, "recipient_unavailable"),
        (
            {"who": "b", "account": {"compliance_frozen_at": datetime.now(UTC)}},
            "recipient_account_frozen",
        ),
        (
            {"who": "b", "wallet": {"spend_locked": True, "spend_locked_reason": "migrating"}},
            "recipient_balance_moving",
        ),
    ],
)
@pytest.mark.asyncio
async def test_party_blockers(env, change, reason):
    report_id = _report(env)
    _enable(env)
    user_id = env.a if change["who"] == "a" else env.b
    for model, key, column in (
        (AnchorAccount, "account", "user_id"),
        (User, "user", "id"),
        (Wallet, "wallet", "user_id"),
    ):
        if key in change:
            env.db.query(model).filter(getattr(model, column) == user_id).update(change[key])
    env.db.commit()
    r = await _decide(env, report_id)
    assert _err(r) == (409, "RECALL_NOT_POSSIBLE", {"reason": reason})


@pytest.mark.asyncio
async def test_restricted_recipient_does_not_block(env):
    report_id = _report(env)
    env.db.query(User).filter_by(id=env.b).update({"access_state": "restricted"})
    env.db.query(Wallet).filter_by(user_id=env.b).update(
        {"spend_locked": True, "spend_locked_reason": "over_cap"}
    )
    env.db.commit()
    approval_id = await _request(env, report_id)
    r = await _approve(env, approval_id)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["reversal"]["state"] == "completed"


@pytest.mark.asyncio
async def test_bank_transfer_report_cannot_be_held_contacted_or_reversed(env):
    env.db.add(
        Transaction(
            user_id=env.a,
            reference="202612141000TMBTbank0001",
            type=TransactionType.bank_transfer,
            status=TransactionStatus.success,
            amount=NAIRA,
            meta={},
        )
    )
    env.db.commit()
    report_id = _report(env, env.a, "202612141000TMBTbank0001")
    _enable(env)
    expected = (409, "RECALL_NOT_POSSIBLE", {"reason": "external_bank"})
    assert _err(await _hold(env, report_id)) == expected
    assert _err(await _decide(env, report_id)) == expected
    headers = await _as(env)
    r = await env.client.post(f"{BASE}/{report_id}/contact-recipient", headers=headers)
    assert _err(r) == expected
    r = await env.client.get(f"{BASE}/{report_id}")
    assert r.json()["data"]["recall"]["blocked_reason"] == "external_bank"
    assert r.json()["data"]["recipient"] is None
    assert (await _decide(env, report_id, code="referred_to_anchor")).status_code == 200


# ── failures and late answers ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_failed_send_keeps_report_and_hold_and_can_be_retried(env):
    report_id = _report(env)
    assert (await _hold(env, report_id)).status_code == 200
    approval_id = await _request(env, report_id)
    env.notices.clear()
    env.fake.freeze(DEP_B)
    r = await _approve(env, approval_id)
    assert r.status_code == 200, r.text
    reversal = r.json()["data"]["reversal"]
    assert reversal["state"] == "failed" and reversal["failure_code"] == "ACCOUNT_FROZEN"
    assert _row(env, report_id).status is TransferReportStatus.open
    assert env.db.query(WalletHold).one().released_at is None
    assert _wallet(env, env.b).balance == Decimal("1100.00")
    assert env.notices == []

    # Anchor answered FAILED for it, so a new attempt may replace it.
    env.fake.unfreeze(DEP_B)
    second = await _request(env, report_id, note="account unfrozen")
    r = await _approve(env, second)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["reversal"]["state"] == "completed"
    env.db.expire_all()
    dead = [a.dead_at is not None for a in env.db.query(TransferReversal).all()]
    assert sorted(dead) == [False, True]
    assert _wallet(env, env.b).balance == Decimal("100.00")


async def _send_unknown(env, approval_id, *, reaches_anchor: bool):
    """Approve while the create answers nothing and the follow up lookup fails."""
    create, lookup = env.fake.create_book_transfer, env.fake.get_transfer_by_reference
    calls = {"n": 0}

    async def lost(**kwargs):
        if reaches_anchor:
            await create(**kwargs)
        raise AnchorUnavailable(503, "x")

    async def flaky(reference):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise AnchorUnavailable(503, "x")
        return await lookup(reference)

    env.fake.create_book_transfer, env.fake.get_transfer_by_reference = lost, flaky
    try:
        return await _approve(env, approval_id)
    finally:
        env.fake.create_book_transfer, env.fake.get_transfer_by_reference = create, lookup


def _reversal_row(env) -> AnchorBookTransfer:
    env.db.expire_all()
    return (
        env.db.query(AnchorBookTransfer)
        .filter_by(user_id=env.b, direction=BookDirection.transfer)
        .one()
    )


@pytest.mark.asyncio
async def test_unknown_send_then_sweep_keeps_the_hold_and_blocks_until_confirmed(env):
    report_id = _report(env)
    assert (await _hold(env, report_id)).status_code == 200
    approval_id = await _request(env, report_id)
    r = await _send_unknown(env, approval_id, reaches_anchor=False)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["reversal"]["state"] == "sending"
    row = _reversal_row(env)
    assert row.status is BookStatus.sending
    for code in ("no_action", "forced_reversal"):
        r = await _decide(env, report_id, code=code)
        assert r.status_code == 409, r.text

    env.clock["now"] += timedelta(minutes=10)
    await env.money.settle(row.id)
    row = _reversal_row(env)
    assert row.status is BookStatus.failed and row.failure_reason == "not_found"
    # The sweep looked and never sent.
    assert _anchor_books(env) == 0
    assert _row(env, report_id).status is TransferReportStatus.open
    assert env.db.query(WalletHold).one().released_at is None
    r = await _decide(env, report_id)
    assert _err(r) == (409, "RECALL_NOT_POSSIBLE", {"reason": "previous_attempt_unconfirmed"})
    r = await _decide(env, report_id, code="no_action")
    assert _err(r)[:2] == (409, "RECALL_PREVIOUS_UNCONFIRMED")

    # Past the late completion window it may be replaced.
    env.db.query(TransferReversal).update({"created_at": datetime.now(UTC) - timedelta(hours=25)})
    env.db.commit()
    second = await _request(env, report_id, note="nothing moved")
    r = await _approve(env, second)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["reversal"]["state"] == "completed"
    assert _anchor_books(env) == 1


@pytest.mark.asyncio
async def test_crash_between_commit_and_send_is_never_re_sent(env, monkeypatch):
    report_id = _report(env)
    approval_id = await _request(env, report_id)

    async def crash(**kwargs):
        raise RuntimeError("process died")

    monkeypatch.setattr(env.money, "deliver_p2p", crash)
    r = await _approve(env, approval_id)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["reversal"]["state"] == "sending"
    monkeypatch.undo()
    env.db.expire_all()
    assert env.db.get(AdminApproval, UUID(approval_id)).status == "executed"
    row = _reversal_row(env)
    env.clock["now"] += timedelta(minutes=10)
    await env.money.settle(row.id)
    assert _reversal_row(env).status is BookStatus.failed
    assert _anchor_books(env) == 0 and _wallet(env, env.b).balance == Decimal("1100.00")


@pytest.mark.asyncio
async def test_sweep_completion_resolves_the_report(env):
    report_id = _report(env)
    assert (await _hold(env, report_id)).status_code == 200
    approval_id = await _request(env, report_id)
    env.notices.clear()
    r = await _send_unknown(env, approval_id, reaches_anchor=True)
    assert r.json()["data"]["reversal"]["state"] == "sending"
    assert _row(env, report_id).status is TransferReportStatus.open

    env.clock["now"] += timedelta(minutes=10)
    await env.money.settle(_reversal_row(env).id)
    assert _reversal_row(env).status is BookStatus.completed
    report = _row(env, report_id)
    assert report.status is TransferReportStatus.resolved
    assert report.resolution_code == "forced_reversal"
    assert env.db.query(WalletHold).one().released_at is not None
    assert "transfer_return_debited" in _events(env, env.b)
    assert _wallet(env, env.b).balance == Decimal("100.00")


@pytest.mark.asyncio
async def test_late_completion_after_the_sweep_closed_it(env):
    report_id = _report(env)
    approval_id = await _request(env, report_id)
    await _send_unknown(env, approval_id, reaches_anchor=True)
    row = _reversal_row(env)
    lookup = env.fake.get_transfer_by_reference

    async def blind(reference):
        return None

    env.fake.get_transfer_by_reference = blind
    env.clock["now"] += timedelta(minutes=10)
    await env.money.settle(row.id)
    assert _reversal_row(env).status is BookStatus.failed

    env.fake.get_transfer_by_reference = lookup
    await env.money.revisit_failed_transfer(row.id, env.clock["now"])
    assert _reversal_row(env).status is BookStatus.completed
    assert _row(env, report_id).status is TransferReportStatus.resolved
    assert _wallet(env, env.a).balance == Decimal("5000.00")


@pytest.mark.asyncio
async def test_a_failed_attempt_anchor_still_shows_as_live_is_refused(env):
    report_id = _report(env)
    approval_id = await _request(env, report_id)
    env.fake.freeze(DEP_B)
    assert (await _approve(env, approval_id)).status_code == 200
    env.fake.unfreeze(DEP_B)
    second = await _request(env, report_id, note="try again")
    reference = f"{_reversal_row(env).base_reference}-a1"
    env.fake._transfers[reference] = env.fake._transfers[reference].model_copy(
        update={"status": "PENDING"}
    )
    assert _err(await _approve(env, second))[:2] == (409, "RECALL_PREVIOUS_UNCONFIRMED")
    assert env.db.query(TransferReversal).count() == 1


@pytest.mark.asyncio
async def test_payment_in_progress_blocks_the_approval(env):
    report_id = _report(env)
    approval_id = await _request(env, report_id)
    async with env.money.money_lock(env.b):
        r = await _approve(env, approval_id)
    assert _err(r)[:2] == (409, "PAYMENT_IN_PROGRESS")
    assert _returns(env) == []


# ── returns are not payments ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reversal_is_left_out_of_limits_recents_and_rules(env):
    report_id = _report(env)
    approval_id = await _request(env, report_id)
    assert (await _approve(env, approval_id)).status_code == 200
    b = env.db.get(User, env.b)
    assert OutboundLimitService(env.db).spent_today(env.b) == Decimal("0")
    assert RecentRecipientsService(env.db, env.redis).recent(b, 10) == []
    now = datetime.now(UTC)
    events = load_events(env.db, [env.a, env.b], now - timedelta(days=1), now + timedelta(days=1))
    assert all(not is_return(e.reference) for found in events.values() for e in found)
    assert len(events[env.a]) == 1 and len(events[env.b]) == 1
    assert first_paid(env.db, env.b, [f"user:{env.a}"]) == {}
    (returned,) = _returns(env)
    assert is_transfer_to_someone_else(env.db, b, returned) is False
    # A return can never itself be reported into another reversal.
    (debit,) = _returns(env)
    again = _report(env, env.b, debit.reference)
    r = await _decide(env, again)
    assert _err(r) == (409, "RECALL_NOT_POSSIBLE", {"reason": "already_a_return"})


# ── never recover the same money twice ──────────────────────────────────────


def _balance(env, user_id, naira: str) -> None:
    env.db.query(Wallet).filter_by(user_id=user_id).update({"balance": Decimal(naira)})
    env.db.commit()
    deposit = DEP_A if user_id == env.a else DEP_B
    env.fake.set_balance(deposit, int(Decimal(naira) * 100))


async def _send(env, sender, recipient, amount: str, key: str) -> str:
    result = await env.money.send_p2p(
        sender_id=sender,
        recipient_id=recipient,
        amount=Decimal(amount),
        narration=None,
        idem_key=key,
    )
    return result.tx_reference


async def _detail(env, report_id, name="c1") -> dict:
    await _as(env, name)
    r = await env.client.get(f"{BASE}/{report_id}")
    assert r.status_code == 200, r.text
    return r.json()["data"]


ALREADY_RETURNED = (409, "RECALL_NOT_POSSIBLE", {"reason": "already_returned"})
ALREADY_REFUNDED = (409, "RECALL_NOT_POSSIBLE", {"reason": "already_refunded"})


@pytest.mark.asyncio
async def test_a_voluntarily_returned_transfer_cannot_be_recovered_again(env):
    _balance(env, env.b, "3100.00")
    first = _report(env)
    back = await _send(env, env.b, env.a, "1000.00", "k2")
    r = await _decide(env, first, code="returned_by_recipient", return_reference=back)
    assert r.status_code == 200, r.text

    second = _report(env)
    _enable(env)
    assert _err(await _decide(env, second)) == ALREADY_RETURNED
    assert _err(await _hold(env, second)) == ALREADY_RETURNED
    assert _returns(env) == [] and env.db.query(WalletHold).count() == 0

    data = await _detail(env, second)
    assert data["recall"]["blocked_reason"] == "already_returned"
    assert data["recall"]["sent_back_amount"] == "1000.00"
    assert data["recall"]["recoverable_amount"] == "0.00"
    assert data["recall"]["recipient_can_cover"] is False
    (earlier,) = data["earlier_reports"]
    assert earlier["id"] == first and earlier["created_at"]
    assert earlier["status"] == "resolved"
    assert earlier["resolution_code"] == "returned_by_recipient"


@pytest.mark.asyncio
async def test_money_sent_back_after_the_request_stops_the_approval(env):
    """No decision links it: the transfer back counts by itself."""
    _balance(env, env.b, "3100.00")
    report_id = _report(env)
    approval_id = await _request(env, report_id)
    await _send(env, env.b, env.a, "1000.00", "k2")
    assert _err(await _approve(env, approval_id)) == ALREADY_RETURNED
    assert _returns(env) == []
    assert env.db.get(AdminApproval, UUID(approval_id)).status == "pending"


@pytest.mark.asyncio
async def test_money_sent_back_in_part_caps_the_hold_and_the_reversal(env):
    _balance(env, env.b, "3100.00")
    report_id = _report(env)
    stale = await _request(env, report_id)
    await _send(env, env.b, env.a, "400.00", "k2")
    over = (409, "RECALL_AMOUNT_TOO_HIGH", {"recoverable": "600.00"})
    assert _err(await _approve(env, stale)) == over
    headers = await _as(env, "c2")
    r = await env.client.post(
        f"{APPROVALS}/{stale}/reject", json={"reason": "part came back"}, headers=headers
    )
    assert r.status_code == 200, r.text

    assert _err(await _hold(env, report_id, amount="700.00")) == over
    r = await _hold(env, report_id)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["hold"]["amount"] == "600.00"
    assert _err(await _decide(env, report_id, amount="600.01")) == over
    approval_id = await _request(env, report_id, note="the rest")
    assert env.db.get(AdminApproval, UUID(approval_id)).payload["amount"] == "600.00"
    r = await _approve(env, approval_id)
    assert r.status_code == 200, r.text
    # 3100 - 400 sent back - 600 reversed.
    assert _wallet(env, env.b).balance == Decimal("2100.00")


@pytest.mark.asyncio
async def test_a_return_linked_to_another_transfer_does_not_count(env):
    _balance(env, env.b, "3100.00")
    other_original = await _send(env, env.a, env.b, "1000.00", "k2")
    mine = _report(env)
    theirs = _report(env, env.a, other_original)
    back = await _send(env, env.b, env.a, "1000.00", "k3")
    r = await _decide(env, theirs, code="returned_by_recipient", return_reference=back)
    assert r.status_code == 200, r.text

    _enable(env)
    data = await _detail(env, mine)
    assert data["recall"]["sent_back_amount"] == "0.00"
    assert data["recall"]["reversible"] is True and data["earlier_reports"] == []
    assert (await _decide(env, mine)).status_code == 202


@pytest.mark.asyncio
async def test_an_untied_payment_back_blocks_both_until_an_admin_ties_it(env):
    """Two mistaken transfers, one sent back: we do not guess which one."""
    _balance(env, env.b, "3100.00")
    second_original = await _send(env, env.a, env.b, "1000.00", "k2")
    first = _report(env)
    second = _report(env, env.a, second_original)
    back = await _send(env, env.b, env.a, "1000.00", "k3")
    _enable(env)

    for report_id in (first, second):
        assert _err(await _decide(env, report_id)) == ALREADY_RETURNED
    data = await _detail(env, second)
    (payment,) = data["recall"]["sent_back_payments"]
    assert (payment["reference"], payment["amount"]) == (back, "1000.00")

    r = await _decide(env, first, code="returned_by_recipient", return_reference=back)
    assert r.status_code == 200, r.text
    data = await _detail(env, second)
    assert data["recall"]["sent_back_payments"] == []
    assert data["recall"]["recoverable_amount"] == "1000.00"
    assert (await _decide(env, second)).status_code == 202


@pytest.mark.asyncio
async def test_a_refunded_transfer_cannot_be_recovered(env):
    mine = _report(env)
    theirs = _report(env, env.b, _recipient_reference(env))
    approval_id = await _request(env, mine)
    r = await _decide(env, theirs, code="refunded_by_us")
    assert r.status_code == 200, r.text

    assert _err(await _approve(env, approval_id)) == ALREADY_REFUNDED
    again = _report(env, env.b, _recipient_reference(env))
    assert _err(await _decide(env, again)) == ALREADY_REFUNDED
    assert _err(await _hold(env, again)) == ALREADY_REFUNDED
    assert _returns(env) == []


@pytest.mark.asyncio
async def test_a_refund_on_a_money_request_report_blocks_the_transfer(env):
    req = MoneyRequest(
        requester_id=env.b,
        payee_id=env.a,
        amount=NAIRA,
        status=MoneyRequestStatus.paid,
        expires_at=datetime.now(UTC) + timedelta(days=1),
        pay_transaction_id=env.original_id,
    )
    env.db.add(req)
    env.db.flush()
    env.db.add(
        TransferReport(
            reporter_user_id=env.a,
            money_request_id=req.id,
            reason=TransferReportReason.wrong_person,
            status=TransferReportStatus.resolved,
            resolution_code="refunded_by_us",
        )
    )
    env.db.commit()
    _enable(env)
    assert _err(await _decide(env, _report(env))) == ALREADY_REFUNDED


# ── only a failure Anchor told us about may be retried at once ──────────────


@pytest.mark.asyncio
async def test_pending_then_absent_is_not_retried_early(env):
    """The reviewer's probe: PENDING at Anchor, then a lookup that finds nothing."""
    _balance(env, env.b, "3100.00")
    report_id = _report(env)
    approval_id = await _request(env, report_id)
    create, lookup = env.fake.create_book_transfer, env.fake.get_transfer_by_reference

    async def pending(**kwargs):
        sent = (await create(**kwargs)).model_copy(update={"status": "PENDING"})
        env.fake._transfers[kwargs["reference"]] = sent
        return sent

    async def blind(reference):
        return None

    env.fake.create_book_transfer = pending
    r = await _approve(env, approval_id)
    assert r.json()["data"]["reversal"]["state"] == "sending"
    env.fake.create_book_transfer = create
    env.fake.get_transfer_by_reference = blind
    env.clock["now"] += timedelta(minutes=10)
    await env.money.settle(_reversal_row(env).id)
    row = _reversal_row(env)
    assert (row.status, row.failure_reason) == (BookStatus.failed, "not_found")
    assert row.anchor_transfer_id is not None

    unconfirmed = (409, "RECALL_NOT_POSSIBLE", {"reason": "previous_attempt_unconfirmed"})
    assert _err(await _decide(env, report_id, note="again")) == unconfirmed
    assert len(_returns(env)) == 1

    # Past the window it may be asked, but Anchor still showing it refuses.
    env.db.query(TransferReversal).update({"created_at": datetime.now(UTC) - timedelta(hours=25)})
    env.db.commit()
    env.fake.get_transfer_by_reference = lookup
    second = await _request(env, report_id, note="a day later")
    assert _err(await _approve(env, second))[:2] == (409, "RECALL_PREVIOUS_UNCONFIRMED")


@pytest.mark.asyncio
async def test_a_blind_lookup_does_not_confirm_a_recent_failure(env):
    report_id = _report(env)
    first = await _request(env, report_id)
    env.fake.freeze(DEP_B)
    assert (await _approve(env, first)).status_code == 200
    env.fake.unfreeze(DEP_B)
    second = await _request(env, report_id, note="again")

    async def blind(reference):
        return None

    env.fake.get_transfer_by_reference = blind
    assert _err(await _approve(env, second))[:2] == (409, "RECALL_PREVIOUS_UNCONFIRMED")
    assert env.db.query(TransferReversal).count() == 1


@pytest.mark.asyncio
async def test_a_send_that_never_left_us_is_retried_at_once(env):
    report_id = _report(env)
    first = await _request(env, report_id)
    lookup = env.fake.get_transfer_by_reference

    async def down(reference):
        raise AnchorUnavailable(503, "x")

    env.fake.get_transfer_by_reference = down
    r = await _approve(env, first)
    env.fake.get_transfer_by_reference = lookup
    assert r.json()["data"]["reversal"]["state"] == "failed"
    assert _reversal_row(env).failure_reason == "not_sent"

    second = await _request(env, report_id, note="again")
    r = await _approve(env, second)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["reversal"]["state"] == "completed"


# ── after the approval has committed ────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_completion_error_after_approval_answers_sending(env, monkeypatch):
    report_id = _report(env)
    approval_id = await _request(env, report_id)

    def boom(*args):
        raise RuntimeError("deadlock detected")

    monkeypatch.setattr(recall_reversal, "complete_reversal", boom)
    r = await _approve(env, approval_id)
    monkeypatch.undo()
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "executed"
    assert r.json()["data"]["reversal"]["state"] == "sending"
    assert _row(env, report_id).status is TransferReportStatus.open
    assert _wallet(env, env.b).balance == Decimal("1100.00")

    env.clock["now"] += timedelta(minutes=10)
    await env.money.settle(_reversal_row(env).id)
    assert _reversal_row(env).status is BookStatus.completed
    assert _row(env, report_id).status is TransferReportStatus.resolved
    assert _wallet(env, env.b).balance == Decimal("100.00") and _anchor_books(env) == 1


@pytest.mark.asyncio
async def test_a_retired_attempt_that_lands_alerts_ops(env, monkeypatch):
    monkeypatch.setattr(settings, "OPS_ALERT_EMAIL", "ops@timp.test")
    _balance(env, env.b, "5000.00")
    report_id = _report(env)
    first = await _request(env, report_id)
    await _send_unknown(env, first, reaches_anchor=True)
    old_row = _reversal_row(env).id
    lookup = env.fake.get_transfer_by_reference

    async def blind(reference):
        return None

    env.fake.get_transfer_by_reference = blind
    env.clock["now"] += timedelta(minutes=10)
    await env.money.settle(old_row)
    env.db.query(TransferReversal).update({"created_at": datetime.now(UTC) - timedelta(hours=25)})
    env.db.commit()
    second = await _request(env, report_id, note="nothing moved")
    assert (await _approve(env, second)).status_code == 200
    env.fake.get_transfer_by_reference = lookup

    mail = get_fake_singleton()
    mail.sent.clear()
    await env.money.revisit_failed_transfer(old_row, env.clock["now"])
    (alert,) = [m for m in mail.sent if m.to == "ops@timp.test"]
    assert report_id in alert.code_or_body
    assert "Ada" not in alert.code_or_body and "1000.00" not in alert.code_or_body
