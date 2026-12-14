"""Admin editable rewards: terms, cashback lines, two admin approval."""

import pytest

from app.core.config import settings
from app.services.app_setting_admin_service import AppSettingAdminService
from app.db.models.admin_user import AdminUser
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole
from app.db.models.app_setting import AppSetting
from app.db.models.earning import CashbackRule
from tests.services.test_earn_program import _seed_rules

API = "/api/v1/admin"
from app.services.reward_settings import parse_since


def _h(csrf):
    return {"X-CSRF-Token": csrf}


async def _put_setting(client, csrf, key, value):
    return await client.put(
        f"{API}/settings/{key}",
        json={"value": value, "reason": "please change it"},
        headers=_h(csrf),
    )


async def _put_line(client, csrf, service, **changes):
    return await client.put(
        f"{API}/rewards/cashback/{service}",
        json={"reason": "please change it", **changes},
        headers=_h(csrf),
    )


async def _approve(client, csrf, response):
    approval_id = response.json()["data"]["approval"]["id"]
    return await client.post(
        f"{API}/approvals/{approval_id}/approve", json={"reason": "ok"}, headers=_h(csrf)
    )


async def _rewards(client):
    r = await client.get(f"{API}/rewards")
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _line(data, service):
    return next(rule for rule in data["cashback_rules"] if rule["service_key"] == service)


def _rule(db, service) -> CashbackRule:
    db.expire_all()
    return db.get(CashbackRule, service)


@pytest.mark.asyncio
async def test_the_screen_lists_every_term_and_has_no_bonuses_by_default(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    _seed_rules(db)
    await login_admin(email="fin@x.com", role=AdminRole.finance)
    data = await _rewards(client)
    values = {item["key"]: item["value"] for item in data["settings"]}
    assert values == {
        "REFERRAL_REWARD_REFERRER_NAIRA": "100",
        "REFERRAL_REWARD_REFEREE_NAIRA": "50",
        "REFERRAL_MIN_TX_AMOUNT_NAIRA": "1000",
        "REFERRAL_DAILY_CAP": "5",
        "REFERRAL_LIFETIME_CAP_NAIRA": "50000",
        "EARN_REFERRAL_MILESTONES": "",
        "EARN_TASK_FIRST_TRANSFER_ENABLED": "true",
        "EARN_TASK_FIRST_TRANSFER_REWARD_NAIRA": "50",
        "EARN_TASK_MIN_TRANSFER_NAIRA": "1000",
    }
    ladder = data["preview"]["referral_ladder"]
    assert [(n["count"], n["reward"], n["bonus"]) for n in ladder] == [
        (1, "100.00", False),
        (3, "300.00", False),
        (5, "500.00", False),
        (10, "1000.00", False),
    ]
    assert _line(data, "airtime")["shares_caps_with"] == ["Data"]
    assert _line(data, "card")["can_enable"] is False


@pytest.mark.asyncio
async def test_support_cannot_open_the_screen(admin_ctx, login_admin):
    client, _db, _ = admin_ctx
    csrf = await login_admin(email="sup@x.com", role=AdminRole.support)
    assert (await client.get(f"{API}/rewards")).status_code == 403
    assert (await _put_line(client, csrf, "airtime", rate="3")).status_code == 403


@pytest.mark.asyncio
async def test_a_bonus_needs_a_second_admin_and_then_shows_in_the_ladder(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    fin = await login_admin(email="fin@x.com", role=AdminRole.finance)
    asked = await _put_setting(client, fin, "EARN_REFERRAL_MILESTONES", "10:1000, 5:500")
    assert asked.status_code == 202, asked.text
    assert db.get(AppSetting, "EARN_REFERRAL_MILESTONES") is None
    boss = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    assert (await _approve(client, boss, asked)).status_code == 200
    assert db.get(AppSetting, "EARN_REFERRAL_MILESTONES").value == "5:500,10:1000"
    ladder = (await _rewards(client))["preview"]["referral_ladder"]
    assert [(n["count"], n["reward"], n["bonus_reward"]) for n in ladder] == [
        (1, "100.00", "0.00"),
        (3, "300.00", "0.00"),
        (5, "1000.00", "500.00"),
        (10, "2500.00", "1000.00"),
    ]
    assert db.query(AdminAuditLog).filter(AdminAuditLog.action == "setting.change").count() == 1
    # and it can be emptied again
    emptied = await _put_setting(client, boss, "EARN_REFERRAL_MILESTONES", "")
    assert emptied.status_code == 202, emptied.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("REFERRAL_REWARD_REFERRER_NAIRA", "0"),
        ("REFERRAL_REWARD_REFERRER_NAIRA", "5001"),
        ("REFERRAL_REWARD_REFERRER_NAIRA", "99.5"),
        ("REFERRAL_REWARD_REFEREE_NAIRA", "-1"),
        ("REFERRAL_DAILY_CAP", "0"),
        ("REFERRAL_LIFETIME_CAP_NAIRA", "50"),
        ("REFERRAL_MIN_TX_AMOUNT_NAIRA", "99"),
        ("EARN_REFERRAL_MILESTONES", "1:500"),
        ("EARN_REFERRAL_MILESTONES", "3:0"),
        ("EARN_REFERRAL_MILESTONES", "3:500,3:600"),
        ("EARN_REFERRAL_MILESTONES", "three:500"),
        ("EARN_TASK_FIRST_TRANSFER_REWARD_NAIRA", "0"),
        ("EARN_TASK_MIN_TRANSFER_NAIRA", "1"),
    ],
)
async def test_a_term_outside_its_bounds_is_refused(admin_ctx, login_admin, key, value):
    client, db, _ = admin_ctx
    csrf = await login_admin(email="fin@x.com", role=AdminRole.finance)
    r = await _put_setting(client, csrf, key, value)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "SETTING_INVALID"
    assert db.query(AdminApproval).count() == 0


@pytest.mark.asyncio
async def test_a_cashback_change_is_applied_only_on_approval(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    _seed_rules(db)
    fin = await login_admin(email="fin@x.com", role=AdminRole.finance)
    asked = await _put_line(client, fin, "airtime", rate="1.5", daily_cap="150")
    assert asked.status_code == 202, asked.text
    assert asked.json()["data"]["approval"]["summary"] == {
        "cashback_line": "airtime",
        "mode": "percent",
        "rate": "1.50",
        "daily_cap": "150.00",
    }
    assert str(_rule(db, "airtime").rate) == "2.0000"
    assert _line(await _rewards(client), "airtime")["pending_approval_id"]
    boss = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    assert (await _approve(client, boss, asked)).status_code == 200
    assert _rule(db, "airtime").rate == 1.5
    # the daily cap is shared, so data moves with it; data's rate does not
    assert _rule(db, "data").daily_cap == 150 and _rule(db, "data").rate == 2
    audit = db.query(AdminAuditLog).filter(AdminAuditLog.action == "cashback.rule.change").one()
    assert audit.before == {"rate": "2.00", "daily_cap": "200.00"}
    assert audit.after == {"rate": "1.50", "daily_cap": "150.00"}
    lines = (await _rewards(client))["preview"]["cashback_lines"]
    assert lines[:2] == [
        "Airtime: up to 1.5% of what you pay, up to ₦150 a day together with Data.",
        "Data: up to 2% of what you pay, up to ₦150 a day together with Airtime.",
    ]


@pytest.mark.asyncio
async def test_two_pending_changes_do_not_undo_each_other(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    _seed_rules(db)
    fin = await login_admin(email="fin@x.com", role=AdminRole.finance)
    off = await _put_line(client, fin, "cable", enabled=False)
    rate = await _put_line(client, fin, "cable", rate="2")
    boss = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    assert (await _approve(client, boss, off)).status_code == 200
    assert (await _approve(client, boss, rate)).status_code == 200
    rule = _rule(db, "cable")
    assert rule.enabled is False and rule.rate == 2


@pytest.mark.asyncio
async def test_a_cap_can_be_removed_and_bad_changes_are_refused(admin_ctx, login_admin):
    client, db, _ = admin_ctx
    _seed_rules(db)
    fin = await login_admin(email="fin@x.com", role=AdminRole.finance)
    for service, changes in [
        ("card", {"enabled": True}),
        ("airtime", {"rate": "11"}),
        ("airtime", {"rate": "0"}),
        ("airtime", {"monthly_cap": "100"}),
        ("electricity", {"rate": "1001"}),
        ("electricity", {"min_amount": "-1"}),
    ]:
        r = await _put_line(client, fin, service, **changes)
        assert r.status_code == 422, (service, changes, r.text)
        assert r.json()["error"]["code"] == "CASHBACK_RULE_INVALID"
    assert (await _put_line(client, fin, "nope", rate="1")).status_code == 404
    same = await _put_line(client, fin, "airtime", rate="2", enabled=True)
    assert same.status_code == 409 and same.json()["error"]["code"] == "SETTING_UNCHANGED"
    assert db.query(AdminApproval).count() == 0
    removed = await _put_line(client, fin, "airtime", daily_cap=None)
    boss = await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    assert (await _approve(client, boss, removed)).status_code == 200
    assert _rule(db, "airtime").daily_cap is None and _rule(db, "data").daily_cap is None


@pytest.mark.asyncio
async def test_a_switched_off_task_is_not_offered(admin_ctx, login_admin, monkeypatch):
    monkeypatch.setattr(settings, "TASKS_ENABLED", True)
    client, db, _ = admin_ctx
    db.add(AppSetting(key="EARN_TASK_FIRST_TRANSFER_ENABLED", value="false"))
    db.commit()
    await login_admin(email="fin@x.com", role=AdminRole.finance)
    assert (await _rewards(client))["preview"]["tasks"] == []


@pytest.mark.asyncio
async def test_a_bonus_keeps_its_start_time_and_a_new_count_starts_now(admin_ctx, login_admin):
    _, db, _ = admin_ctx
    await login_admin(email="boss@x.com", role=AdminRole.superadmin)
    boss = db.query(AdminUser).filter(AdminUser.email == "boss@x.com").one()

    def change(value):
        AppSettingAdminService.apply(
            db, actor=boss, key="EARN_REFERRAL_MILESTONES", value=value, reason="test"
        )
        db.commit()
        return parse_since(db.get(AppSetting, "EARN_REFERRAL_MILESTONES_SINCE").value)

    first = change("3:300")
    assert set(first) == {3}
    second = change("3:400,5:500")
    assert second[3] == first[3] and second[5] >= first[3]
    assert set(change("4:300")) == {4}
    assert change("") == {}
