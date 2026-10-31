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

from loguru import logger
from app.db.models._enums import TransactionStatus, TransactionType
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


def test_later_result_does_not_overwrite_items(db_session):
    user = _seed_user(db_session)
    svc = _svc(db_session)
    tx = _tx(db_session, user, service_id="showmax")
    svc.apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result({"Voucher": ["FIRST"]}),
    )
    first = list(tx.meta["delivered_items"])

    # What can actually occur: webhook / reconcile skip final txs, and a
    # same-status apply is a no-op transition. Either way a second result
    # carrying different codes must not replace the first.
    svc.apply_provider_result(
        tx=tx,
        amount=tx.amount,
        result=_result({"Voucher": ["SECOND"]}),
    )
    db_session.expire_all()
    assert tx.meta["delivered_items"] == first
    assert first[0]["value"] == "FIRST"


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
