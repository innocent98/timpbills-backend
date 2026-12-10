"""The nightly savings pockets ledger check task (plan Task P5)."""
# ruff: noqa: F811  (pytest fixtures imported from the P2P test module)

import re

import pytest

from app.core.config import settings
from app.workers.celery_app import celery_app
from app.workers.tasks import pocket_tasks
from tests.services.test_anchor_money_service_p2p import (  # noqa: F401 (fixtures)
    _enabled,
    env,
    notified,
)
from tests.services.test_pocket_ledger_check import _moves, drift


@pytest.fixture(autouse=True)
def _pockets_on(monkeypatch):
    monkeypatch.setattr(settings, "POCKETS_ENABLED", True)


@pytest.fixture
def alerts(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(
        pocket_tasks, "ops_alert", lambda kind, detail, **kw: sent.append((kind, detail))
    )
    return sent


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _amounts_in(text: str) -> set[str]:
    """Whole numbers left once ids are removed: a sentinel amount inside a
    UUID or a log timestamp is not a leaked amount."""
    return set(re.findall(r"(?<![\w.])\d+(?!\w)", _UUID.sub("<id>", text)))


async def test_nightly_check_alerts_on_mismatch_ids_only(env, alerts):
    from loguru import logger

    rent = await drift(env)
    # Message text only (no time prefix), and only while the check runs.
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="DEBUG")
    try:
        assert pocket_tasks.check_pocket_ledger(env.db) == 3
    finally:
        logger.remove(sink)
    logged = "\n".join(messages)
    assert "pocket_ledger_mismatch check=entries" in logged  # the capture worked
    assert len(alerts) == 1
    kind, detail = alerts[0]
    assert kind == "pocket_ledger_mismatch"
    assert detail.startswith("count=3 ")
    assert f"entries:user={env.a}:pocket={rent.id}" in detail
    assert f"total:user={env.a}" in detail and f"above_balance:user={env.a}" in detail
    # Ids only: no amounts, never the pocket's name, in the alert or the logs.
    amounts = {"1200", "900", "1000", "120000", "90000", "100000"}
    for text in (detail, logged):
        assert "Secret" not in text
        assert _amounts_in(text) & amounts == set(), text


async def test_clean_ledger_raises_no_alert(env, alerts):
    await _moves(env)
    assert pocket_tasks.check_pocket_ledger(env.db) == 0
    assert alerts == []


def test_task_is_on_the_daily_beat():
    entry = celery_app.conf.beat_schedule["check-pocket-ledger-daily"]
    assert entry["task"] == "app.workers.tasks.pocket_tasks.check_pocket_ledger"
