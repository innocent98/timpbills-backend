"""Delivered items (PINs / tokens / vouchers) — extraction and the shared
``apply_provider_result`` persistence rules.

Real response shapes come from docs/captures/vtpass-education/ (values are
placeholders, structure is real)."""

import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fakeredis.aioredis import FakeRedis
from sqlalchemy import update
from sqlalchemy.orm import Session

from loguru import logger
from app.db.models._enums import TransactionStatus, TransactionType
from app.db.models.transaction import Transaction
from app.db.models.user import User
from app.db.models.wallet import Wallet
from app.integrations.vtpass.client import translate_response
from app.integrations.vtpass.fake import FakeVTPassClient
from app.integrations.vtpass.schemas import BillDeliveryStatus, BillPurchaseResponse
from app.services.bill_service import BillService
from app.services.delivered_items import extract_delivered_items
from app.services.transaction_service import (
    InvalidStateTransition,
    TransactionService,
)
from app.services.wallet_service import WalletService

CAPTURES = Path(__file__).parents[2] / "docs" / "captures" / "vtpass-education"


@pytest.fixture
def log_lines():
    """Collect loguru records (the app logger is loguru, not stdlib)."""
    records: list[tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])),
        level="DEBUG",
    )
    yield records
    logger.remove(sink_id)


def _capture(name: str) -> dict:
    return json.loads((CAPTURES / name).read_text())


@pytest.mark.parametrize(
    "service,raw,expected",
    [
        (
            "jamb",
            {"Pin": "Pin : 3678251321392432"},
            [{"kind": "pin", "value": "3678251321392432", "serial": None}],
        ),
        (
            "waec",
            {"cards": [{"Serial": "WRN1", "Pin": "0987"}]},
            [{"kind": "pin", "value": "0987", "serial": "WRN1"}],
        ),
        (
            "waec",
            {"cards": [{"serial": "WRN1", "pin": "0987"}]},
            [{"kind": "pin", "value": "0987", "serial": "WRN1"}],
        ),
        (
            "waec-registration",
            {"tokens": ["0100"]},
            [{"kind": "token", "value": "0100", "serial": None}],
        ),
        (
            "showmax",
            {"Voucher": ["SHMV1"]},
            [{"kind": "voucher", "value": "SHMV1", "serial": None}],
        ),
        ("jamb", {"purchased_code": "9999999999"}, []),
        ("waec-registration", {"purchased_code": "9999999999"}, []),
        (
            "jamb",
            {"purchased_code": "Pin : 9999"},
            [{"kind": "pin", "value": "9999", "serial": None}],
        ),
        ("showmax", {}, []),
        ("airtime", {"Pin": "x"}, []),
    ],
)
def test_extract(service, raw, expected):
    assert extract_delivered_items(service, raw) == expected


def test_extract_keeps_every_card_from_real_capture():
    """Sandbox returned 3 cards for quantity 2; all are kept."""
    items = extract_delivered_items("waec", _capture("waec_quantity_2_pay.json"))
    assert len(items) == 3
    assert all(i["kind"] == "pin" and i["serial"] for i in items)


def test_extract_real_showmax_captures():
    for name in ("showmax_pay.json", "showmax_requery.json"):
        items = extract_delivered_items("showmax", _capture(name))
        assert items == [{"kind": "voucher", "value": "PLACEHOLDER-VOUCHER", "serial": None}]


# ── apply_provider_result ───────────────────────────────────────────────


def _seed_user(db) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"di-{uuid.uuid4().hex[:6]}@t.co",
        phone=f"+234{uuid.uuid4().int % 10**10:010d}",
        full_name="Items Test",
        password_hash="x",
        is_active=True,
    )
    db.add(user)
    db.flush()
    db.add(
        Wallet(
            id=uuid.uuid4(),
            user_id=user.id,
            balance=Decimal("5000.00"),
            balance_cap=Decimal("50000.00"),
        )
    )
    db.commit()
    return user


def _svc(db) -> BillService:
    return BillService(
        db=db,
        tx_svc=TransactionService(db=db),
        wallet_svc=WalletService(db=db),
        provider=FakeVTPassClient(),
        redis=FakeRedis(decode_responses=True),
    )


def _tx(db, user, *, service_id: str, quantity: int | None = None, amount="900.00"):
    meta = {"service_id": service_id}
    if quantity is not None:
        meta["quantity"] = quantity
    tx = TransactionService(db=db).create(
        user_id=user.id,
        type=TransactionType.airtime,
        amount=Decimal(amount),
        meta=meta,
    )
    TransactionService(db=db).transition(
        tx,
        to_status=TransactionStatus.processing,
        reason="test",
    )
    return tx


def _result(raw: dict, *, amount="900.00", status=BillDeliveryStatus.delivered):
    return BillPurchaseResponse(
        request_id="REQ",
        transaction_id="VT1",
        status=status,
        code="000",
        requested_amount_ngn=Decimal(amount),
        delivered_amount_ngn=(
            Decimal(amount) if status == BillDeliveryStatus.delivered else Decimal("0.00")
        ),
        description="TRANSACTION SUCCESSFUL",
        raw=raw,
    )


def test_existing_items_are_not_overwritten_on_non_final_tx(db_session):
    """Non-final tx that already holds items (e.g. a sibling writer got
    there first): the ``delivered_items in meta`` check must keep them."""
    user = _seed_user(db_session)
    tx = _tx(db_session, user, service_id="showmax")
    first = [{"kind": "voucher", "value": "FIRST", "serial": None}]
    tx.meta = {**tx.meta, "delivered_items": first}
    db_session.commit()
    assert tx.status == TransactionStatus.processing

    _svc(db_session).apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result({"Voucher": ["SECOND"]}),
    )
    db_session.expire_all()
    assert tx.status == TransactionStatus.success
    assert tx.meta["delivered_items"] == first


def test_second_apply_on_final_tx_keeps_first_items(db_session):
    user = _seed_user(db_session)
    svc = _svc(db_session)
    tx = _tx(db_session, user, service_id="showmax")
    svc.apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result({"Voucher": ["FIRST"]}),
    )
    svc.apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result({"Voucher": ["SECOND"]}),
    )
    db_session.expire_all()
    assert tx.meta["delivered_items"][0]["value"] == "FIRST"


def test_partial_delivery_persists_items_before_refund_and_skips_short(db_session):
    user = _seed_user(db_session)
    tx = _tx(db_session, user, service_id="waec", quantity=2, amount="1800.00")
    svc = _svc(db_session)
    seen: dict = {}
    original = svc._refund_and_credit

    def spy(tx_, **kw):
        seen["items_before_refund"] = "delivered_items" in (tx_.meta or {})
        return original(tx_, **kw)

    svc._refund_and_credit = spy
    raw = {"cards": [{"Serial": "S1", "Pin": "P1"}]}
    result = BillPurchaseResponse(
        request_id="REQ",
        transaction_id="VT1",
        status=BillDeliveryStatus.delivered,
        code="000",
        requested_amount_ngn=Decimal("1800.00"),
        delivered_amount_ngn=Decimal("900.00"),
        description="PARTIAL",
        raw=raw,
    )
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=result)
    db_session.expire_all()
    assert seen["items_before_refund"] is True
    assert tx.status == TransactionStatus.success
    assert tx.meta["partial_delivery"] is True
    assert len(tx.meta["delivered_items"]) == 1
    # User was refunded for the missing unit: not an items_short issue.
    assert "delivery_issue" not in tx.meta


def test_apply_on_failed_tx_does_not_persist_items(db_session):
    """The webhook race (finalized between lock and transition) raises
    InvalidStateTransition; no items may land on the failed tx."""
    user = _seed_user(db_session)
    tx = _tx(db_session, user, service_id="showmax")
    TransactionService(db=db_session).transition(
        tx,
        to_status=TransactionStatus.failed,
        reason="test",
    )
    with pytest.raises(InvalidStateTransition):
        _svc(db_session).apply_provider_result(
            tx=tx,
            amount=tx.amount,
            result=_result({"Voucher": ["LATE"]}),
        )
    assert "delivered_items" not in tx.meta


def test_delivered_without_items_flags_missing_and_logs_error(db_session, log_lines):
    user = _seed_user(db_session)
    tx = _tx(db_session, user, service_id="jamb")
    _svc(db_session).apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result({"Pin": ""}),
    )
    assert tx.status == TransactionStatus.success
    assert tx.meta["delivery_issue"] == "items_missing"
    assert "delivered_items" not in tx.meta
    assert any(
        lvl == "ERROR" and tx.reference in msg and "items_missing" in msg for lvl, msg in log_lines
    )


def test_more_items_than_quantity_keeps_all_and_warns(db_session, log_lines):
    user = _seed_user(db_session)
    tx = _tx(db_session, user, service_id="waec", quantity=1, amount="900.00")
    cards = [{"Serial": f"SER{i}", "Pin": f"PIN{i}"} for i in range(3)]
    _svc(db_session).apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result({"cards": cards}),
    )
    assert tx.status == TransactionStatus.success
    assert len(tx.meta["delivered_items"]) == 3
    assert "delivery_issue" not in tx.meta
    assert any(
        lvl == "WARNING" and tx.reference in msg and "got=3 quantity=1" in msg
        for lvl, msg in log_lines
    )


def test_issue_log_never_carries_item_values(db_session, log_lines):
    user = _seed_user(db_session)
    tx = _tx(db_session, user, service_id="waec", quantity=2, amount="1800.00")
    raw = {"cards": [{"Serial": "SER-SECRET", "Pin": "PIN-SECRET"}]}
    _svc(db_session).apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result(raw, amount="1800.00"),
    )
    assert tx.meta["delivery_issue"] == "items_short"
    assert any(lvl == "ERROR" and tx.reference in msg for lvl, msg in log_lines)
    text = "\n".join(msg for _, msg in log_lines)
    assert "PIN-SECRET" not in text and "SER-SECRET" not in text


def test_fewer_items_than_quantity_flags_short(db_session):
    user = _seed_user(db_session)
    tx = _tx(db_session, user, service_id="waec", quantity=2, amount="1800.00")
    raw = {"cards": [{"Serial": "S1", "Pin": "P1"}]}
    _svc(db_session).apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result(raw, amount="1800.00"),
    )
    assert tx.meta["delivery_issue"] == "items_short"
    assert len(tx.meta["delivered_items"]) == 1


def test_more_items_than_quantity_is_not_an_issue(db_session):
    user = _seed_user(db_session)
    tx = _tx(db_session, user, service_id="waec", quantity=2, amount="1800.00")
    body = _capture("waec_quantity_2_pay.json")
    result = translate_response(body, request_id="REQ", requested=Decimal("1800.00"))
    _svc(db_session).apply_provider_result(tx=tx, amount=tx.amount, result=result)
    assert tx.status == TransactionStatus.success
    assert len(tx.meta["delivered_items"]) == 3
    assert "delivery_issue" not in tx.meta


def test_pending_then_requery_delivered_persists_items(db_session):
    user = _seed_user(db_session)
    svc = _svc(db_session)
    tx = _tx(db_session, user, service_id="showmax", amount="8400.00")
    svc.apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result({}, amount="8400.00", status=BillDeliveryStatus.pending),
    )
    assert tx.status == TransactionStatus.processing
    assert "delivered_items" not in tx.meta and "delivery_issue" not in tx.meta

    requery = translate_response(
        _capture("showmax_requery.json"),
        request_id="REQ",
        requested=Decimal("8400.00"),
    )
    svc.apply_provider_result(tx=tx, amount=tx.amount, result=requery)
    db_session.expire_all()
    assert tx.status == TransactionStatus.success
    assert tx.meta["delivered_items"] == [
        {"kind": "voucher", "value": "PLACEHOLDER-VOUCHER", "serial": None}
    ]
    assert tx.meta["vtpass_transaction_id"]


def test_non_deliverable_service_gets_no_flag(db_session):
    user = _seed_user(db_session)
    tx = _tx(db_session, user, service_id="mtn")
    _svc(db_session).apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result({}),
    )
    assert tx.status == TransactionStatus.success
    assert "delivery_issue" not in tx.meta
    assert "delivered_items" not in tx.meta


# ── sync path backfill + reconcile stale read ───────────────────────────


class _RacingProvider(FakeVTPassClient):
    """Simulates a concurrent finalizer committing while the sync path
    awaits the provider: a Core UPDATE (bypasses the identity map)."""

    def __init__(self, db, meta: dict, raw: dict) -> None:
        super().__init__()
        self._db, self._meta, self._raw = db, meta, raw

    async def purchase_airtime(self, *, request_id, service_id, phone, amount_ngn):
        self._db.execute(
            update(Transaction.__table__)
            .where(Transaction.reference == request_id)
            .values(status=TransactionStatus.success, meta=self._meta)
        )
        self._db.commit()
        return BillPurchaseResponse(
            request_id=request_id,
            transaction_id="VT1",
            status=BillDeliveryStatus.delivered,
            code="000",
            requested_amount_ngn=amount_ngn,
            delivered_amount_ngn=amount_ngn,
            description="TRANSACTION SUCCESSFUL",
            raw=self._raw,
        )


async def _sync_buy(db_session, provider):
    user = _seed_user(db_session)
    svc = BillService(
        db=db_session,
        tx_svc=TransactionService(db=db_session),
        wallet_svc=WalletService(db=db_session),
        provider=provider,
        redis=FakeRedis(decode_responses=True),
    )
    return await svc.purchase_airtime(
        user_id=user.id,
        network="MTN",
        phone="08012345678",
        amount_ngn=Decimal("500.00"),
    )


@pytest.mark.asyncio
async def test_sync_final_branch_backfills_items_and_clears_issue(db_session):
    provider = _RacingProvider(
        db_session,
        meta={"service_id": "showmax", "delivery_issue": "items_missing"},
        raw={"Voucher": ["HELD"]},
    )
    res = await _sync_buy(db_session, provider)
    db_session.expire_all()
    tx = db_session.get(Transaction, res.tx.id)
    assert tx.meta["delivered_items"] == [{"kind": "voucher", "value": "HELD", "serial": None}]
    assert "delivery_issue" not in tx.meta


@pytest.mark.asyncio
async def test_sync_final_branch_without_items_changes_nothing(db_session):
    meta = {"service_id": "showmax", "delivery_issue": "items_missing"}
    provider = _RacingProvider(db_session, meta=meta, raw={})
    res = await _sync_buy(db_session, provider)
    db_session.expire_all()
    tx = db_session.get(Transaction, res.tx.id)
    assert tx.meta == meta


@pytest.mark.asyncio
async def test_sync_final_branch_keeps_existing_items(db_session):
    meta = {
        "service_id": "showmax",
        "delivered_items": [{"kind": "voucher", "value": "FIRST", "serial": None}],
    }
    provider = _RacingProvider(db_session, meta=meta, raw={"Voucher": ["LATE"]})
    res = await _sync_buy(db_session, provider)
    db_session.expire_all()
    assert db_session.get(Transaction, res.tx.id).meta == meta


def test_reconcile_sees_webhook_commit_made_during_requery(db_session):
    """The webhook commits during ``await provider.requery``; reconcile's
    lock query must read fresh state (expire + populate_existing), skip
    the final tx and leave the webhook's items alone."""
    from tests.workers.test_reconcile_bills import (
        _FakeRequeryProvider,
        _run_reconcile_bills,
        _seed_bill,
    )

    tx = _seed_bill(
        db_session,
        amount=Decimal("8400.00"),
        meta={"service_id": "showmax", "phone": "08011111111"},
    )
    first = [{"kind": "voucher", "value": "FIRST", "serial": None}]

    class _Provider(_FakeRequeryProvider):
        async def requery(self, *, request_id):
            # A second Session, like the webhook's: its commit must not
            # expire the reconcile session's identity map.
            with Session(db_session.get_bind()) as other:
                other.execute(
                    update(Transaction.__table__)
                    .where(Transaction.id == tx.id)
                    .values(
                        status=TransactionStatus.success,
                        meta={"service_id": "showmax", "delivered_items": first},
                    )
                )
                other.commit()
            return _result({"Voucher": ["SECOND"]}, amount="8400.00")

    out = _run_reconcile_bills(db_session, _Provider())
    assert out["skipped"] == 1 and out["settled"] == 0
    db_session.expire_all()
    fresh = db_session.get(Transaction, tx.id)
    assert fresh.meta["delivered_items"] == first


def test_reconcile_permanent_requery_keeps_items_committed_during_await(db_session):
    """Permanent-requery path writes tx.meta; it must re-read under the
    row lock. A webhook committing items (second Session) during the
    requery await must not be overwritten by a stale identity-map copy."""
    from app.integrations.vtpass.base import ProviderPermanentFailure
    from tests.workers.test_reconcile_bills import (
        _FakeRequeryProvider,
        _run_reconcile_bills,
        _seed_bill,
    )

    tx = _seed_bill(
        db_session,
        amount=Decimal("8400.00"),
        meta={"service_id": "showmax", "phone": "08011111111"},
    )
    first = [{"kind": "voucher", "value": "FIRST", "serial": None}]

    class _Provider(_FakeRequeryProvider):
        async def requery(self, *, request_id):
            with Session(db_session.get_bind()) as other:
                other.execute(
                    update(Transaction.__table__)
                    .where(Transaction.id == tx.id)
                    .values(
                        status=TransactionStatus.success,
                        meta={"service_id": "showmax", "delivered_items": first},
                    )
                )
                other.commit()
            raise ProviderPermanentFailure("vtpass 400")

    _run_reconcile_bills(db_session, _Provider())
    db_session.expire_all()
    fresh = db_session.get(Transaction, tx.id)
    assert fresh.status == TransactionStatus.success
    assert fresh.meta["delivered_items"] == first
    assert "requery_permanent_attempts" not in fresh.meta


# ── purchased_code fallback (formats observed in sandbox captures) ──────


@pytest.mark.parametrize(
    "service,raw,expected",
    [
        (
            "jamb",
            {"purchased_code": "Pin : 1234567890123456"},
            [{"kind": "pin", "value": "1234567890123456", "serial": None}],
        ),
        (
            "waec-registration",
            {"purchased_code": "Token: 1234567890123456789"},
            [{"kind": "token", "value": "1234567890123456789", "serial": None}],
        ),
        (
            "waec",
            {"purchased_code": "Serial No:WRN123456789, Pin: 123456789012||"
                               "Serial No:WRN987654321, Pin: 210987654321"},
            [
                {"kind": "pin", "value": "123456789012", "serial": "WRN123456789"},
                {"kind": "pin", "value": "210987654321", "serial": "WRN987654321"},
            ],
        ),
        ("jamb", {"purchased_code": ""}, []),
        ("showmax", {"purchased_code": "anything"}, []),
    ],
)
def test_extract_purchased_code_fallback(service, raw, expected):
    assert extract_delivered_items(service, raw) == expected


def test_structured_field_wins_over_purchased_code():
    raw = {"Pin": "Pin : 1111", "purchased_code": "Pin : 2222"}
    assert extract_delivered_items("jamb", raw)[0]["value"] == "1111"


# ── gift card codes ─────────────────────────────────────────────────────


def test_parse_code_pin_url():
    from app.services.delivered_items import parse_gift_card_codes

    items = parse_gift_card_codes(
        [{"code": "ABCD-1234", "pin": "9911", "claim_url": "https://claim.example/x",
          "expiry": "2027-01-01", "serial": "SER1"}]
    )
    assert items == [
        {"kind": "gift_card", "value": "ABCD-1234", "serial": "SER1", "pin": "9911",
         "url": "https://claim.example/x", "expires_at": "2027-01-01"}
    ]


def test_parse_card_number_only():
    from app.services.delivered_items import parse_gift_card_codes

    (item,) = parse_gift_card_codes([{"card_number": "5555000011112222", "card_pin": "1234"}])
    assert item["value"] == "5555000011112222"
    assert item["serial"] is None  # the card number was used as the value
    assert item["pin"] == "1234"
    assert item["url"] is None


def test_parse_unknown_keys_skipped_without_values_in_log(log_lines):
    from app.services.delivered_items import parse_gift_card_codes

    assert parse_gift_card_codes([{"mystery": "SECRET-VALUE-77", "other": "x"}]) == []
    text = " ".join(m for _, m in log_lines)
    assert "mystery" in text
    assert "SECRET-VALUE-77" not in text


def test_parse_string_element():
    from app.services.delivered_items import parse_gift_card_codes

    assert parse_gift_card_codes(["  XYZ-1 "]) == [{"kind": "gift_card", "value": "XYZ-1"}]
