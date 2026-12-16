"""Task B8: merchant QR (kind ``M``) and paying a verified business.

Review Focus 3: a business payment credits only the business account ledger;
no test path may touch a personal wallet other than the payer's own debit.
Placeholder identity numbers only.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import pytest

import tests.api.test_p2p_send as send_mod
from app.core.config import settings
from app.db.models._enums import TransactionStatus, TransactionType, UserAccessState
from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.anchor_book_transfer import AnchorBookTransfer
from app.db.models.app_setting import AppSetting
from app.db.models.business import Business
from app.db.models.business_account import BusinessAccount
from app.db.models.business_ledger_entry import BusinessLedgerEntry
from app.db.models.business_payment import BusinessPayment, BusinessPaymentFact
from app.db.models.qr_pay import QrPaymentRequest
from app.db.models.transaction import Transaction
from app.db.models.transaction_fact import TransactionFact
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.anchor.fake_business import reset_fake_business_anchor
from app.services import business_payment_service as bps
from app.services import scan_code as sc
from app.services.business_account_service import BusinessAccountService
from app.services.business_kyb import BusinessKybService
from app.services.outbound_limit_service import OutboundLimitService
from app.services.p2p_errors import RecipientNotFound
from app.services.p2p_recipient_service import P2PRecipientService
from app.services.scan_to_pay_service import ScanToPayService
from app.services.transaction_gate import TransactionGate, TransferNotAllowed
from tests.api.test_p2p_send import _err, _hdrs, _setup
from tests.business.test_business_kyb import _ready

client = send_mod.client  # fake money Anchor, fake Redis, logged in sender
BASE = "/api/v1/transfers/scan"
SEND = send_mod.URL
LEGAL_NAME = "Placeholder Traders Ltd"


@pytest.fixture(autouse=True)
def _site(monkeypatch):
    monkeypatch.setattr(settings, "MARKETING_BASE_URL", "https://timpbills.com")


@pytest.fixture
def fake():
    return reset_fake_business_anchor()


def _set(db, key: str, value: str) -> None:
    db.merge(AppSetting(key=key, value=value))
    db.commit()


def _switches(db, *, qr: bool = True) -> None:
    _set(db, "business_enabled", "true")
    _set(db, "business_qr_enabled", "true" if qr else "false")


async def _business(db, fake, *, owner: User | None = None) -> tuple[Business, BusinessAccount]:
    """An active business with its account (the B7 path). ``owner``
    replaces the KYB owner (the logged in user, for owner side tests)."""
    _switches(db)
    b = _ready(db)
    b = await BusinessKybService(db, fake).send_to_anchor(b.id)
    account = await BusinessAccountService(db, fake).open_account(b.id)
    assert account is not None
    db.refresh(b)
    assert b.status == "active"
    if owner is not None:
        b.owner_user_id = owner.id
        db.commit()
    return b, account


def _svc(db, client) -> ScanToPayService:
    return ScanToPayService(db, P2PRecipientService(db, client.fake_redis))


def _me(db) -> User:
    return db.query(User).filter(User.email == "e@e.co").one()


def _code(b: Business) -> str:
    return sc.seal_static(sc.KIND_MERCHANT, b.id, int(b.merchant_epoch))


async def _resolve(client, headers, code):
    return await client.post(f"{BASE}/resolve", json={"code": code}, headers=headers)


async def _pay(client, headers, pin, ref, amount="1500.00"):
    return await client.post(
        SEND, json={"recipient_ref": ref, "amount": amount}, headers=_hdrs(headers, pin)
    )


async def _resolve_and_pay(client, db, headers, pin, b, amount="1500.00"):
    r = await _resolve(client, headers, _code(b))
    assert r.status_code == 200, r.text
    return await _pay(client, headers, pin, r.json()["data"]["recipient_ref"], amount)


def _wallet(db, user_id) -> Decimal | None:
    w = db.query(Wallet).filter(Wallet.user_id == user_id).first()
    if w is None:
        return None
    db.refresh(w)
    return Decimal(w.balance)


def _ready_owner_account(db, owner: User, dep="dep-biz-owner") -> None:
    acct = db.query(AnchorAccount).filter(AnchorAccount.user_id == owner.id).one()
    acct.status = AnchorAccountStatus.active
    acct.deposit_account_id = dep
    acct.account_number = "5500000077"
    db.commit()


# ── the code ────────────────────────────────────────────────────────────────


def test_kind_m_seals_and_opens():
    bid = UUID("00000000-0000-4000-8000-0000000000b8")
    code = sc.seal_static(sc.KIND_MERCHANT, bid, 3)
    opened = sc.open_code(code)
    assert (opened.kind, opened.subject_id, opened.epoch) == ("merchant", bid, 3)
    assert code != sc.seal_static(sc.KIND_BUSINESS, bid, 3)  # its own kind byte
    assert sc.open_code(sc.qr_text(code)).kind == "merchant"


def test_unknown_kind_still_invalid():
    bid = UUID("00000000-0000-4000-8000-0000000000b8")
    forged = sc._seal(sc._STATIC.pack(b"Z", bid.bytes, 0))  # a genuine seal, unknown kind
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(forged)
    # ``M`` with the request layout is not a merchant code either.
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(sc._seal(sc._REQUEST.pack(b"M", bid.bytes)))
    with pytest.raises(ValueError):
        sc.seal_static("request", bid, 0)


# ── the owner's merchant code ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_merchant_code_only_for_active_business_owner(client, db_session, fake):
    _, _, headers, _ = await _setup(client, db_session)
    me = _me(db_session)
    _switches(db_session)
    r = await client.get(f"{BASE}/merchant-code", headers=headers)
    assert r.status_code == 404 and _err(r)["code"] == "MERCHANT_NOT_AVAILABLE"
    assert _err(r)["message"] == "Your business cannot take payments yet."

    b, _ = await _business(db_session, fake, owner=me)
    r = await client.get(f"{BASE}/merchant-code", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {
        "kind",
        "code",
        "qr_text",
        "business_id",
        "business_name",
        "verified_business",
    }
    assert data["kind"] == "merchant" and data["verified_business"] is True
    assert data["business_name"] == LEGAL_NAME and data["business_id"] == str(b.id)
    assert data["qr_text"] == "https://timpbills.com/pay/" + data["code"]
    assert sc.open_code(data["code"]).subject_id == b.id

    b.status = "suspended"
    db_session.commit()
    r = await client.get(f"{BASE}/merchant-code", headers=headers)
    assert r.status_code == 404 and _err(r)["code"] == "MERCHANT_NOT_AVAILABLE"

    b.status = "active"
    db_session.commit()
    _set(db_session, "business_qr_enabled", "false")
    r = await client.get(f"{BASE}/merchant-code", headers=headers)
    assert r.status_code == 403 and _err(r)["code"] == "QR_BUSINESS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_reset_voids_old_merchant_code(client, db_session, fake):
    _, _, headers, _ = await _setup(client, db_session)
    b, _ = await _business(db_session, fake, owner=_me(db_session))
    old = (await client.get(f"{BASE}/merchant-code", headers=headers)).json()["data"]["code"]
    r = await client.post(f"{BASE}/merchant-code/reset", headers=headers)
    assert r.status_code == 200, r.text
    new = r.json()["data"]["code"]
    assert new != old
    db_session.refresh(b)
    assert b.merchant_epoch == 1
    r = await _resolve(client, headers, old)
    assert r.status_code == 400 and _err(r)["code"] == "QR_CODE_INACTIVE"
    assert (await _resolve(client, headers, new)).status_code == 200
    for _ in range(4):
        assert (
            await client.post(f"{BASE}/merchant-code/reset", headers=headers)
        ).status_code == 200
    r = await client.post(f"{BASE}/merchant-code/reset", headers=headers)
    assert r.status_code == 429 and _err(r)["code"] == "QR_RESET_LIMIT"


# ── resolve ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_shows_registered_name_and_verified_mark_only(client, db_session, fake):
    _, _, headers, _ = await _setup(client, db_session)
    b, _ = await _business(db_session, fake)
    owner = db_session.get(User, b.owner_user_id)
    r = await _resolve(client, headers, sc.qr_text(_code(b)))
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {
        "recipient_ref",
        "business_name",
        "verified_business",
        "kind",
        "amount",
        "code_expires_at",
        "request_id",
        "expires_in",
    }
    assert "name" not in data  # B15: no person's name, absent rather than null
    assert data["business_name"] == LEGAL_NAME and data["verified_business"] is True
    assert data["kind"] == "merchant" and data["amount"] is None
    for secret in (owner.phone, owner.email, str(owner.id), str(b.id), "Adaeze", "Verified"):
        assert secret not in r.text


@pytest.mark.asyncio
async def test_resolve_inactive_when_flag_off_frozen_or_owner_suspended(client, db_session, fake):
    _, _, headers, _ = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    owner = db_session.get(User, b.owner_user_id)
    code = _code(b)
    assert (await _resolve(client, headers, code)).status_code == 200

    def flag_off():
        _set(db_session, "business_qr_enabled", "false")

    def flag_on():
        _set(db_session, "business_qr_enabled", "true")

    def frozen():
        account.status = "frozen"

    def unfrozen():
        account.status = "active"

    def suspended():
        owner.access_state = UserAccessState.suspended

    def closed():
        owner.access_state = UserAccessState.closed

    def owner_back():
        owner.access_state = UserAccessState.active

    def biz_suspended():
        b.status = "suspended"

    def biz_back():
        b.status = "active"

    cases = [
        (flag_off, flag_on),
        (frozen, unfrozen),
        (suspended, owner_back),
        (closed, owner_back),
        (biz_suspended, biz_back),
    ]
    for break_it, fix_it in cases:
        break_it()
        db_session.commit()
        r = await _resolve(client, headers, code)
        assert r.status_code == 400, (break_it.__name__, r.text)
        assert _err(r)["code"] == "QR_CODE_INACTIVE"
        fix_it()
        db_session.commit()
        assert (await _resolve(client, headers, code)).status_code == 200, fix_it.__name__
    # A restricted owner's business keeps receiving (AML 4.7).
    owner.access_state = UserAccessState.restricted
    db_session.commit()
    assert (await _resolve(client, headers, code)).status_code == 200


# ── paying ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pay_business_credits_business_ledger_not_wallet(client, db_session, fake):
    me, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    owner_before = _wallet(db_session, b.owner_user_id)
    payer_before = _wallet(db_session, me.id)

    r = await _resolve_and_pay(client, db_session, headers, pin, b)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["status"] == "success" and data["recipient_name"] == LEGAL_NAME

    db_session.refresh(account)
    assert account.balance == Decimal("1500.00")
    (entry,) = db_session.query(BusinessLedgerEntry).all()
    assert (entry.direction, entry.amount, entry.source) == (
        "in",
        Decimal("1500.00"),
        "merchant_qr",
    )
    assert entry.payer_user_id == me.id
    assert _wallet(db_session, b.owner_user_id) == owner_before  # never the owner's wallet
    assert _wallet(db_session, me.id) == payer_before - Decimal("1500.00")
    assert fake.get_balance  # the money sits in the business account at Anchor
    assert (await fake.get_balance(account.anchor_deposit_account_id)).ledger_kobo == 150_000
    assert db_session.query(AnchorBookTransfer).count() == 0  # never a P2P row
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_received).count() == 0
    (tx,) = db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).all()
    db_session.refresh(tx)
    assert tx.status == TransactionStatus.success
    assert tx.meta["source"] == "qr_merchant" and tx.meta["business_id"] == str(b.id)
    (row,) = db_session.query(BusinessPayment).all()
    assert row.status == "completed" and row.owner_payment is False
    assert row.reference == tx.reference.lower() + "-m"
    assert entry.payer_transaction_id == tx.id


@pytest.mark.asyncio
async def test_merchant_payment_writes_both_facts(client, db_session, fake):
    me, _, headers, pin = await _setup(client, db_session)
    b, _ = await _business(db_session, fake)
    assert (await _resolve_and_pay(client, db_session, headers, pin, b)).status_code == 200
    (tx,) = db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).all()
    payer_fact = db_session.get(TransactionFact, tx.id)
    assert payer_fact.direction == "out"
    assert payer_fact.counterparty_key == f"business:{b.id}"
    assert payer_fact.counterparty_name == LEGAL_NAME
    (biz_fact,) = db_session.query(BusinessPaymentFact).all()
    assert biz_fact.direction == "in" and biz_fact.business_id == b.id
    assert biz_fact.counterparty_key == f"user:{me.id}"
    assert biz_fact.payer_transaction_id == tx.id
    assert biz_fact.owner_payment is False


@pytest.mark.asyncio
async def test_pay_business_counts_payer_daily_limit_and_gate(
    client, db_session, fake, monkeypatch
):
    me, _, headers, pin = await _setup(client, db_session)
    b, _ = await _business(db_session, fake)
    seen: list[dict] = []
    real = TransactionGate.enforce

    def spy(self, **kw):
        seen.append(kw)
        return real(self, **kw)

    monkeypatch.setattr(TransactionGate, "enforce", spy)
    assert (await _resolve_and_pay(client, db_session, headers, pin, b)).status_code == 200
    assert seen[-1]["rail"] == "p2p" and seen[-1]["counterparty_key"] == f"business:{b.id}"
    assert seen[-1]["amount"] == Decimal("1500.00")
    # The daily limit and its shared total count the payment.
    assert OutboundLimitService(db_session).spent_today(me.id) == Decimal("1500.00")

    def refuse(self, **kw):
        raise TransferNotAllowed()

    monkeypatch.setattr(TransactionGate, "enforce", refuse)
    r = await _resolve_and_pay(client, db_session, headers, pin, b, "200.00")
    assert r.status_code == 422 and _err(r)["code"] == "TRANSFER_NOT_ALLOWED", r.text
    assert db_session.query(BusinessPayment).count() == 1  # nothing written

    # Over the payer's daily limit: refused before anything is written.
    monkeypatch.setattr(TransactionGate, "enforce", real)
    monkeypatch.setattr(
        OutboundLimitService,
        "limits_for",
        lambda self, user: (Decimal("50000.00"), Decimal("1600.00")),
    )
    r = await _resolve_and_pay(client, db_session, headers, pin, b, "200.00")
    assert r.status_code == 422, r.text
    assert db_session.query(BusinessPayment).count() == 1


@pytest.mark.asyncio
async def test_pay_business_over_receive_limit_refused(client, db_session, fake):
    me, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    payer_before = _wallet(db_session, me.id)
    _set(db_session, "business_daily_receive_limit", "1000")
    r = await _resolve_and_pay(client, db_session, headers, pin, b)
    assert r.status_code == 422, r.text
    assert _err(r)["code"] == "RECIPIENT_CANNOT_RECEIVE"
    assert "limit" not in _err(r)["message"].lower()
    assert db_session.query(Transaction).filter_by(type=TransactionType.p2p_sent).count() == 0
    assert _wallet(db_session, me.id) == payer_before

    _set(db_session, "business_daily_receive_limit", "10000000")
    _set(db_session, "business_balance_limit", "2000")
    assert (
        await _resolve_and_pay(client, db_session, headers, pin, b, "1500.00")
    ).status_code == 200
    r = await _resolve_and_pay(client, db_session, headers, pin, b, "600.00")
    assert r.status_code == 422 and _err(r)["code"] == "RECIPIENT_CANNOT_RECEIVE"
    db_session.refresh(account)
    assert account.balance == Decimal("1500.00")


@pytest.mark.asyncio
async def test_owner_paying_own_business_flagged(client, db_session, fake):
    me, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake, owner=me)
    before = _wallet(db_session, me.id)
    r = await _resolve_and_pay(client, db_session, headers, pin, b, "300.00")
    assert r.status_code == 200, r.text
    (row,) = db_session.query(BusinessPayment).all()
    assert row.owner_payment is True
    (fact,) = db_session.query(BusinessPaymentFact).all()
    assert fact.owner_payment is True
    db_session.refresh(account)
    assert account.balance == Decimal("300.00")
    assert _wallet(db_session, me.id) == before - Decimal("300.00")  # left, not looped back


@pytest.mark.asyncio
async def test_merchant_request_code_single_use(client, db_session, fake):
    _, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    owner = db_session.get(User, b.owner_user_id)
    _ready_owner_account(db_session, owner)
    req = _svc(db_session, client).create_request(owner, Decimal("700"), merchant=True)
    assert req["merchant"] is True and req["business_name"] == LEGAL_NAME
    row = db_session.get(QrPaymentRequest, UUID(req["id"]))
    assert row.business_id == b.id and row.business is False

    r = await _resolve(client, headers, req["code"])
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert "name" not in data and data["verified_business"] is True
    assert data["kind"] == "request" and data["amount"] == "700.00"
    ref = data["recipient_ref"]
    bad = await _pay(client, headers, pin, ref, "600.00")
    assert bad.status_code == 422 and _err(bad)["code"] == "QR_AMOUNT_MISMATCH"
    ok = await _pay(client, headers, pin, ref, "700.00")
    assert ok.status_code == 200, ok.text
    db_session.refresh(row)
    assert row.status == "paid" and row.transaction_id is not None
    again = await _pay(client, headers, pin, ref, "700.00")
    assert again.status_code == 409 and _err(again)["code"] == "QR_REQUEST_PAID"
    r = await _resolve(client, headers, req["code"])
    assert r.status_code == 409 and _err(r)["code"] == "QR_REQUEST_PAID"
    db_session.refresh(account)
    assert account.balance == Decimal("700.00")
    tx = db_session.get(Transaction, row.transaction_id)
    assert tx.meta["source"] == "qr_merchant" and tx.meta["qr_request_id"] == req["id"]


@pytest.mark.asyncio
async def test_merchant_ref_never_reaches_a_person(client, db_session, fake):
    me, _, headers, _ = await _setup(client, db_session)
    b, _ = await _business(db_session, fake)
    ref = (await _resolve(client, headers, _code(b))).json()["data"]["recipient_ref"]
    recipients = P2PRecipientService(db_session, client.fake_redis)
    with pytest.raises(RecipientNotFound):
        recipients.read_ref(ref, me.id)  # money requests and favourites use this
    r = await client.post(
        "/api/v1/transfers/requests",
        json={"recipient_ref": ref, "amount": "500.00"},
        headers={**headers, "Idempotency-Key": "b8-request-merchant-ref"},
    )
    assert r.status_code == 404, r.text


# ── outcomes Anchor did not answer at once ─────────────────────────────────


async def _sweep(db, client) -> dict:
    svc = bps.business_payment_service_for(db, client.fake_redis)
    db.query(BusinessPayment).update({BusinessPayment.next_attempt_at: None})
    db.commit()
    return await bps.sweep_business_payments(svc)


@pytest.mark.asyncio
async def test_pending_payment_sets_money_aside_then_settles(client, db_session, fake):
    me, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    before = _wallet(db_session, me.id)
    fake.hold_next_transfer()
    r = await _resolve_and_pay(client, db_session, headers, pin, b)
    assert r.status_code == 200 and r.json()["data"]["status"] == "pending"
    money = bps.AnchorMoneyService(db_session, None, client.fake_redis)
    assert money.in_flight_outbound_total(me.id) == Decimal("1500.00")
    assert _wallet(db_session, me.id) == before  # debited only on COMPLETED
    db_session.refresh(account)
    assert account.balance == Decimal("0.00")

    (row,) = db_session.query(BusinessPayment).all()
    fake.settle_transfer(row.reference)
    assert await _sweep(db_session, client) == {"completed": 1}
    db_session.refresh(account)
    assert account.balance == Decimal("1500.00")
    assert _wallet(db_session, me.id) == before - Decimal("1500.00")
    assert money.in_flight_outbound_total(me.id) == Decimal("0.00")
    assert await _sweep(db_session, client) == {}  # nothing open


@pytest.mark.asyncio
async def test_lost_answer_is_looked_up_not_sent_again(client, db_session, fake):
    _, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    fake.fail_next_transfer(503, after_record=True)
    r = await _resolve_and_pay(client, db_session, headers, pin, b)
    assert r.status_code == 200 and r.json()["data"]["status"] == "pending"
    (row,) = db_session.query(BusinessPayment).all()
    assert row.status == "submitted"
    assert await _sweep(db_session, client) == {"completed": 1}
    assert [c[0] for c in fake.calls].count("create_book_transfer") == 1
    db_session.refresh(account)
    assert account.balance == Decimal("1500.00")


@pytest.mark.asyncio
async def test_refused_transfer_fails_and_credits_nothing(client, db_session, fake):
    me, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    before = _wallet(db_session, me.id)
    fake.fail_next_transfer(400)
    r = await _resolve_and_pay(client, db_session, headers, pin, b)
    assert r.status_code == 422 and _err(r)["code"] == "PAYMENT_DECLINED"
    (row,) = db_session.query(BusinessPayment).all()
    assert row.status == "failed" and row.failure_reason == "refused_400"
    db_session.refresh(account)
    assert account.balance == Decimal("0.00")
    assert _wallet(db_session, me.id) == before
    assert db_session.query(BusinessLedgerEntry).count() == 0


@pytest.mark.asyncio
async def test_never_sent_row_fails_as_absent(client, db_session, fake, monkeypatch):
    """A crash between the commit and the call: the sweeper finds nothing by
    reference and fails it once old enough, without ever sending it."""
    _, _, headers, pin = await _setup(client, db_session)
    b, _ = await _business(db_session, fake)

    async def crash(self, row_id):
        return "skipped"

    monkeypatch.setattr(bps.BusinessPaymentService, "_send", crash)
    r = await _resolve_and_pay(client, db_session, headers, pin, b)
    assert r.json()["data"]["status"] == "pending"
    monkeypatch.undo()
    (row,) = db_session.query(BusinessPayment).all()
    row.created_at = row.created_at - bps.ABSENT_AFTER * 2
    db_session.commit()
    outcomes = [await _sweep(db_session, client) for _ in range(bps.ABSENT_LOOKUPS)]
    assert outcomes[-1] == {"failed_absent": 1}
    db_session.refresh(row)
    assert row.status == "failed" and row.failure_reason == "absent"
    assert "create_book_transfer" not in [c[0] for c in fake.calls]


@pytest.mark.asyncio
async def test_webhook_applies_business_payment_not_p2p(client, db_session, fake, monkeypatch):
    from app.services import anchor_events

    _, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    fake.hold_next_transfer()
    assert (await _resolve_and_pay(client, db_session, headers, pin, b)).status_code == 200
    (row,) = db_session.query(BusinessPayment).all()
    fake.settle_transfer(row.reference)
    transfer = await fake.get_transfer_by_reference(row.reference)
    monkeypatch.setattr(anchor_events, "select_anchor_client", lambda: fake)
    monkeypatch.setattr(anchor_events, "_new_redis", lambda: client.fake_redis)
    monkeypatch.setattr(client.fake_redis, "aclose", _noop)
    payload = {"relationships": {"transfer": {"data": {"id": transfer.id}}}}
    await anchor_events.handle_book_transfer(db_session, payload)
    db_session.refresh(account)
    db_session.refresh(row)
    assert row.status == "completed" and account.balance == Decimal("1500.00")
    assert db_session.query(AnchorBookTransfer).count() == 0


@pytest.mark.asyncio
async def test_fake_business_client_refused_with_real_money_client(
    client, db_session, fake, monkeypatch
):
    """Opus review B8: the fake answers COMPLETED without touching the payer's
    real Anchor deposit, so against a real money client nothing may be written."""
    from app.integrations.anchor import factory

    me, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    before = _wallet(db_session, me.id)
    monkeypatch.setattr(factory, "select_anchor_client", lambda: object())
    r = await _resolve_and_pay(client, db_session, headers, pin, b)
    assert r.status_code == 503 and _err(r)["code"] == "PAYMENTS_UNAVAILABLE", r.text
    assert db_session.query(BusinessPayment).count() == 0
    assert _wallet(db_session, me.id) == before
    db_session.refresh(account)
    assert account.balance == Decimal("0.00")
    assert bps.fake_transfer_with_real_money(fake, object())
    assert not bps.fake_transfer_with_real_money(fake, factory.get_fake_anchor())


@pytest.mark.asyncio
async def test_reversal_after_complete_alerts(client, db_session, fake, monkeypatch):
    _, _, headers, pin = await _setup(client, db_session)
    b, account = await _business(db_session, fake)
    assert (await _resolve_and_pay(client, db_session, headers, pin, b)).status_code == 200
    (row,) = db_session.query(BusinessPayment).all()
    assert row.status == "completed"
    alerts: list[str] = []
    monkeypatch.setattr(bps, "business_alert", lambda kind, *a, **k: alerts.append(kind))
    done = await fake.get_transfer_by_reference(row.reference)
    svc = bps.business_payment_service_for(db_session, client.fake_redis)
    assert svc.apply(row.id, done) == "already_applied"
    reversed_ = done.model_copy(update={"status": "REVERSED"})
    assert svc.apply(row.id, reversed_) == "reversed_after_complete"
    assert alerts == ["business_payment_reversed_after_complete"]
    db_session.refresh(account)
    assert account.balance == Decimal("1500.00")  # nothing moved back on our side


async def _noop() -> None:
    return None
