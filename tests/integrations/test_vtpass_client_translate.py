"""Pure-function tests for translate_response — the envelope-to-
normalized-schema mapper shared by VTPassClient and /webhooks/vtpass.
The real HTTP calls are exercised against the VTPass sandbox during
sprint closure (V2); here we only verify that whatever JSON VTPass
produces is interpreted correctly."""

import json
from decimal import Decimal
from pathlib import Path

import pytest
from loguru import logger

from app.integrations.vtpass.client import _safe_decimal, translate_response
from app.integrations.vtpass.schemas import BillDeliveryStatus


@pytest.fixture
def caplog_loguru():
    records: list[tuple[str, str]] = []
    sink_id = logger.add(
        lambda m: records.append((m.record["level"].name, m.record["message"])),
        level="DEBUG",
    )
    yield records
    logger.remove(sink_id)


_CAPTURES = Path(__file__).resolve().parents[2] / "docs" / "captures" / "vtpass-education"


def load_capture(name: str) -> dict:
    """Real VTPass sandbox bodies, PINs/serials replaced by placeholders."""
    return json.loads((_CAPTURES / f"{name}.json").read_text())


def _trans(body: dict, request_id="TMP-X", requested=Decimal("500.00")):
    return translate_response(body, request_id=request_id, requested=requested)


def test_translate_success_envelope():
    body = {
        "code": "000",
        "response_description": "TRANSACTION SUCCESSFUL",
        "content": {
            "transactions": {
                "status": "delivered",
                "amount": "500",
                "transactionId": "vt_123",
            }
        },
    }
    r = _trans(body)
    assert r.status == BillDeliveryStatus.delivered
    assert r.code == "000"
    assert r.transaction_id == "vt_123"
    assert r.delivered_amount_ngn == Decimal("500.00")
    assert r.requested_amount_ngn == Decimal("500.00")


def test_translate_partial_delivery():
    body = {
        "code": "000",
        "response_description": "PARTIAL DELIVERY",
        "content": {
            "transactions": {
                "status": "delivered",
                "amount": "450",
                "transactionId": "vt_123",
            }
        },
    }
    r = _trans(body)
    assert r.status == BillDeliveryStatus.delivered
    assert r.requested_amount_ngn == Decimal("500.00")
    assert r.delivered_amount_ngn == Decimal("450.00")


def test_translate_pending_envelope():
    body = {
        "code": "099",
        "response_description": "Pending upstream confirmation",
        "content": {},
    }
    r = _trans(body)
    assert r.status == BillDeliveryStatus.pending
    assert r.delivered_amount_ngn == Decimal("0.00")


def test_translate_failed_envelope():
    body = {
        "code": "016",
        "response_description": "TRANSACTION FAILED",
        "content": {},
    }
    r = _trans(body)
    assert r.status == BillDeliveryStatus.failed
    assert r.delivered_amount_ngn == Decimal("0.00")
    assert r.raw == body


def test_translate_missing_content_transactions():
    """VTPass sometimes drops content.transactions on hard failures.
    Our code must not NoneType-crash."""
    body = {
        "code": "016",
        "response_description": "BAD AMOUNT",
        "content": None,
    }
    r = _trans(body)
    assert r.status == BillDeliveryStatus.failed
    assert r.transaction_id == ""


def test_safe_decimal_handles_strings_and_nones():
    assert _safe_decimal("500") == Decimal("500.00")
    assert _safe_decimal(None) == Decimal("0.00")
    assert _safe_decimal("not a number") == Decimal("0.00")
    assert _safe_decimal(500) == Decimal("500.00")
    assert _safe_decimal(Decimal("500.00")) == Decimal("500.00")


def test_translate_response_code_001_reads_nested_status():
    """Code 001 is the requery-success envelope. The actual delivery outcome
    lives in content.transactions.status; we must NOT blindly mark pending."""
    body = {
        "code": "001",
        "content": {"transactions": {"status": "delivered"}},
        "response_description": "OK",
    }
    out = _trans(body)
    assert out.status == BillDeliveryStatus.delivered

    body["content"]["transactions"]["status"] = "failed"
    out = _trans(body)
    assert out.status == BillDeliveryStatus.failed


def test_translate_response_code_001_nested_pending():
    """Code 001 with an unrecognised nested status (e.g. 'initiated') stays
    pending — reconcile worker will requery again."""
    body = {
        "code": "001",
        "content": {"transactions": {"status": "initiated"}},
        "response_description": "TRANSACTION QUERY",
    }
    out = _trans(body)
    assert out.status == BillDeliveryStatus.pending


def test_unknown_nested_status_logs_warning_without_body(caplog_loguru):
    body = {
        "code": "001",
        "content": {"transactions": {"status": "weirdword", "unique_element": "SECRET9"}},
        "response_description": "TRANSACTION QUERY",
    }
    out = translate_response(body, request_id="req-1", requested=Decimal("100"))
    assert out.status == BillDeliveryStatus.pending
    warns = [m for lvl, m in caplog_loguru if lvl == "WARNING"]
    assert any("weirdword" in m and "req-1" in m for m in warns)
    assert not any("SECRET9" in m for m in warns)


def test_known_nested_pending_does_not_warn(caplog_loguru):
    body = {"code": "001", "content": {"transactions": {"status": "initiated"}}}
    translate_response(body, request_id="req-2", requested=Decimal("100"))
    assert not [m for lvl, m in caplog_loguru if lvl == "WARNING"]


def test_translate_response_code_089_is_pending():
    """Code 089 must still be treated as pending after the code 001
    reclassification (regression guard)."""
    body = {
        "code": "089",
        "response_description": "REQUEST IS PROCESSING, PLEASE WAIT",
        "content": {},
    }
    out = _trans(body)
    assert out.status == BillDeliveryStatus.pending


def test_translate_response_code_016_is_failed():
    """Code 016 TRANSACTION FAILED → permanent failure (regression guard)."""
    body = {
        "code": "016",
        "response_description": "TRANSACTION FAILED",
        "content": {},
    }
    out = _trans(body)
    assert out.status == BillDeliveryStatus.failed


def test_quantity_two_delivered_amount_is_full_total():
    # Sandbox capture: waec quantity=2 -> amount 1800 (== unit_price 900 x 2),
    # so VTPass already reports the full total in `amount`.
    body = load_capture("waec_quantity_2_pay")
    r = translate_response(body, request_id="T", requested=Decimal("1800.00"))
    assert r.status == BillDeliveryStatus.delivered
    assert r.delivered_amount_ngn == Decimal("1800.00")


def test_quantity_two_requery_delivered_amount_is_full_total():
    body = load_capture("waec_quantity_2_requery")
    r = translate_response(body, request_id="T", requested=Decimal("1800.00"))
    assert r.status == BillDeliveryStatus.delivered
    assert r.delivered_amount_ngn == Decimal("1800.00")


# ── 000/044 must read content.transactions.status (sandbox pending capture) ──

import pytest  # noqa: E402


@pytest.mark.parametrize("code", ["000", "044"])
@pytest.mark.parametrize(
    "nested,expected",
    [
        ("pending", BillDeliveryStatus.pending),
        ("processing", BillDeliveryStatus.pending),
        ("initiated", BillDeliveryStatus.pending),
        ("failed", BillDeliveryStatus.failed),
        ("reversed", BillDeliveryStatus.failed),
        ("delivered", BillDeliveryStatus.delivered),
        ("", BillDeliveryStatus.delivered),
        (None, BillDeliveryStatus.delivered),
    ],
)
def test_success_codes_read_nested_status(code, nested, expected):
    tx = {"transactionId": "vt_1", "amount": "500"}
    if nested is not None:
        tx["status"] = nested
    r = _trans({"code": code, "response_description": "X", "content": {"transactions": tx}})
    assert r.status == expected
    if expected != BillDeliveryStatus.delivered:
        assert r.delivered_amount_ngn == Decimal("0.00")


@pytest.mark.parametrize("name", ["showmax_pending_pay", "showmax_pending_requery",
                                  "waec_pending_pay", "waec_pending_requery"])
def test_captured_sandbox_pending_is_pending_despite_code_000(name):
    body = load_capture(name)
    assert body["code"] == "000"
    r = translate_response(body, request_id="T", requested=Decimal("8400.00"))
    assert r.status == BillDeliveryStatus.pending


@pytest.mark.parametrize("name", ["jamb_pay", "jamb_requery", "waec_registration_pay",
                                  "waec_registration_requery"])
def test_captured_delivered_stays_delivered(name):
    r = translate_response(load_capture(name), request_id="T", requested=Decimal("7700.00"))
    assert r.status == BillDeliveryStatus.delivered


def test_code_001_reversed_is_failed():
    r = _trans({"code": "001", "content": {"transactions": {"status": "reversed"}}})
    assert r.status == BillDeliveryStatus.failed


# ── Ambiguous codes must never read as a failure (they refund the user) ──
#
# VTPass docs: "Take any response that differs from the guidelines provided
# here as pending" and requery. docs/captures/vtpass-ambiguous-codes holds the
# real sandbox bodies.

_AMBIGUOUS_CAPTURES = _CAPTURES.parent / "vtpass-ambiguous-codes"


def load_ambiguous(name: str) -> dict:
    return json.loads((_AMBIGUOUS_CAPTURES / f"{name}.json").read_text())["body"]


@pytest.mark.parametrize(
    "name",
    ["pay-unexpected-number", "pay-repeat-same-request-id", "requery-unknown-id"],
)
@pytest.mark.parametrize("pay_response", [True, False])
def test_captured_ambiguous_codes_are_pending(name, pay_response):
    r = translate_response(
        load_ambiguous(name), request_id="T", requested=Decimal("50.00"),
        pay_response=pay_response,
    )
    assert r.status == BillDeliveryStatus.pending
    assert r.delivered_amount_ngn == Decimal("0.00")


@pytest.mark.parametrize("pay_response", [True, False])
@pytest.mark.parametrize("body", [{}, {"code": ""}, {"code": "019"}, {"code": "999"}])
def test_missing_or_unlisted_codes_are_pending(body, pay_response):
    r = translate_response(
        body, request_id="T", requested=Decimal("50.00"), pay_response=pay_response,
    )
    assert r.status == BillDeliveryStatus.pending


@pytest.mark.parametrize("code", ["016", "040", "091"])
@pytest.mark.parametrize("pay_response", [True, False])
def test_transaction_level_failures_are_final_everywhere(code, pay_response):
    r = translate_response(
        {"code": code}, request_id="T", requested=Decimal("50.00"),
        pay_response=pay_response,
    )
    assert r.status == BillDeliveryStatus.failed


@pytest.mark.parametrize(
    "code",
    ["010", "011", "012", "013", "017", "018", "021", "022", "023", "024",
     "027", "028", "030", "031", "032", "034", "035", "085", "087"],
)
def test_request_rejections_fail_a_pay_but_not_a_requery(code):
    """087 on /api/pay means this purchase was refused. 087 on /api/requery
    means the *query* was refused and says nothing about the bill: reading it
    as failed would refund every in-flight purchase during a credentials or
    IP-whitelist fault."""
    body = {"code": code, "response_description": "X"}
    pay = translate_response(
        body, request_id="T", requested=Decimal("50.00"), pay_response=True,
    )
    other = translate_response(body, request_id="T", requested=Decimal("50.00"))
    assert pay.status == BillDeliveryStatus.failed
    assert other.status == BillDeliveryStatus.pending
