"""POST /webhooks/anchor nip.transfer.*: a pointer, confirmed with Anchor, then
settled by settle_nip (phase 6, Task 4, L17)."""
# ruff: noqa: F811 (shared fixtures are imported from the bank service tests)

from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio

from app.db.models._enums import NipStatus, TransactionStatus, TransactionType
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.db.models.webhook_event import WebhookEvent
from app.services import notification_service
from app.services.anchor_money_service import AnchorMoneyService
from app.services.bank_transfer_lookup_service import BeneficiaryRef
from tests.api.test_webhooks_anchor_book import (  # noqa: F401
    MASTER,
    PROBE,
    _flag_and_celery,
    _post,
    _sqlite_real_savepoints,
    client,
    errors,
    fake,
    notified,
)
from tests.services.test_anchor_money_service_bank import ACCT_NAME, ACCT_NO, DEP_A, _mk_user

BEN = BeneficiaryRef(
    bank_code="000014", account_number=ACCT_NO, account_name=ACCT_NAME, bank_name="ACCESS BANK"
)


def _event(transfer_id: str, etype: str, rel="transfer", attrs=None) -> dict:
    # Shape confirmed on staging: relationships.transfer.data.id; the attributes
    # are only createdAt, sessionId and failureReason.
    return {
        "data": {
            "id": f"ev-{uuid4().hex[:8]}",
            "type": etype,
            "attributes": {"createdAt": "2026-12-09T10:00:00", **(attrs or {})},
            "relationships": {rel: {"data": {"id": transfer_id, "type": "NIPTransfer"}}},
        },
        "included": [],
    }


@pytest.fixture
def pushes(monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        notification_service,
        "_dispatch_safely",
        lambda uid, email, ev, ctx: calls.append(ev.value),
    )
    return calls


@pytest_asyncio.fixture
async def sent(db_session, fake, fake_redis):
    fake.add_org_account(MASTER, "MASTER")
    fake.set_balance(DEP_A, 5_000_000)
    db_session.add(AppSetting(key="anchor_bank_out_enabled", value="true"))
    db_session.commit()
    user = _mk_user(db_session, "Ada", "Obi", DEP_A, "5500000001", "50000.00")
    svc = AnchorMoneyService(db_session, fake, fake_redis)
    res = await svc.send_bank_transfer(
        user_id=user.id,
        beneficiary=BEN,
        amount=Decimal("1000.00"),
        narration=None,
        expected_fee=Decimal("0.00"),
        idem_key="k1",
    )
    assert res.outcome.value == "processing"
    db_session.expire_all()
    row = db_session.query(AnchorNipTransfer).one()
    return user, row, fake


def _bal(db, user):
    db.expire_all()
    return db.query(Wallet).filter_by(user_id=user.id).one().balance


def _events(db):
    db.expire_all()
    return db.query(WebhookEvent).filter_by(provider="anchor").all()


@pytest.mark.asyncio
async def test_webhook_is_pointer_fetches_verify(client, db_session, sent, pushes):
    user, row, fake = sent
    fake.settle_nip(row.anchor_transfer_id, "COMPLETED")
    # the payload says failed; Anchor says COMPLETED: the fetched status wins
    ev = _event(row.anchor_transfer_id, "nip.transfer.failed", attrs={"failureReason": "X"})
    assert (await _post(client, ev)).status_code == 200
    db_session.expire_all()
    assert db_session.get(AnchorNipTransfer, row.id).status == NipStatus.successful
    assert _bal(db_session, user) == Decimal("49000.00")
    assert [e.processed for e in _events(db_session)] == [True]
    assert pushes == ["bank_transfer_successful"]


@pytest.mark.asyncio
async def test_webhook_failed_refunds_and_tolerates_nip_transfer_relationship(
    client, db_session, sent, pushes
):
    user, row, fake = sent
    fake.settle_nip(row.anchor_transfer_id, "FAILED", "SYSTEM_UNAVAILABLE")
    ev = _event(row.anchor_transfer_id, "nip.transfer.failed", rel="nipTransfer")
    await _post(client, ev)
    assert _bal(db_session, user) == Decimal("50000.00")
    assert pushes == ["bank_transfer_failed"]


@pytest.mark.asyncio
async def test_webhook_pending_retries(client, db_session, sent, pushes):
    user, row, fake = sent
    await _post(client, _event(row.anchor_transfer_id, "nip.transfer.successful"))
    (we,) = _events(db_session)
    assert we.processed is False and we.attempts == 1
    assert db_session.get(AnchorNipTransfer, row.id).status == NipStatus.pending
    assert pushes == []


@pytest.mark.asyncio
async def test_webhook_unknown_transfer_unmatched_alert_no_money(
    client, db_session, sent, errors
):
    user, row, fake = sent
    t = await fake.create_nip_transfer(
        source_account_id=DEP_A,
        counterparty_id="cp-x",
        amount_kobo=5_000,
        reference="dashboard-made-1",
        reason="x",
    )
    before = _bal(db_session, user)
    await _post(client, _event(t.id, "nip.transfer.successful"))
    assert any("anchor_nip_unmatched" in line for line in errors)
    assert _bal(db_session, user) == before
    assert [e.processed for e in _events(db_session)] == [True]


@pytest.mark.asyncio
async def test_webhook_probe_account_transfer_is_ignored_quietly(
    client, db_session, sent, errors
):
    user, row, fake = sent
    fake.set_balance(PROBE, 500_000)
    t = await fake.create_nip_transfer(
        source_account_id=PROBE,
        counterparty_id="cp-x",
        amount_kobo=5_000,
        reference="probe-1",
        reason="x",
    )
    await _post(client, _event(t.id, "nip.transfer.successful"))
    assert not any("anchor_nip_unmatched" in line for line in errors)
    assert [e.processed for e in _events(db_session)] == [True]


@pytest.mark.asyncio
async def test_webhook_races_sync_response_settles_once(client, db_session, sent, pushes):
    user, row, fake = sent
    done = fake.settle_nip(row.anchor_transfer_id, "COMPLETED")
    # the sync path (the create answering COMPLETED) settles first
    AnchorMoneyService(db_session, fake, None).settle_nip(row.id, done)
    for _ in range(2):
        await _post(client, _event(row.anchor_transfer_id, "nip.transfer.successful"))
    assert _bal(db_session, user) == Decimal("49000.00")
    assert pushes == ["bank_transfer_successful"]
    db_session.expire_all()
    tx = db_session.query(Transaction).filter_by(type=TransactionType.bank_transfer).one()
    assert tx.status == TransactionStatus.success


@pytest.mark.asyncio
async def test_initiated_is_stored_never_handled(client, db_session, sent, pushes):
    user, row, fake = sent
    await _post(client, _event(row.anchor_transfer_id, "nip.transfer.initiated"))
    (we,) = _events(db_session)
    assert we.processed is False and pushes == []
