"""Rollout gate: mode parsing, staff list, env flag precedence."""

import logging
from uuid import uuid4

import pytest

from app.core.config import settings
from app.db.models.app_setting import AppSetting
from app.services import anchor_rollout
from app.services.anchor_rollout import anchor_enabled_for, rollout_mode
from tests.services.test_p2p_recipient_service import make_user


@pytest.fixture(autouse=True)
def _prod_default(monkeypatch):
    monkeypatch.setattr(anchor_rollout, "_DEFAULT_MODE", "staff")
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", True)
    anchor_rollout._warned.clear()


def _set(db, key, value):
    db.add(AppSetting(key=key, value=value))
    db.commit()


def test_absent_setting_is_staff_mode_fail_closed(db_session):
    user = make_user(db_session)
    assert rollout_mode(db_session) == "staff"
    assert anchor_enabled_for(db_session, user) is False


def test_unknown_value_is_staff(db_session):
    _set(db_session, "anchor_rollout", "everyone")
    assert rollout_mode(db_session) == "staff"


def test_off_mode_blocks_everyone(db_session):
    user = make_user(db_session)
    _set(db_session, "anchor_rollout", "off")
    _set(db_session, "anchor_staff_user_ids", str(user.id))
    assert anchor_enabled_for(db_session, user) is False


def test_staff_mode_only_listed_ids(db_session):
    listed, other = make_user(db_session), make_user(db_session)
    _set(db_session, "anchor_rollout", "staff")
    _set(db_session, "anchor_staff_user_ids", f" {listed.id} , {uuid4()}")
    assert anchor_enabled_for(db_session, listed) is True
    assert anchor_enabled_for(db_session, other) is False


def test_public_mode_everyone(db_session):
    user = make_user(db_session)
    _set(db_session, "anchor_rollout", "public")
    assert anchor_enabled_for(db_session, user) is True


def test_env_flag_off_wins_over_public(db_session, monkeypatch):
    user = make_user(db_session)
    _set(db_session, "anchor_rollout", "public")
    monkeypatch.setattr(settings, "ANCHOR_ENABLED", False)
    assert anchor_enabled_for(db_session, user) is False


def test_malformed_id_in_list_ignored_and_logged_once(db_session, caplog):
    listed = make_user(db_session)
    _set(db_session, "anchor_staff_user_ids", f"not-a-uuid,{listed.id},12345")
    with caplog.at_level(logging.WARNING, logger="app.services.anchor_rollout"):
        assert anchor_enabled_for(db_session, listed) is True
        assert anchor_enabled_for(db_session, listed) is True
    warnings = [r for r in caplog.records if "malformed" in r.getMessage()]
    assert len(warnings) == 1
    assert "not-a-uuid" not in warnings[0].getMessage()
    assert str(listed.id) not in warnings[0].getMessage()


def test_source_default_is_staff_not_the_test_override():
    """conftest patches ``_DEFAULT_MODE`` to public for legacy tests. Reloading the
    module re-runs its source, so this pins the production fail-closed default
    itself: changing the source to "public" fails here even though every other
    test would still pass."""
    import importlib

    from app.services import anchor_rollout as mod

    assert importlib.reload(mod)._DEFAULT_MODE == "staff"
