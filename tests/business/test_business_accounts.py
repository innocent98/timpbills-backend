"""Task B7: the business account and its receive only ledger.

Decision B8: a business's money lives in its own Anchor CURRENT account and
ledger, never in the owner's wallet. Decision B9: nothing moves money out of
it. Placeholder identity numbers only.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_db, require_full_auth_gates
from app.core.limiter import limiter
from app.db.models.app_setting import AppSetting
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models.business_verification_event import BusinessVerificationEvent
from app.db.models.wallet import Wallet
from app.integrations.anchor.errors import AnchorUnavailable
from app.integrations.anchor.fake_business import reset_fake_business_anchor
from app.main import app
from app.services import anchor_freeze_service, business_account_service
from app.services import business_events as be
from app.services.business_account_service import (
    OPEN_CLAIM_TTL,
    BusinessAccountService,
    account_for,
    credit,
    due_for_account_open,
    ledger_total,
)
from app.services.business_kyb import BusinessKybService
from app.workers.tasks import business_tasks
from tests.business._factories import make_eligible_owner
from tests.business.test_business_kyb import _ready

ROOT = Path(__file__).resolve().parents[2]


def _on(db, key="business_enabled", value="true"):
    db.merge(AppSetting(key=key, value=value))
    db.commit()


@pytest.fixture
def fake():
    return reset_fake_business_anchor()


@pytest.fixture
def alerts(monkeypatch):
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(
        anchor_freeze_service, "ops_alert", lambda kind, uid, detail="": seen.append((kind, detail))
    )
    return seen


async def _verified(db, fake) -> Business:
    b = _ready(db)
    b = await BusinessKybService(db, fake).send_to_anchor(b.id)
    assert b.status == "verified"
    return b


def _creates(fake) -> int:
    return [c[0] for c in fake.calls].count("create_current_account")


async def _active(db, fake) -> tuple[Business, BusinessAccount]:
    b = await _verified(db, fake)
    account = await BusinessAccountService(db, fake).open_account(b.id)
    assert account is not None
    db.refresh(b)
    return b, account


# ── opening ──────────────────────────────────────────────────────────────


async def test_account_opened_only_after_verified(db_session, fake):
    b = _ready(db_session)  # in_review: compliance has not even approved
    svc = BusinessAccountService(db_session, fake)
    assert await svc.open_account(b.id) is None
    assert due_for_account_open(db_session) == []
    assert _creates(fake) == 0 and account_for(db_session, b.id) is None

    b = await BusinessKybService(db_session, fake).send_to_anchor(b.id)
    assert b.status == "verified"
    assert due_for_account_open(db_session) == [b.id]
    account = await svc.open_account(b.id)
    db_session.refresh(b)
    assert account is not None and b.status == "active"
    assert account.status == "active" and account.balance == Decimal("0.00")
    assert re.fullmatch(r"\*{6}\d{4}", account.account_number_masked)
    assert b.account_open_started_at is None
    last = (
        db_session.query(BusinessVerificationEvent)
        .filter_by(business_id=b.id)
        .order_by(BusinessVerificationEvent.created_at.desc(), BusinessVerificationEvent.id)
        .first()
    )
    assert (last.from_status, last.to_status, last.actor_type, last.reason_code) == (
        "verified",
        "active",
        "system",
        "account_opened",
    )
    # Opening again changes nothing.
    assert (await svc.open_account(b.id)).id == account.id
    assert _creates(fake) == 1
    assert due_for_account_open(db_session) == []


@pytest.mark.parametrize("status", ["kyb_submitted", "awaiting_documents", "kyb_manual_review"])
async def test_no_account_while_kyb_in_flight(db_session, fake, status):
    b = await _verified(db_session, fake)
    b.status = status  # state forced for the test; Anchor already knows the customer
    db_session.commit()
    assert await BusinessAccountService(db_session, fake).open_account(b.id) is None
    assert _creates(fake) == 0


async def test_open_account_idempotent_after_timeout(db_session, fake, monkeypatch):
    b = await _verified(db_session, fake)
    real = fake.create_current_account
    landed: list[str] = []

    async def timed_out(customer_id):
        created = await real(customer_id)  # Anchor made it ...
        landed.append(created.id)
        raise AnchorUnavailable(0, "ReadTimeout")  # ... but we never heard back

    monkeypatch.setattr(fake, "create_current_account", timed_out)
    svc = BusinessAccountService(db_session, fake)
    assert await svc.open_account(b.id) is None
    db_session.refresh(b)
    assert b.status == "verified" and b.account_open_started_at is None  # claim released
    assert account_for(db_session, b.id) is None

    monkeypatch.setattr(fake, "create_current_account", real)
    account = await svc.open_account(b.id)
    assert account is not None and account.anchor_deposit_account_id == landed[0]
    assert re.fullmatch(r"\*{6}\d{4}", account.account_number_masked)
    # Adopted, not created again: Anchor holds exactly one account.
    assert len(await fake.list_customer_deposit_accounts(b.anchor_customer_id)) == 1
    assert db_session.query(BusinessAccount).count() == 1


async def test_open_refused_while_another_open_holds_the_claim(db_session, fake):
    b = await _verified(db_session, fake)
    b.account_open_started_at = datetime.now(UTC)
    db_session.commit()
    svc = BusinessAccountService(db_session, fake)
    assert await svc.open_account(b.id) is None
    assert _creates(fake) == 0
    # A claim older than the TTL is a crashed worker: taken over.
    b.account_open_started_at = datetime.now(UTC) - OPEN_CLAIM_TTL - timedelta(seconds=1)
    db_session.commit()
    assert await svc.open_account(b.id) is not None
    assert _creates(fake) == 1


async def test_failed_open_never_frees_a_claim_taken_over(db_session, fake, monkeypatch):
    """A worker that outlived the TTL fails: it must not free the new claim."""
    b = await _verified(db_session, fake)
    later_claim = datetime.now(UTC) + timedelta(minutes=11)

    async def taken_over_then_fail(customer_id):
        db_session.execute(
            Business.__table__.update()
            .where(Business.id == b.id)
            .values(account_open_started_at=later_claim)
        )
        db_session.commit()
        raise AnchorUnavailable(503, "unavailable")

    monkeypatch.setattr(fake, "list_customer_deposit_accounts", taken_over_then_fail)
    assert await BusinessAccountService(db_session, fake).open_account(b.id) is None
    db_session.expire_all()
    still = db_session.get(Business, b.id).account_open_started_at
    assert still is not None and still.replace(tzinfo=UTC) == later_claim


async def test_second_anchor_account_after_takeover_is_alerted(
    db_session, fake, alerts, monkeypatch
):
    """Another worker recorded an account meanwhile: ours is not dropped silently."""
    b = await _verified(db_session, fake)
    real = fake.create_current_account

    async def other_worker_records_first(customer_id):
        other = await real(customer_id)
        db_session.add(
            BusinessAccount(
                business_id=b.id,
                anchor_deposit_account_id=other.id,
                account_number_masked="******0001",
            )
        )
        db_session.commit()
        return await real(customer_id)

    monkeypatch.setattr(fake, "create_current_account", other_worker_records_first)
    account = await BusinessAccountService(db_session, fake).open_account(b.id)
    assert account is not None and db_session.query(BusinessAccount).count() == 1
    assert [k for k, _ in alerts] == ["business_account_duplicate_at_anchor"]
    assert "unrecorded=" in alerts[0][1]


async def test_adoption_prefers_an_active_account(db_session, fake, monkeypatch):
    from app.integrations.anchor.schemas import DepositAccount

    b = await _verified(db_session, fake)
    created = await fake.create_current_account(b.anchor_customer_id)

    async def two(customer_id):
        return [
            DepositAccount(id="anc_acc_closed", account_name="X", status="CLOSED"),
            DepositAccount(id=created.id, account_name="X", status="ACTIVE"),
        ]

    monkeypatch.setattr(fake, "list_customer_deposit_accounts", two)
    account = await BusinessAccountService(db_session, fake).open_account(b.id)
    assert account.anchor_deposit_account_id == created.id


async def test_open_records_account_when_business_moved_on(db_session, fake, alerts, monkeypatch):
    """Closed while Anchor was opening: the account is recorded, not lost."""
    b = await _verified(db_session, fake)
    real = fake.create_current_account

    async def close_meanwhile(customer_id):
        db_session.execute(
            Business.__table__.update().where(Business.id == b.id).values(status="closed")
        )
        db_session.commit()
        return await real(customer_id)

    monkeypatch.setattr(fake, "create_current_account", close_meanwhile)
    account = await BusinessAccountService(db_session, fake).open_account(b.id)
    db_session.refresh(b)
    assert account is not None and b.status == "closed"
    assert [k for k, _ in alerts] == ["business_account_opened_after_move"]


async def test_anchor_kyc_not_complete_leaves_business_verified(db_session, fake):
    b = await _verified(db_session, fake)
    row = fake._customer(b.anchor_customer_id)
    row["status"] = "manual_review"  # Anchor's side not approved yet
    fake._save(b.anchor_customer_id, row)
    assert await BusinessAccountService(db_session, fake).open_account(b.id) is None
    db_session.refresh(b)
    assert b.status == "verified" and b.account_open_started_at is None


# ── wiring ───────────────────────────────────────────────────────────────


async def test_sweep_opens_accounts_for_verified_businesses(db_session, fake, monkeypatch):
    monkeypatch.setattr(business_tasks, "select_anchor_business_client", lambda db: fake)
    b = await _verified(db_session, fake)
    assert await business_tasks.sweep(db_session) == 0  # nothing due for a KYB read
    assert db_session.query(BusinessAccount).count() == 0  # switched off: nothing at all
    _on(db_session)
    await business_tasks.sweep(db_session)
    db_session.refresh(b)
    assert b.status == "active" and account_for(db_session, b.id) is not None


async def test_kyb_send_task_opens_the_account(db_session, fake, monkeypatch):
    monkeypatch.setattr(business_tasks, "select_anchor_business_client", lambda db: fake)
    monkeypatch.setattr(
        BusinessKybService, "approved_this_round", lambda self, b: True, raising=True
    )
    _on(db_session)
    b = _ready(db_session)
    assert await business_tasks.run_kyb_send(db_session, b.id) == "sent"
    db_session.refresh(b)
    assert b.status == "active" and account_for(db_session, b.id) is not None


async def test_business_webhook_opens_the_account(db_session, fake, monkeypatch):
    monkeypatch.setattr(be, "select_anchor_business_client", lambda db: fake)
    _on(db_session)
    b = await _verified(db_session, fake)
    await be.handle_business_event(db_session, b, event_type="customer.identification.approved")
    db_session.refresh(b)
    assert b.status == "active" and account_for(db_session, b.id) is not None


# ── ledger ───────────────────────────────────────────────────────────────


async def test_ledger_append_only_and_balance_matches_sum(db_session, fake):
    b, account = await _active(db_session, fake)
    payer = make_eligible_owner(db_session, bvn="22200000099")
    wallet_before = db_session.query(Wallet).filter_by(user_id=b.owner_user_id).one().balance
    tx1, tx2 = uuid.uuid4(), uuid.uuid4()
    first = credit(
        db_session,
        account_id=account.id,
        amount=Decimal("1500.00"),
        source="merchant_qr",
        payer_user_id=payer.id,
        payer_transaction_id=tx1,
        anchor_transfer_id="anc_bt_1",
    )
    credit(
        db_session,
        account_id=account.id,
        amount=Decimal("250.50"),
        source="merchant_qr",
        payer_user_id=payer.id,
        payer_transaction_id=tx2,
    )
    db_session.commit()
    db_session.refresh(account)
    assert account.balance == Decimal("1750.50") == ledger_total(db_session, account.id)

    # A replayed completion credits nothing and returns the first entry.
    again = credit(
        db_session,
        account_id=account.id,
        amount=Decimal("1500.00"),
        source="merchant_qr",
        payer_user_id=payer.id,
        payer_transaction_id=tx1,
    )
    db_session.commit()
    db_session.refresh(account)
    assert again.id == first.id and account.balance == Decimal("1750.50")
    assert db_session.query(BusinessLedgerEntry).count() == 2

    # The same payment with other details is a bug, not a replay.
    with pytest.raises(ValueError, match="different details"):
        credit(
            db_session,
            account_id=account.id,
            amount=Decimal("1.00"),
            source="merchant_qr",
            payer_user_id=payer.id,
            payer_transaction_id=tx1,
        )
    db_session.rollback()
    with pytest.raises(ValueError, match="different details"):
        credit(
            db_session,
            account_id=account.id,
            amount=Decimal("1500.00"),
            source="merchant_qr",
            payer_user_id=payer.id,
            payer_transaction_id=tx1,
            anchor_transfer_id="anc_bt_other",
        )
    db_session.rollback()
    for amount, source in ((Decimal("0"), "merchant_qr"), (Decimal("5"), "owner_topup")):
        with pytest.raises(ValueError):
            credit(
                db_session,
                account_id=account.id,
                amount=amount,
                source=source,
                payer_user_id=payer.id,
                payer_transaction_id=uuid.uuid4(),
            )
        db_session.rollback()
    # The owner's personal wallet never moved (Review Focus 3).
    assert db_session.query(Wallet).filter_by(user_id=b.owner_user_id).one().balance == (
        wallet_before
    )


async def test_ledger_refuses_an_out_entry_at_the_database(db_session, fake):
    _b, account = await _active(db_session, fake)
    db_session.add(
        BusinessLedgerEntry(
            business_account_id=account.id,
            direction="out",
            amount=Decimal("10.00"),
            source="merchant_qr",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


# ── reconcile ────────────────────────────────────────────────────────────


async def test_nightly_ledger_reconcile_alerts_on_drift(db_session, fake, alerts):
    _b, account = await _active(db_session, fake)
    credit(
        db_session,
        account_id=account.id,
        amount=Decimal("1000.00"),
        source="merchant_qr",
        payer_user_id=None,
        payer_transaction_id=uuid.uuid4(),
    )
    db_session.commit()
    fake.credit_account(account.anchor_deposit_account_id, 100_000)
    svc = BusinessAccountService(db_session, fake)
    later = datetime.now(UTC) + timedelta(hours=1)

    # A fresh credit may not show at Anchor yet: no Anchor read.
    now_result = await svc.reconcile()
    assert now_result.skipped == 1 and alerts == []

    clean = await svc.reconcile(now=later)
    assert (clean.checked, clean.ledger_drift, clean.anchor_drift) == (1, 0, 0) and alerts == []

    # Mirror no longer equals the ledger.
    account.balance = Decimal("1200.00")
    db_session.commit()
    drift = await svc.reconcile(now=later)
    assert drift.ledger_drift == 1
    assert alerts[-1][0] == "business_ledger_drift"
    assert "mirror_kobo=120000 ledger_kobo=100000" in alerts[-1][1]
    assert db_session.get(BusinessAccount, account.id).balance == Decimal("1200.00")  # not repaired

    # Mirror equals the ledger, but Anchor holds something else.
    account.balance = Decimal("1000.00")
    db_session.commit()
    fake.credit_account(account.anchor_deposit_account_id, 5_000)
    anchor = await svc.reconcile(now=later)
    assert anchor.anchor_drift == 1 and alerts[-1][0] == "business_anchor_drift"
    assert "anchor_kobo=105000 mirror_kobo=100000" in alerts[-1][1]


def test_reconcile_is_scheduled_nightly():
    from app.workers.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["reconcile-business-ledgers-daily"]
    assert entry["task"] == "app.workers.tasks.business_tasks.reconcile_business_ledgers"
    assert entry["schedule"].hour == {3} and entry["schedule"].minute == {41}


async def test_reconcile_task_runs_with_switches_off(db_session, fake, alerts, monkeypatch):
    monkeypatch.setattr(business_tasks, "select_anchor_business_client", lambda db: fake)
    _b, account = await _active(db_session, fake)
    account.balance = Decimal("5.00")
    db_session.commit()
    out = await business_tasks.reconcile(db_session)
    assert out["ledger_drift"] == 1 and alerts[-1][0] == "business_ledger_drift"


# ── no money out (Decision B9) ───────────────────────────────────────────

# Every write route that touches a business today. None moves money; a new
# one must be added here on purpose, after checking it moves none.
KNOWN_BUSINESS_WRITES = {
    ("POST", "/api/v1/businesses"),
    ("PATCH", "/api/v1/businesses/{business_id}"),
    ("POST", "/api/v1/businesses/{business_id}/officers"),
    ("PATCH", "/api/v1/businesses/{business_id}/officers/{officer_id}"),
    ("DELETE", "/api/v1/businesses/{business_id}/officers/{officer_id}"),
    ("POST", "/api/v1/businesses/{business_id}/documents"),
    ("POST", "/api/v1/businesses/{business_id}/submit"),
}
_MONEY_WORDS = re.compile(
    r"debit|withdraw|payout|pay_out|settle|transfer_out|send_money|refund|reverse", re.I
)


def test_no_money_out_path_exists():
    writes = {
        (method, route.path)
        for route in app.routes
        for method in getattr(route, "methods", None) or ()
        if method in {"POST", "PUT", "PATCH", "DELETE"}
        and re.search(r"/businesses(/|$)", getattr(route, "path", ""))
        and "/admin/" not in route.path
    }
    assert writes == KNOWN_BUSINESS_WRITES
    admin_writes = [
        route.path
        for route in app.routes
        if "/admin/businesses" in getattr(route, "path", "")
        and set(getattr(route, "methods", None) or ()) & {"POST", "PUT", "PATCH", "DELETE"}
    ]
    assert admin_writes and not [p for p in admin_writes if _MONEY_WORDS.search(p)]
    # The account service offers only credit.
    public = [n for n in dir(business_account_service) if not n.startswith("_")]
    assert not [n for n in public if _MONEY_WORDS.search(n)]
    # No code anywhere lowers a business account balance.
    offenders = []
    for path in (ROOT / "app").rglob("*.py"):
        source = path.read_text()
        if "BusinessAccount" not in source and "business_account" not in source:
            continue
        if re.search(r"balance\s*=\s*[^\n]*balance\)?\s*-|balance\s*-=", source):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == [], offenders


# ── API ──────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def api(db_session):
    state: dict = {}

    def _db():
        yield db_session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_full_auth_gates] = lambda: state["user"]
    limiter.enabled = False
    _on(db_session)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            c.state = state  # type: ignore[attr-defined]
            yield c
    finally:
        limiter.enabled = True
        app.dependency_overrides.clear()


async def test_account_endpoint(db_session, fake, api):
    b = await _verified(db_session, fake)
    from app.db.models.user import User

    owner = db_session.get(User, b.owner_user_id)
    api.state["user"] = owner
    url = f"/api/v1/businesses/{b.id}/account"
    r = await api.get(url)
    assert r.status_code == 404 and r.json()["error"]["code"] == "BUSINESS_ACCOUNT_NOT_OPEN"

    account = await BusinessAccountService(db_session, fake).open_account(b.id)
    credit(
        db_session,
        account_id=account.id,
        amount=Decimal("99.5"),
        source="merchant_qr",
        payer_user_id=None,
        payer_transaction_id=uuid.uuid4(),
    )
    db_session.commit()
    r = await api.get(url)
    assert r.status_code == 200, r.text
    body = r.json()["data"]["account"]
    assert body["balance"] == "99.50" and body["currency"] == "NGN" and body["status"] == "active"
    assert re.fullmatch(r"\*{6}\d{4}", body["account_number_masked"])
    assert account.anchor_deposit_account_id not in r.text

    # Someone else's business answers like a missing one.
    api.state["user"] = make_eligible_owner(db_session, bvn="22200000098")
    r = await api.get(url)
    assert r.status_code == 404 and r.json()["error"]["code"] == "BUSINESS_NOT_FOUND"

    api.state["user"] = owner
    _on(db_session, value="false")
    r = await api.get(url)
    assert r.status_code == 403 and r.json()["error"]["code"] == "FEATURE_DISABLED"
