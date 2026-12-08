import base64
from datetime import date
from uuid import uuid4

from app.core.config import settings
from app.core.pii_crypto import encrypt_pii
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus as S
from app.db.models.user import User
from app.integrations.anchor.fake import FakeAnchorClient
from app.workers.tasks.anchor_tasks import open_anchor_account_impl


async def test_open_account_loops_until_status_stops_changing(db_session, monkeypatch):
    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone="+2348012345678",
        full_name="Ada Obi",
        password_hash="x",
        email_verified=True,
        date_of_birth=date(1990, 1, 1),
        gender="female",
        bvn_ciphertext=encrypt_pii("22222222211"),
    )
    db_session.add(u)
    db_session.commit()
    db_session.add(
        AnchorAccount(
            user_id=u.id,
            status=S.awaiting_bvn,
            attempts=0,
            address_line1="12 Marina Road",
            city="Ikeja",
            state="Lagos",
        )
    )
    db_session.commit()
    status = await open_anchor_account_impl(db_session, u.id, FakeAnchorClient())
    assert status in {s.value for s in S}
    assert status != S.awaiting_bvn.value


async def test_open_task_closes_shared_http_client(monkeypatch):
    from app.workers.tasks import anchor_tasks

    calls = []

    async def fake_shutdown():
        calls.append("closed")

    async def boom(db, user_id, client):
        raise RuntimeError("x")

    monkeypatch.setattr(anchor_tasks, "shutdown_http", fake_shutdown)
    monkeypatch.setattr(anchor_tasks, "open_anchor_account_impl", boom)
    try:
        await anchor_tasks._open_then_close(None, uuid4(), None)
    except RuntimeError:
        pass
    assert calls == ["closed"]


async def test_sweep_task_closes_shared_http_client(monkeypatch):
    from app.workers.tasks import anchor_tasks

    calls = []

    async def fake_shutdown():
        calls.append("closed")

    async def ok(db, scope, service_for):
        return 0

    monkeypatch.setattr(anchor_tasks, "shutdown_http", fake_shutdown)
    monkeypatch.setattr(anchor_tasks, "sweep_anchor_accounts_impl", ok)
    assert await anchor_tasks._sweep_then_close(None, None, None) == 0
    assert calls == ["closed"]


def test_open_task_skips_when_flag_off(monkeypatch):
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)

    def boom(*a, **kw):
        raise AssertionError("must not touch DB or Anchor")

    monkeypatch.setattr(anchor_tasks, "SessionLocal", boom)
    assert anchor_tasks.open_anchor_account(str(uuid4())) is None


def test_sweep_task_skips_when_flag_off(monkeypatch):
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)

    def boom(*a, **kw):
        raise AssertionError("must not touch DB or Anchor")

    monkeypatch.setattr(anchor_tasks, "_session_scope", boom)
    monkeypatch.setattr(anchor_tasks, "sweep_anchor_accounts_impl", boom)
    assert anchor_tasks.sweep_anchor_accounts() == 0


def test_send_book_transfer_task_skipped_when_anchor_disabled(monkeypatch):
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    assert anchor_tasks.send_anchor_book_transfer("00000000-0000-0000-0000-000000000000") is None


def _run_migrate_task(monkeypatch, outcome):
    """Call the migrate task body with the retry and the run mocked."""
    from celery.exceptions import Retry

    from app.integrations.anchor import factory
    from app.workers.tasks import anchor_tasks

    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    monkeypatch.setattr(factory, "select_anchor_client", lambda: object())

    async def fake_run(user_id, client):
        return outcome

    monkeypatch.setattr(anchor_tasks, "_migrate_then_close", fake_run)
    retries: list[dict] = []

    def fake_retry(*, countdown, **kw):
        retries.append({"countdown": countdown, **kw})
        return Retry()

    monkeypatch.setattr(anchor_tasks.migrate_wallet_to_anchor, "retry", fake_retry)
    return anchor_tasks, retries


def test_migrate_task_retries_on_retryable_outcomes(monkeypatch):
    import pytest
    from celery.exceptions import Retry

    for outcome in ("in_flight", "busy", "lock_unavailable", "anchor_rows_open"):
        tasks, retries = _run_migrate_task(monkeypatch, outcome)
        with pytest.raises(Retry):
            tasks.migrate_wallet_to_anchor.run(str(uuid4()))
        assert retries == [{"countdown": 300}]
    assert tasks.migrate_wallet_to_anchor.max_retries == 12


def test_migrate_task_stops_on_other_outcomes(monkeypatch):
    for outcome in ("staged", "completed_zero", "already_migrated", "negative_delta", "not_active"):
        tasks, retries = _run_migrate_task(monkeypatch, outcome)
        assert tasks.migrate_wallet_to_anchor.run(str(uuid4())) == outcome
        assert retries == []
