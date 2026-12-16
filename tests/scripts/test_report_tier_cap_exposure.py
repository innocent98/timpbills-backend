"""The tier-cap report counts buckets and never prints identity or balances."""

from decimal import Decimal
from uuid import uuid4

from app.db.models.app_setting import AppSetting
from app.db.models.user import KycLevel, User
from app.db.models._enums import WalletProvider
from app.db.models.wallet import SpendLockReason, Wallet
from scripts import report_tier_cap_exposure as rep


def _w(db, tier, balance, *, locked=False, provider=WalletProvider.anchor):
    u = User(
        id=uuid4(),
        email=f"{uuid4().hex[:8]}@x.co",
        phone=f"+23482{uuid4().int % 10**8:08d}",
        full_name="Placeholder Person",
        password_hash="x",
        kyc_level=tier,
    )
    db.add(u)
    db.flush()
    db.add(
        Wallet(
            user_id=u.id,
            balance=Decimal(balance),
            balance_cap=Decimal("300000.00"),
            provider=provider,
            spend_locked=locked,
            spend_locked_reason=SpendLockReason.over_cap if locked else None,
        )
    )
    db.commit()


def test_buckets(db_session):
    _w(db_session, KycLevel.tier_1, "150000.00")
    _w(db_session, KycLevel.tier_1, "200000.00")  # at the cap: not above
    _w(db_session, KycLevel.tier_1, "210000.00")
    _w(db_session, KycLevel.tier_1, "260000.00", provider=WalletProvider.paystack)
    _w(db_session, KycLevel.tier_1, "150000.00", provider=WalletProvider.paystack)  # under: no
    _w(db_session, KycLevel.tier_1, "310000.00", locked=True)
    _w(db_session, KycLevel.tier_0, "40000.00")
    _w(db_session, KycLevel.tier_2, "450000.00")
    db_session.add(AppSetting(key="outbound_limit_per_tx_tier0_2", value="100000.00"))
    db_session.add(AppSetting(key="outbound_limit_per_day_tier0_2", value="40000.00"))
    db_session.commit()
    c = rep.counts(db_session)
    assert c["tier1_wallets"] == 6
    assert c["tier1_above_200k"] == 3
    assert (
        c["tier1_above_200k_band_200k_250k"],
        c["tier1_above_200k_band_250k_300k"],
        c["tier1_above_300k"],
    ) == (1, 1, 1)
    assert c["tier1_already_spend_locked_over_cap"] == 1
    assert c["tier0_above_200k"] == 0
    assert c["old_setting_rows"] == 2
    assert c["old_setting_rows_below_50k"] == 1
    assert c["tier1_paystack_above_200k"] == 1
    assert c["pending_approvals_on_old_keys"] == 0


def test_output_is_counts_only(db_session, capsys, monkeypatch):
    _w(db_session, KycLevel.tier_1, "234567.89")
    monkeypatch.setattr("app.db.session.SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    rep.main()
    out = capsys.readouterr().out
    assert "234567" not in out and "placeholder" not in out.lower()
    assert [line.split(": ")[0] for line in out.strip().splitlines()] == list(rep.KEYS)
