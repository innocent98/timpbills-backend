"""Postgres-only two-session concurrency harness (phase 7, Task 9, L18).

The unit suite runs on SQLite, which has no ``FOR UPDATE``: the row locks the
money paths rely on have never been exercised. These tests run real services in
two threads, each with its own session and connection, against a real Postgres.

Isolation: everything lives in a throwaway schema (``search_path``), so it never
touches the tables ``alembic upgrade head`` built in the same database on CI.

Redis: every racer gets a PRIVATE fakeredis server on purpose. The per-user
money lock (``anchor:money:<user>``) would otherwise serialise the racers and
hide the DB row locks this module exists to prove. Tests that need the Redis
lock itself belong in the unit suite.
"""

from __future__ import annotations

import asyncio
import os
import threading
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.db.base import Base
from app.db.models._append_only import APPEND_ONLY_TABLES
from app.integrations.anchor.fake import FakeAnchorClient

_URL = os.environ.get("DATABASE_URL", "")
_IS_PG = _URL.startswith("postgresql")

# A hung lock wait must fail the test, not the CI job.
_LOCK_TIMEOUT = "20s"
_BARRIER_TIMEOUT = 20
_JOIN_TIMEOUT = 90


def pytest_collection_modifyitems(config, items):
    if _IS_PG:
        return
    skip = pytest.mark.skip(reason="tests/pg needs DATABASE_URL to be a postgresql:// URL")
    for item in items:
        if "/tests/pg/" in str(item.fspath).replace(os.sep, "/"):
            item.add_marker(skip)


@pytest.fixture(scope="session")
def pg_engine():
    if not _IS_PG:
        pytest.skip("DATABASE_URL is not Postgres")
    admin = create_engine(_URL, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    schema = f"pgconc_{uuid.uuid4().hex[:10]}"
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    except OperationalError as exc:
        admin.dispose()
        pytest.skip(f"Postgres not reachable: {type(exc.orig).__name__}")
    engine = create_engine(
        _URL,
        pool_pre_ping=True,
        pool_size=8,
        connect_args={"options": f"-csearch_path={schema},public -clock_timeout={_LOCK_TIMEOUT}"},
    )
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.fixture
def pg(pg_engine):
    """Clean tables per test; hands back a session factory like the app's."""
    # admin_audit_log is append-only (a trigger rejects TRUNCATE for every role),
    # so it is the one table never truncated; audit tests assert on id deltas.
    names = ", ".join(
        f'"{t.name}"' for t in Base.metadata.sorted_tables if t.name != "admin_audit_log"
    )
    with pg_engine.begin() as conn:
        # The business history tables are append only too, but they hang off
        # tables this reset must empty: lift their guard for this TRUNCATE only,
        # inside the same transaction, so no test ever runs without it.
        for t in APPEND_ONLY_TABLES:
            conn.execute(text(f'ALTER TABLE "{t}" DISABLE TRIGGER USER'))
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
        for t in APPEND_ONLY_TABLES:
            conn.execute(text(f'ALTER TABLE "{t}" ENABLE TRIGGER USER'))
    maker = sessionmaker(bind=pg_engine, autoflush=False, autocommit=False)
    opened: list[Session] = []

    def factory() -> Session:
        s = maker()
        opened.append(s)
        return s

    yield SimpleNamespace(engine=pg_engine, factory=factory)
    # A failed assertion must not leave a session holding locks: DROP SCHEMA
    # in the engine fixture would wait on it forever.
    for s in opened:
        s.close()


@pytest.fixture(autouse=True)
def _pg_money_env(monkeypatch):
    """Anchor on, outbox / notification side effects captured, not delivered."""
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    from app.services import notification_service
    from app.services.anchor_money_service import AnchorMoneyService
    from app.workers.tasks import anchor_tasks, notification_tasks

    sent: list[str] = []
    monkeypatch.setattr(
        anchor_tasks.send_anchor_book_transfer, "delay", lambda rid: sent.append(rid)
    )
    monkeypatch.setattr(anchor_tasks.migrate_wallet_to_anchor, "delay", lambda uid: None)
    monkeypatch.setattr(AnchorMoneyService, "_dispatch_p2p_notifications", lambda self, a, b: None)
    monkeypatch.setattr(notification_service, "_dispatch_safely", lambda *a, **k: None)
    monkeypatch.setattr(notification_tasks, "dispatch_delay", lambda **k: None)
    return SimpleNamespace(outbox=sent)


class ThreadSafeFakeAnchor(FakeAnchorClient):
    """The fake's create calls are check-then-act on plain dicts. Real Anchor is
    atomic per transfer; a lock around the (await-free) body gives the same."""

    def __init__(self) -> None:
        super().__init__()
        self._mutex = threading.Lock()

    async def create_book_transfer(self, **kw):
        with self._mutex:
            return await super().create_book_transfer(**kw)

    async def create_nip_transfer(self, **kw):
        with self._mutex:
            return await super().create_nip_transfer(**kw)

    async def create_card_transfer(self, *a, **kw):
        with self._mutex:
            return await super().create_card_transfer(*a, **kw)


@pytest.fixture
def fake_anchor() -> ThreadSafeFakeAnchor:
    return ThreadSafeFakeAnchor()


@dataclass
class Racer:
    session: Session
    redis: Any
    _barrier: threading.Barrier

    def sync(self) -> None:
        """Block until every racer is here: call right before the critical section."""
        self._barrier.wait()


@dataclass
class Outcome:
    value: Any = None
    error: BaseException | None = None


Job = Callable[[Racer], Awaitable[Any]]


@pytest.fixture
def race(pg):
    """``race(job_a, job_b, ...)``: one thread, one session, one event loop and one
    private fakeredis per job. Returns one ``Outcome`` per job (value or raised
    error); the caller asserts on the database afterwards."""
    from fakeredis import FakeServer
    from fakeredis.aioredis import FakeRedis

    def run(*jobs: Job) -> list[Outcome]:
        barrier = threading.Barrier(len(jobs), timeout=_BARRIER_TIMEOUT)
        outcomes = [Outcome() for _ in jobs]

        def worker(i: int, job: Job) -> None:
            async def main() -> None:
                redis = FakeRedis(server=FakeServer(), decode_responses=True)
                session = pg.factory()
                try:
                    outcomes[i].value = await job(Racer(session, redis, barrier))
                except BaseException as exc:  # noqa: BLE001 - surfaced to the test
                    outcomes[i].error = exc
                finally:
                    session.close()
                    await redis.aclose()

            asyncio.run(main())

        threads = [threading.Thread(target=worker, args=(i, j)) for i, j in enumerate(jobs)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(_JOIN_TIMEOUT)
        assert not any(t.is_alive() for t in threads), "a racer hung (lock wait or deadlock)"
        for o in outcomes:
            if isinstance(o.error, threading.BrokenBarrierError):
                raise o.error
        return outcomes

    return run
