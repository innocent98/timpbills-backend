"""scripts/simulate_nip_outcome.py: staging only, dry run by default, settles via settle_nip."""

# ruff: noqa: F811, F401
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.core.config import settings
from app.db.models._enums import NipStatus, TransactionStatus, TransactionType
from app.db.models.anchor_nip_transfer import AnchorNipTransfer
from app.db.models.transaction import Transaction
from app.db.models.wallet import Wallet
from app.services.anchor_money_service import AnchorMoneyService
from scripts import simulate_nip_outcome as script
from tests.services.test_anchor_money_service_bank import (
    ACCT_NAME,
    ACCT_NO,
    _bal,
    _enabled,
    _nip,
    _send,
    env,
    logs,
)


@pytest.fixture(autouse=True)
def _quiet_notifications(monkeypatch):
    from app.services import notification_service

    monkeypatch.setattr(notification_service, "_dispatch_safely", lambda *a, **k: None)


async def _accepted(env, amount="1000.00"):
    res = await _send(env, amount)
    assert res.outcome.value == "processing"
    return res.tx_reference


def _run(env, ref, outcome, *, apply=False, environment="staging", sandbox_host=True):
    lines: list[str] = []
    code = script.run(
        env.db,
        env.svc,
        environment=environment,
        reference=ref,
        outcome=outcome,
        apply=apply,
        sandbox_host=sandbox_host,
        out=lines.append,
    )
    return code, "\n".join(lines)


def _snapshot(env):
    env.db.expire_all()
    row = env.db.query(AnchorNipTransfer).one()
    tx = env.db.get(Transaction, row.transaction_id)
    return (_bal(env), row.status, tx.status, dict(tx.meta or {}))


async def test_simulator_refuses_in_production_config(env, monkeypatch):
    ref = await _accepted(env)
    before = _snapshot(env)
    for environment in ("production", "prod", ""):
        code, text = _run(env, ref, "failed", apply=True, environment=environment)
        assert code == script.EXIT_REFUSED
        assert "REFUSED" in text
    assert _snapshot(env) == before
    # The entry point refuses before it opens a session or an Anchor client.
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    import app.db.session as session_mod

    def boom(*a, **k):
        raise AssertionError("session opened")

    monkeypatch.setattr(session_mod, "SessionLocal", boom)
    assert script.main([ref, "failed", "--apply"]) == script.EXIT_REFUSED


async def test_simulator_refuses_when_base_url_not_sandbox(env, monkeypatch):
    ref = await _accepted(env)
    before = _snapshot(env)
    for url in (
        "https://api.getanchor.co",
        "https://api.sandbox.getanchor.co.evil.example",
        "https://evil.example/api.sandbox.getanchor.co",
    ):
        monkeypatch.setattr(settings, "ANCHOR_BASE_URL", url)
        lines: list[str] = []
        code = script.run(
            env.db,
            env.svc,
            environment="staging",
            reference=ref,
            outcome="failed",
            apply=True,
            out=lines.append,
        )
        assert code == script.EXIT_REFUSED, url
        assert "sandbox" in "\n".join(lines)
    assert _snapshot(env) == before
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    assert script.main([ref, "failed", "--apply"]) == script.EXIT_REFUSED


@pytest.mark.parametrize("outcome", ["successful", "failed", "reversed"])
async def test_simulator_dry_run_changes_nothing(env, outcome):
    ref = await _accepted(env)
    before = _snapshot(env)
    code, text = _run(env, ref, outcome)
    assert code == script.EXIT_OK
    assert "dry run" in text and "status: pending" in text
    assert _snapshot(env) == before
    # ids only: last 4 characters of the row id, never names or account numbers
    assert ACCT_NO not in text and ACCT_NAME not in text
    assert str(env.db.query(AnchorNipTransfer).one().id) not in text


async def test_simulator_apply_settles_through_settle_nip(env, monkeypatch):
    calls: list = []
    orig = AnchorMoneyService.settle_nip

    def spy(self, row_id, result):
        calls.append((row_id, result))
        return orig(self, row_id, result)

    monkeypatch.setattr(AnchorMoneyService, "settle_nip", spy)

    # failed: refund of the amount, tx refunded, stamped simulated
    ref = await _accepted(env, "1000.00")
    start = _bal(env) + Decimal("1000.00")
    row_id = _nip(env).id
    code, text = _run(env, ref, "failed", apply=True)
    assert code == script.EXIT_OK, text
    assert len(calls) == 1 and calls[0][0] == row_id
    assert calls[0][1].status == "FAILED" and calls[0][1].kind == "NIP"
    assert calls[0][1].id == _nip(env).anchor_transfer_id
    row = _nip(env)
    assert row.status == NipStatus.failed
    tx = env.db.get(Transaction, row.transaction_id)
    assert tx.status == TransactionStatus.refunded and tx.meta["simulated"] is True
    assert _bal(env) == start
    # a second apply is a noop and moves nothing
    code, text = _run(env, ref, "failed", apply=True)
    assert code == script.EXIT_OK and "already" in text
    assert _bal(env) == start


async def test_simulator_apply_reversed_from_success_refunds_once(env):
    ref = await _accepted(env, "1000.00")
    start = _bal(env) + Decimal("1000.00")
    code, _ = _run(env, ref, "successful", apply=True)
    assert code == script.EXIT_OK
    assert _nip(env).status == NipStatus.successful
    code, text = _run(env, ref, "reversed", apply=True)
    assert code == script.EXIT_OK, text
    row = _nip(env)
    assert row.status == NipStatus.reversed
    tx = env.db.get(Transaction, row.transaction_id)
    assert tx.status == TransactionStatus.refunded and tx.meta["simulated"] is True
    assert _bal(env) == start
    code, _ = _run(env, ref, "reversed", apply=True)
    assert code == script.EXIT_OK and _bal(env) == start


async def test_simulator_young_sending_row_is_reported_not_settled(env):
    ref = await _accepted(env)
    row = _nip(env)
    row.status = NipStatus.sending
    row.created_at = datetime.now(UTC)
    env.db.commit()
    before = _snapshot(env)
    code, text = _run(env, ref, "failed", apply=True)
    assert code == script.EXIT_NOT_SETTLED and "too_young" in text
    assert _snapshot(env) == before


async def test_simulator_unknown_reference_and_bad_outcome(env):
    code, text = _run(env, "TMPB-NOPE", "failed")
    assert code == script.EXIT_REFUSED and "not found" in text
    with pytest.raises(SystemExit):
        script.main(["TMPB-NOPE", "exploded"])
