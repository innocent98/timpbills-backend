"""Postgres-only: a forced reversal happens once, whoever approves and however
many reports ask for it (AML Task 9).

Each racer has a private fakeredis, so the recipient money lock cannot
serialise them: what is proven here is the database side.
"""

import asyncio
import threading
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis

from app.core.security import hash_password
from app.db.models._enums import RecallResolution, TransactionType, TransferReportReason
from app.db.models.admin_approval import AdminApproval
from app.db.models.admin_user import AdminRole, AdminUser
from app.db.models.app_setting import AppSetting
from app.db.models.transaction import Transaction
from app.db.models.transfer_reversal import TransferReversal
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.services import recall_reversal, recall_service
from app.services.admin_approval_service import AdminApprovalError
from app.services.anchor_money_service import AnchorMoneyService
from app.services.recall_reference import is_return
from app.services.transfer_report_service import TransferReportService
from tests.services.test_anchor_money_service_p2p import DEP_A, DEP_B, MASTER, _mk_user


def _admin(name: str) -> AdminUser:
    return AdminUser(
        email=f"{name}@x.com",
        password_hash=hash_password("pw"),
        full_name=name,
        role=AdminRole.compliance,
    )


@pytest.fixture
def world(pg, fake_anchor):
    """A completed transfer of 1000 and a report from each side of it."""
    db = pg.factory()
    a = _mk_user(db, "Ada", "Obi", DEP_A, "5500000001", "5000.00")
    b = _mk_user(db, "Bola", "Ade", DEP_B, "5500000002", "100.00")
    fake_anchor.add_org_account(MASTER, "MASTER")
    fake_anchor.set_balance(DEP_A, 500_000)
    fake_anchor.set_balance(DEP_B, 10_000)
    fake_anchor.set_balance(MASTER, 10_000_000)
    redis = FakeRedis(server=FakeServer(), decode_responses=True)
    money = AnchorMoneyService(db, fake_anchor, redis)
    sent = asyncio.run(
        money.send_p2p(
            sender_id=a.id,
            recipient_id=b.id,
            amount=Decimal("1000.00"),
            narration=None,
            idem_key="k1",
        )
    )
    original = db.query(Transaction).filter_by(reference=sent.tx_reference).one()
    received_ref = original.meta["counterparty_reference"]
    reports = [
        TransferReportService(db).report_transaction(
            db.get(User, user_id), reference, TransferReportReason.wrong_person, None
        )
        for user_id, reference in ((a.id, original.reference), (b.id, received_ref))
    ]
    maker, first, second = _admin("maker"), _admin("first"), _admin("second")
    db.add_all([maker, first, second])
    db.add(AppSetting(key="recall_forced_reversal_enabled", value="true"))
    db.commit()
    approvals = []
    for report in reports:
        _kind, approval = recall_service.decide(
            db,
            money,
            actor=maker,
            report_id=str(report.id),
            code=RecallResolution.forced_reversal,
            note="sent to the wrong person",
            amount=None,
            return_reference=None,
        )
        approvals.append(approval.id)
    return {
        "a": a.id,
        "b": b.id,
        "approvals": approvals,
        "approvers": [first.id, second.id],
    }


def _approve(fake_anchor, approval_id, approver_id, refusals: list[str]):
    async def job(r):
        approver = r.session.get(AdminUser, approver_id)
        approval = r.session.get(AdminApproval, approval_id)
        money = AnchorMoneyService(r.session, fake_anchor, r.redis)
        r.sync()
        try:
            await recall_reversal.approve_and_send(
                r.session,
                money,
                approver=approver,
                approval=approval,
                reason=None,
                break_glass=False,
            )
        except AdminApprovalError as exc:
            refusals.append(exc.code)

    return job


def _assert_reversed_once(pg, fake_anchor, world):
    db = pg.factory()
    returns = [t for t in db.query(Transaction).all() if is_return(t.reference)]
    assert sorted(t.type.value for t in returns) == [
        TransactionType.p2p_received.value,
        TransactionType.p2p_sent.value,
    ]
    assert db.query(TransferReversal).count() == 1
    balances = {w.user_id: w.balance for w in db.query(Wallet).all()}
    assert balances[world["a"]] == Decimal("5000.00")
    assert balances[world["b"]] == Decimal("100.00")
    sent_back = {t.id for t in fake_anchor._transfers.values() if t.source_account_id == DEP_B}
    assert len(sent_back) == 1


def test_same_approval_approved_by_two_at_once(pg, race, fake_anchor, world):
    refusals: list[str] = []
    approval_id = world["approvals"][0]
    outcomes = race(
        *(_approve(fake_anchor, approval_id, who, refusals) for who in world["approvers"])
    )
    assert [o.error for o in outcomes] == [None, None]
    assert refusals == ["APPROVAL_NOT_PENDING"]
    _assert_reversed_once(pg, fake_anchor, world)


def test_two_approvals_for_one_transfer_at_once(pg, race, fake_anchor, world):
    refusals: list[str] = []
    outcomes = race(
        *(
            _approve(fake_anchor, approval_id, who, refusals)
            for approval_id, who in zip(world["approvals"], world["approvers"], strict=True)
        )
    )
    assert [o.error for o in outcomes] == [None, None]
    assert len(refusals) == 1
    assert refusals[0] in ("RECALL_REVERSAL_IN_PROGRESS", "RECALL_ALREADY_REVERSED")
    _assert_reversed_once(pg, fake_anchor, world)
    statuses = sorted(a.status for a in pg.factory().query(AdminApproval).all())
    assert statuses == ["executed", "pending"]


def test_an_approval_waits_for_a_deletion_in_progress(pg, race, fake_anchor, world):
    """Account deletion holds the sender's user row, then takes the wallet. The
    reversal must wait for it and then refuse, never credit the deleted account
    and never deadlock."""
    refusals: list[str] = []
    locked = threading.Event()

    async def delete_sender(r):
        user = r.session.query(User).filter(User.id == world["a"]).with_for_update().one()
        r.sync()
        locked.set()
        await asyncio.sleep(1.0)
        r.session.query(Wallet).filter(Wallet.user_id == world["a"]).with_for_update().one()
        user.is_active = False
        user.deleted_at = datetime.now(UTC)
        r.session.commit()

    approve = _approve(fake_anchor, world["approvals"][0], world["approvers"][0], refusals)

    async def approve_after_the_lock(r):
        class _Ready:
            session, redis = r.session, r.redis

            @staticmethod
            def sync():
                r.sync()
                assert locked.wait(10)

        await approve(_Ready)

    outcomes = race(delete_sender, approve_after_the_lock)
    assert [o.error for o in outcomes] == [None, None]
    assert refusals == ["RECALL_NOT_POSSIBLE"]
    db = pg.factory()
    assert db.query(TransferReversal).count() == 0
