"""Real AnchorClient: wire behaviour, using httpx.MockTransport.

Bodies are structural copies of the 2026-12-01 sandbox captures (capture
number in each test name); ids and keys are placeholders.
"""

import logging

import httpx
import pytest

from app.core.config import settings
from app.integrations.anchor import client as anchor_client
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.errors import (
    AnchorDuplicateReference,
    AnchorError,
    AnchorUnavailable,
)

KEY = "anchor-test-key-placeholder-123"


def _transfer_body(ttype, status, reference, amount, failure=None):
    attrs = {
        "reference": reference,
        "createdAt": "2026-12-01T22:12:17",
        "reason": "probe",
        "amount": amount,
        "amountString": "0.00",
        "currencyObject": {"currency": "NGN", "decimalPlaces": 2},
        "currency": "NGN",
        "status": status,
    }
    if failure:
        attrs["failureReason"] = failure
    return {"data": {"id": "1-anc_trsf", "type": ttype, "attributes": attrs}}


@pytest.fixture
def make_client(monkeypatch):
    """Build an AnchorClient whose shared httpx client uses a MockTransport."""
    monkeypatch.setattr(settings, "ANCHOR_API_KEY", KEY)
    monkeypatch.setattr(settings, "ANCHOR_BASE_URL", "https://anchor.test")
    sleeps: list[float] = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(anchor_client, "_sleep", fake_sleep)

    def build(handler):
        mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(anchor_client, "_shared_client", mock)
        c = AnchorClient()
        c.sleeps = sleeps  # type: ignore[attr-defined]
        return c

    return build


BOOK_KW = {
    "source_account_id": "src-anc_acc",
    "destination_account_id": "dst-anc_acc",
    "amount_kobo": 5000000,
    "reference": "probe-bk-ma-1",
    "reason": "probe",
}


async def test_book_transfer_completed_parses_cap71(make_client):
    seen = {}

    def handler(req):
        seen["body"] = req.read()
        seen["url"] = str(req.url)
        return httpx.Response(
            201, json=_transfer_body("BOOK_TRANSFER", "COMPLETED", "probe-bk-ma-1", 5000000)
        )

    res = await make_client(handler).create_book_transfer(**BOOK_KW)
    assert res.status == "COMPLETED"
    assert res.amount_kobo == 5000000
    assert res.kind == "BOOK"
    assert res.failure_reason is None
    assert seen["url"] == "https://anchor.test/api/v1/transfers"
    assert b'"BookTransfer"' in seen["body"] and b'"destinationAccount"' in seen["body"]


async def test_failed_transfer_is_result_not_error_cap114(make_client):
    body = _transfer_body(
        "BOOK_TRANSFER", "FAILED", "probe-bk-fail-1", 9000000, "INSUFFICIENT_BALANCE"
    )
    res = await make_client(lambda r: httpx.Response(201, json=body)).create_book_transfer(
        **{**BOOK_KW, "amount_kobo": 9000000}
    )
    assert res.status == "FAILED"
    assert res.failure_reason == "INSUFFICIENT_BALANCE"


async def test_duplicate_reference_raises_duplicate_cap32(make_client):
    body = {
        "errors": [
            {
                "title": "Bad Request",
                "status": "400",
                "detail": "Transfer with reference probenip0001 already exists",
            }
        ]
    }
    c = make_client(lambda r: httpx.Response(400, json=body))
    with pytest.raises(AnchorDuplicateReference) as ei:
        await c.create_book_transfer(**BOOK_KW)
    assert ei.value.status == 400


async def test_other_4xx_is_anchor_error_with_status_and_detail(make_client):
    body = {"errors": [{"title": "Bad Request", "status": "400", "detail": "bad destination"}]}
    c = make_client(lambda r: httpx.Response(400, json=body))
    with pytest.raises(AnchorError) as ei:
        await c.create_book_transfer(**BOOK_KW)
    assert not isinstance(ei.value, (AnchorDuplicateReference, AnchorUnavailable))
    assert (ei.value.status, ei.value.detail) == (400, "bad destination")


async def test_get_by_reference_404_returns_none(make_client):
    # No 404 capture exists for by-reference; shape is the standard errors body.
    body = {"errors": [{"title": "Not Found", "status": "404", "detail": "not found"}]}
    c = make_client(lambda r: httpx.Response(404, json=body))
    assert await c.get_transfer_by_reference("nope") is None


async def test_get_by_reference_parses_failed_nip_cap116(make_client):
    body = _transfer_body(
        "NIP_TRANSFER", "FAILED", "probe-nip-fail-1", 9000000, "INSUFFICIENT_BALANCE"
    )
    c = make_client(lambda r: httpx.Response(200, json=body))
    res = await c.get_transfer_by_reference("probe-nip-fail-1")
    assert res is not None
    assert (res.kind, res.status, res.failure_reason) == ("NIP", "FAILED", "INSUFFICIENT_BALANCE")


async def test_get_retries_on_503_then_succeeds_cap29(make_client):
    calls = []
    ok = _transfer_body("NIP_TRANSFER", "COMPLETED", "r1", 10000)

    def handler(req):
        calls.append(1)
        if len(calls) <= 2:
            return httpx.Response(503, text="<html>503 Service Temporarily Unavailable</html>")
        return httpx.Response(200, json=ok)

    c = make_client(handler)
    res = await c.get_transfer_by_reference("r1")
    assert res is not None and res.status == "COMPLETED"
    assert len(calls) == 3
    assert c.sleeps == [0.5, 1.0]


async def test_get_gives_up_after_three_retries(make_client):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(503, text="<html></html>")

    c = make_client(handler)
    with pytest.raises(AnchorUnavailable):
        await c.get_balance("acc")
    assert len(calls) == 4
    assert c.sleeps == [0.5, 1.0, 2.0]


async def test_post_not_retried_on_503_cap29(make_client):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(503, text="<html>503</html>")

    c = make_client(handler)
    with pytest.raises(AnchorUnavailable):
        await c.create_book_transfer(**BOOK_KW)
    assert len(calls) == 1
    assert c.sleeps == []


async def test_post_not_retried_on_timeout(make_client):
    calls = []

    def handler(req):
        calls.append(1)
        raise httpx.ReadTimeout("slow", request=req)

    c = make_client(handler)
    with pytest.raises(AnchorUnavailable):
        await c.create_book_transfer(**BOOK_KW)
    assert len(calls) == 1


async def test_auth_header_sent_and_never_logged(make_client, caplog):
    seen = {}

    def handler(req):
        seen["key"] = req.headers.get("x-anchor-key")
        seen["ct"] = req.headers.get("content-type")
        return httpx.Response(503, text="boom")

    c = make_client(handler)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AnchorUnavailable) as ei:
            await c.create_book_transfer(**BOOK_KW)
    assert seen["key"] == KEY
    assert seen["ct"] == "application/json"
    assert KEY not in caplog.text
    assert KEY not in str(ei.value) and KEY not in repr(ei.value) and KEY not in repr(c)


async def test_balance_parses_cap15(make_client):
    body = {
        "data": {"availableBalance": 100000000, "ledgerBalance": 100000000, "hold": 0, "pending": 0}
    }
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        return httpx.Response(200, json=body)

    bal = await make_client(handler).get_balance("17955929736520-anc_acc")
    assert (bal.available_kobo, bal.ledger_kobo, bal.hold_kobo, bal.pending_kobo) == (
        100000000,
        100000000,
        0,
        0,
    )
    assert seen["url"].endswith("/api/v1/accounts/balance/17955929736520-anc_acc")


async def test_list_org_accounts_filters_cap17(make_client):
    seen = {}
    body = {
        "data": [
            {
                "id": "17955929739692-anc_acc",
                "type": "DepositAccount",
                "attributes": {"type": "FBO", "availableBalance": 0, "status": "ACTIVE"},
            }
        ]
    }

    def handler(req):
        seen["url"] = str(req.url)
        return httpx.Response(200, json=body)

    accounts = await make_client(handler).list_org_accounts("FBO")
    assert seen["url"] == "https://anchor.test/api/v1/accounts?accountType=FBO"
    assert [(a.id, a.account_type) for a in accounts] == [("17955929739692-anc_acc", "FBO")]


async def test_unreadable_2xx_transfer_is_unavailable_not_success(make_client):
    c = make_client(lambda r: httpx.Response(201, json={"data": {}}))
    with pytest.raises(AnchorUnavailable):
        await c.create_book_transfer(**BOOK_KW)


async def test_path_segments_are_escaped(make_client):
    seen = []

    def handler(req):
        seen.append(req.url.raw_path.decode())
        return httpx.Response(404, json={"errors": []})

    c = make_client(handler)
    assert await c.get_transfer_by_reference("a/b?c#d") is None
    with pytest.raises(AnchorError):
        await c.get_balance("x/y?z#w")
    assert seen[0] == "/api/v1/transfers/by-reference/a%2Fb%3Fc%23d"
    assert seen[1] == "/api/v1/accounts/balance/x%2Fy%3Fz%23w"


async def test_duplicate_detection_is_case_insensitive(make_client):
    body = {
        "errors": [{"title": "Bad Request", "status": "400", "detail": "Reference ALREADY EXISTS"}]
    }
    c = make_client(lambda r: httpx.Response(400, json=body))
    with pytest.raises(AnchorDuplicateReference):
        await c.create_book_transfer(**BOOK_KW)
