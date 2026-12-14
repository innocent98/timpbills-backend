import pytest

from app.services.aml import engine as engine_mod
from tests.services.aml._data import seed_rules


@pytest.fixture
def aml_db(db, monkeypatch):
    """A database with the starting rules; ops emails are collected, not sent."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(engine_mod, "_ops_alert", lambda kind, detail: sent.append((kind, detail)))
    seed_rules(db)
    db.ops_sent = sent
    return db
