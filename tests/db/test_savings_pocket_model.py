"""Savings pockets plan Task P1: tables, wallet column, types, settings, flag."""

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.db.models._enums import (
    POCKET_COLOUR_HEX,
    PocketColour,
    PocketEntryKind,
    PocketStatus,
    TransactionStatus,
    TransactionType,
)
from app.db.models.app_setting import AppSetting
from app.db.models.savings_pocket import SavingsPocket
from app.db.models.savings_pocket_entry import SavingsPocketEntry
from app.db.models.wallet import Wallet
from app.services.app_setting_admin_service import EDITABLE_SETTINGS, AppSettingAdminService
from app.services.app_setting_service import AppSettingService
from app.services.outbound_limit_service import COUNTED_TYPES, OutboundLimitService
from app.services.setting_bounds import POCKET_DEFAULTS, read_pocket_limits
from tests.db._p2p_helpers import make_tx, make_user


def _pocket(db, user, **kw):
    fields = {
        "user_id": user.id,
        "name": "Rent",
        "target_amount": Decimal("1000.00"),
        "colour": PocketColour.green.value,
    }
    fields.update(kw)
    p = SavingsPocket(**fields)
    db.add(p)
    db.commit()
    return p


def test_pocket_defaults(db_session):
    p = _pocket(db_session, make_user(db_session))
    assert p.balance == Decimal("0.00")
    assert p.status == PocketStatus.open.value
    assert p.goal_reached_at is None and p.closed_at is None


def test_pocket_balance_non_negative(db_session):
    user = make_user(db_session)
    db_session.add(
        SavingsPocket(
            user_id=user.id,
            name="Rent",
            target_amount=Decimal("1000"),
            colour="green",
            balance=Decimal("-0.01"),
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "R"},  # one character
        {"name": "x" * 31},
        {"colour": "blue"},
        {"status": "frozen"},
        {"target_amount": Decimal("0")},
        {"target_amount": Decimal("100000000.01")},
    ],
)
def test_pocket_checks_refuse_bad_rows(db_session, fields):
    user = make_user(db_session)
    base = {"user_id": user.id, "name": "Rent", "target_amount": Decimal("1000"), "colour": "green"}
    base.update(fields)
    db_session.add(SavingsPocket(**base))
    with pytest.raises(IntegrityError):
        db_session.commit()


def test_wallet_pockets_total_defaults_to_zero_and_is_non_negative(db_session):
    user = make_user(db_session)
    w = Wallet(user_id=user.id, balance=Decimal("10.00"), balance_cap=Decimal("200000"))
    db_session.add(w)
    db_session.commit()
    assert w.pockets_total == Decimal("0.00")
    w.pockets_total = Decimal("-1.00")
    with pytest.raises(IntegrityError):
        db_session.commit()


def test_wallet_pockets_total_may_exceed_balance_at_the_database(db_session):
    """No database check against balance: a debit we cannot refuse must land;
    the shortfall rule (Task P2) restores the invariant in the same step."""
    user = make_user(db_session)
    w = Wallet(
        user_id=user.id,
        balance=Decimal("10.00"),
        balance_cap=Decimal("200000"),
        pockets_total=Decimal("50.00"),
    )
    db_session.add(w)
    db_session.commit()
    assert w.pockets_total == Decimal("50.00")


def _entry(user, pocket, **kw):
    fields = {
        "pocket_id": pocket.id,
        "user_id": user.id,
        "kind": PocketEntryKind.deposit.value,
        "amount": Decimal("100.00"),
        "pocket_balance_after": Decimal("100.00"),
    }
    fields.update(kw)
    return SavingsPocketEntry(**fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"amount": Decimal("0")},
        {"amount": Decimal("-5")},
        {"pocket_balance_after": Decimal("-1")},
        {"kind": "transfer"},
    ],
)
def test_entry_checks_refuse_bad_rows(db_session, fields):
    user = make_user(db_session)
    pocket = _pocket(db_session, user)
    db_session.add(_entry(user, pocket, **fields))
    with pytest.raises(IntegrityError):
        db_session.commit()


def test_entry_idempotency_key_unique_per_user_only(db_session):
    a, b = make_user(db_session), make_user(db_session)
    pa, pb = _pocket(db_session, a), _pocket(db_session, b)
    key = f"k-{uuid4().hex}"
    db_session.add(_entry(a, pa, idempotency_key=key))
    db_session.add(_entry(b, pb, idempotency_key=key))  # other user, same key: fine
    db_session.commit()
    db_session.add(_entry(a, pa, idempotency_key=key))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    # many entries without a key (shortfall, close) are fine
    db_session.add(_entry(a, pa, kind="shortfall"))
    db_session.add(_entry(a, pa, kind="close"))
    db_session.commit()


def test_pocket_colours_are_the_five_handoff_swatches():
    assert [c.value for c in PocketColour] == ["violet", "green", "amber", "pink", "ink"]
    assert POCKET_COLOUR_HEX == {
        PocketColour.violet: "#5B3FE6",
        PocketColour.green: "#067647",
        PocketColour.amber: "#B54708",
        PocketColour.pink: "#C11574",
        PocketColour.ink: "#1D2939",
    }


def test_pocket_types_not_counted_for_limits(db_session):
    assert TransactionType.pocket_deposit not in COUNTED_TYPES
    assert TransactionType.pocket_withdrawal not in COUNTED_TYPES
    user = make_user(db_session)
    for t in (TransactionType.pocket_deposit, TransactionType.pocket_withdrawal):
        tx = make_tx(db_session, user, tx_type=t)
        tx.status = TransactionStatus.success
    db_session.commit()
    assert OutboundLimitService(db_session).spent_today(user.id) == Decimal("0")


def test_pockets_flag_is_off_by_default(monkeypatch):
    monkeypatch.delenv("POCKETS_ENABLED", raising=False)
    assert Settings.model_fields["POCKETS_ENABLED"].default is False


def test_pocket_settings_registered_with_bounds(db_session):
    assert EDITABLE_SETTINGS["pockets_max_open"].default == str(POCKET_DEFAULTS.max_open)
    assert EDITABLE_SETTINGS["pocket_min_deposit"].default == "100.00"
    assert EDITABLE_SETTINGS["pocket_min_target"].default == "1000.00"
    assert AppSettingAdminService.validate(db_session, "pockets_max_open", 12) == "12"
    for key, bad in (
        ("pockets_max_open", 0),
        ("pockets_max_open", 51),
        ("pockets_max_open", "2.5"),
        ("pocket_min_deposit", "0.50"),
        ("pocket_min_target", "50"),
    ):
        with pytest.raises(Exception, match="SETTING_INVALID"):
            AppSettingAdminService.validate(db_session, key, bad)


def test_read_pocket_limits_defaults_and_stored_values(db_session):
    assert read_pocket_limits(AppSettingService(db=db_session)) == POCKET_DEFAULTS
    db_session.add_all(
        [
            AppSetting(key="pockets_max_open", value="5"),
            AppSetting(key="pocket_min_deposit", value="250.00"),
            AppSetting(key="pocket_min_target", value="2000.00"),
        ]
    )
    db_session.commit()
    limits = read_pocket_limits(AppSettingService(db=db_session))
    assert (limits.max_open, limits.min_deposit, limits.min_target) == (
        5,
        Decimal("250.00"),
        Decimal("2000.00"),
    )


def test_read_pocket_limits_falls_back_on_garbage(db_session):
    db_session.add_all(
        [
            AppSetting(key="pockets_max_open", value="9000"),
            AppSetting(key="pocket_min_deposit", value="lots"),
            AppSetting(key="pocket_min_target", value="2.5e9"),
        ]
    )
    db_session.commit()
    assert read_pocket_limits(AppSettingService(db=db_session)) == POCKET_DEFAULTS
