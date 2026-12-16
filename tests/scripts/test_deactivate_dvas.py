"""scripts/deactivate_paystack_dvas.py: dry run counts, apply deactivates."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.db.models._enums import VirtualAccountStatus
from app.db.models.user import KycLevel, User
from app.db.models.virtual_account import VirtualAccount
from app.integrations.paystack.fake import FakePaystackClient
from scripts import deactivate_paystack_dvas as script


def _dva(db, status, *, paystack_id="auto"):
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+23480{uuid4().int % 10**8:08d}",
        full_name="Ada Obi",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
    )
    db.add(u)
    db.commit()
    pid = f"dva_{uuid4().hex[:8]}" if paystack_id == "auto" else paystack_id
    va = VirtualAccount(
        user_id=u.id,
        paystack_customer_code=f"CUS_{uuid4().hex[:6]}",
        dedicated_account_id=pid,
        account_number=f"90{uuid4().int % 10**8:08d}",
        status=status,
    )
    db.add(va)
    db.commit()
    return va


@pytest.fixture
def env(db_session):
    return SimpleNamespace(db=db_session, fake=FakePaystackClient(), lines=[])


async def _run(env, **kw):
    env.lines.clear()
    code = await script.run(
        env.db, env.fake, out=env.lines.append, **{"apply": False, **kw}
    )
    return code, dict(ln.split("=", 1) for ln in env.lines if "=" in ln)


def _statuses(env):
    env.db.expire_all()
    return sorted(v.status.value for v in env.db.query(VirtualAccount))


async def test_dry_run_counts_and_changes_nothing(env):
    a = _dva(env.db, VirtualAccountStatus.active)
    _dva(env.db, VirtualAccountStatus.active)
    _dva(env.db, VirtualAccountStatus.pending_assign)
    _dva(env.db, VirtualAccountStatus.deactivated)
    _dva(env.db, VirtualAccountStatus.active, paystack_id=None)
    code, out = await _run(env)
    assert code == 0 and env.lines[0] == "DRY RUN"
    assert out["active"] == "3" and out["active_missing_paystack_id"] == "1"
    assert out["pending_untouched"] == "1" and out["already_deactivated"] == "1"
    assert env.fake.deactivated == []
    assert _statuses(env).count("active") == 3
    text = "\n".join(env.lines)
    assert a.dedicated_account_id not in text and a.account_number not in text


async def test_apply_deactivates_active_and_marks_rows(env):
    a = _dva(env.db, VirtualAccountStatus.active)
    b = _dva(env.db, VirtualAccountStatus.active)
    pending = _dva(env.db, VirtualAccountStatus.pending_assign)
    no_id = _dva(env.db, VirtualAccountStatus.active, paystack_id=None)
    code, out = await _run(env, apply=True)
    assert code == 0 and out["deactivated"] == "2" and out["failed"] == "0"
    assert out["remaining_active"] == "1"  # the one with no Paystack id: ops review
    assert set(env.fake.deactivated) == {a.dedicated_account_id, b.dedicated_account_id}
    env.db.expire_all()
    assert env.db.get(VirtualAccount, pending.id).status is VirtualAccountStatus.pending_assign
    assert env.db.get(VirtualAccount, no_id.id).status is VirtualAccountStatus.active
    # a rerun has nothing left to call
    _, out = await _run(env, apply=True)
    assert out["deactivated"] == "0" and len(env.fake.deactivated) == 2


async def test_paystack_rejection_leaves_the_row_active_and_continues(env):
    bad = _dva(env.db, VirtualAccountStatus.active)
    good = _dva(env.db, VirtualAccountStatus.active)
    env.fake.will_reject_deactivate(bad.dedicated_account_id)
    _, out = await _run(env, apply=True)
    assert out["deactivated"] == "1" and out["failed"] == "1" and out["remaining_active"] == "1"
    env.db.expire_all()
    assert env.db.get(VirtualAccount, bad.id).status is VirtualAccountStatus.active
    assert env.db.get(VirtualAccount, good.id).status is VirtualAccountStatus.deactivated


async def test_batch_limits_one_run(env):
    for _ in range(3):
        _dva(env.db, VirtualAccountStatus.active)
    _, out = await _run(env, apply=True, batch=2)
    assert out["deactivated"] == "2" and out["remaining_active"] == "1"


async def test_user_filter_scopes_counts_and_apply_to_one_user(env):
    mine = _dva(env.db, VirtualAccountStatus.active)
    other = _dva(env.db, VirtualAccountStatus.active)
    _dva(env.db, VirtualAccountStatus.pending_assign)
    code, out = await _run(env, user_id=mine.user_id)  # dry run
    assert code == 0 and "scope=one_user" in env.lines
    assert out["active"] == "1" and out["pending_untouched"] == "0"
    assert env.fake.deactivated == []

    _, out = await _run(env, apply=True, user_id=mine.user_id)
    assert out["deactivated"] == "1" and out["failed"] == "0"
    assert out["remaining_active"] == "0"  # scoped: the other user's DVA is not counted
    assert env.fake.deactivated == [mine.dedicated_account_id]
    env.db.expire_all()
    assert env.db.get(VirtualAccount, mine.id).status is VirtualAccountStatus.deactivated
    assert env.db.get(VirtualAccount, other.id).status is VirtualAccountStatus.active
    text = "\n".join(env.lines)
    assert str(mine.user_id) not in text and mine.dedicated_account_id not in text

    # the default run still reaches everyone left
    _, out = await _run(env, apply=True)
    assert out["deactivated"] == "1" and "scope=one_user" not in env.lines


async def test_user_filter_for_a_user_without_a_dva_changes_nothing(env):
    other = _dva(env.db, VirtualAccountStatus.active)
    _, out = await _run(env, apply=True, user_id=uuid4())
    assert out["active"] == "0" and out["deactivated"] == "0"
    assert env.fake.deactivated == []
    env.db.expire_all()
    assert env.db.get(VirtualAccount, other.id).status is VirtualAccountStatus.active


def test_cli_rejects_a_malformed_user_id(capsys):
    with pytest.raises(SystemExit) as exc:
        script.main(["--user-id", "nope"])
    assert exc.value.code == 2
    assert "use a user UUID" in capsys.readouterr().err
