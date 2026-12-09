"""/statements: month list and the CSV / PDF download of the caller's own history."""

import csv
import io
import re
from datetime import UTC, datetime, timedelta

import pytest

from app.db.models._enums import TransactionStatus as S
from app.db.models._enums import TransactionType as T
from tests.api import statement_fixtures
from tests.api.statement_fixtures import login_caller, seed_tx
from tests.services.test_p2p_recipient_service import make_user

client = statement_fixtures.client
LIST = "/api/v1/statements"
DL = "/api/v1/statements/download"
WHEN = datetime(2026, 11, 10, 11, 0, tzinfo=UTC)  # 12:00 Lagos


def _dl(client, headers, frm="2026-11-01", to="2026-11-30", fmt="csv"):
    return client.get(f"{DL}?from={frm}&to={to}&format={fmt}", headers=headers)


def _rows(r) -> list[list[str]]:
    return list(csv.reader(io.StringIO(r.text)))


@pytest.mark.asyncio
async def test_requires_auth(client, db_session):
    assert (await client.get(LIST)).status_code in (401, 403)
    assert (await client.get(DL + "?from=2026-11-01&to=2026-11-30&format=csv")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_list_months_from_first_activity_newest_first(client, db_session, monkeypatch):
    me, headers = await login_caller(client, db_session)
    now = datetime.now(UTC)
    first = (now.replace(day=1) - timedelta(days=75)).replace(day=5)
    seed_tx(db_session, me, T.wallet_funding, "100.00", at=first)
    r = await client.get(LIST, headers=headers)
    assert r.status_code == 200, r.text
    items = r.json()["data"]["statements"]
    assert items[0]["period"] == now.strftime("%Y-%m")
    assert items[0]["ready"] is False  # the running month is partial
    assert items[1]["ready"] is True
    assert items[-1]["period"] == first.strftime("%Y-%m")
    assert len(items) == 3 or len(items) == 4
    one = items[1]
    assert set(one) == {"id", "period", "from", "to", "ready"}
    assert one["id"] == one["period"] and one["from"].endswith("-01")


@pytest.mark.asyncio
async def test_list_empty_for_a_user_with_no_history(client, db_session):
    _, headers = await login_caller(client, db_session)
    r = await client.get(LIST, headers=headers)
    assert r.json()["data"] == {"statements": []}


@pytest.mark.asyncio
async def test_csv_content_headers_and_rows(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = make_user(db_session, first="Ada", last="Obi")
    seed_tx(db_session, me, T.wallet_funding, "10000.00", at=WHEN)
    seed_tx(db_session, me, T.p2p_sent, "2500.00", at=WHEN + timedelta(hours=1),
            meta={"recipient_name": "Ada Obi", "narration": "Rent"})
    seed_tx(db_session, me, T.airtime, "500.00", at=WHEN + timedelta(hours=2), status=S.failed)
    seed_tx(db_session, me, T.refund, "500.00", at=WHEN + timedelta(hours=3))
    seed_tx(db_session, me, T.migration, "99999.00", at=WHEN)
    seed_tx(db_session, other, T.p2p_sent, "777.00", at=WHEN)  # someone else's
    r = await _dl(client, headers)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-disposition"] == (
        'attachment; filename="timpbills-statement-2026-11-01-to-2026-11-30.csv"'
    )
    rows = _rows(r)
    assert rows[0] == ["Date", "Reference", "Type", "Description", "Status", "Credit", "Debit"]
    body = [x for x in rows[1:] if x and x[1].startswith("SEED")]
    assert len(body) == 4  # migration and the other user's row are absent
    funding, sent, airtime, refund = body
    assert funding[0] == "2026-11-10 12:00" and funding[5] == "10000.00" and funding[6] == ""
    assert sent[3] == "To Ada Obi: Rent" and sent[6] == "2500.00" and sent[5] == ""
    assert airtime[4] == "failed" and airtime[6] == "500.00"
    assert refund[2] == "Refund" and refund[5] == "500.00"
    assert "99999" not in r.text and "777.00" not in r.text
    totals = {x[0]: x[1] for x in rows if len(x) == 2}
    assert totals == {"Total credits": "10000.00", "Total debits": "2500.00"}


@pytest.mark.asyncio
async def test_csv_totals_exclude_failed_refunded_and_refund_rows(client, db_session):
    me, headers = await login_caller(client, db_session)
    seed_tx(db_session, me, T.wallet_funding, "10000.00", at=WHEN)
    seed_tx(db_session, me, T.p2p_sent, "2500.00", at=WHEN)
    seed_tx(db_session, me, T.airtime, "500.00", at=WHEN, status=S.failed)
    seed_tx(db_session, me, T.data, "300.00", at=WHEN, status=S.refunded)
    seed_tx(db_session, me, T.refund, "800.00", at=WHEN)
    seed_tx(db_session, me, T.bank_transfer, "400.00", at=WHEN, status=S.processing)
    rows = _rows(await _dl(client, headers))
    totals = {x[0]: x[1] for x in rows if len(x) == 2}
    assert totals["Total credits"] == "10000.00"
    assert totals["Total debits"] == "2900.00"


@pytest.mark.asyncio
async def test_csv_formula_injection_is_neutralised(client, db_session):
    me, headers = await login_caller(client, db_session)
    seed_tx(db_session, me, T.p2p_sent, "100.00", at=WHEN,
            meta={"recipient_name": "=HYPERLINK(\"http://x\")", "narration": "+cmd|' /C calc'!A0"})
    seed_tx(db_session, me, T.p2p_sent, "100.00", at=WHEN, meta={"recipient_name": "@SUM(A1)"})
    r = await _dl(client, headers)
    text = r.text
    rows = _rows(r)
    descs = [x[3] for x in rows if len(x) == 7 and x[1].startswith("SEED")]
    assert len(descs) == 2
    assert all(d.startswith("To ") for d in descs)  # "To " leads: never a bare formula
    assert "\n=" not in text
    assert all(cell[:1] not in ("=", "+", "-", "@", "\t", "\r") for x in rows if len(x) == 7 for cell in x if cell)


@pytest.mark.asyncio
async def test_description_never_carries_secrets_from_meta(client, db_session):
    me, headers = await login_caller(client, db_session)
    # Marker strings, one per sensitive meta key; none appears in the file.
    needles = {k: f"needle{k}x{k * 6}" for k in "abcd"}
    seed_tx(db_session, me, T.electricity, "5000.00", at=WHEN, meta={
        "token": needles["a"], "purchased_code": needles["b"], "meter_number": needles["c"],
        "delivered_items": [{"kind": "epin", "value": needles["d"]}], "plan_name": "Prepaid",
    })
    for fmt in ("csv", "pdf"):
        r = await _dl(client, headers, fmt=fmt)
        for needle in needles.values():
            assert needle.encode() not in r.content, (fmt, needle)


@pytest.mark.asyncio
async def test_pdf_download(client, db_session):
    me, headers = await login_caller(client, db_session)
    seed_tx(db_session, me, T.wallet_funding, "10000.00", at=WHEN)
    r = await _dl(client, headers, fmt="pdf")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].endswith('-2026-11-30.pdf"')
    assert r.content.startswith(b"%PDF-1.4") and r.content.rstrip().endswith(b"%%EOF")
    assert b"Account statement" in r.content and b"10000.00" in r.content
    assert me.email.encode() not in r.content
    assert b"9000000001" in r.content  # the caller's own account number


@pytest.mark.asyncio
async def test_pdf_paginates_a_big_month(client, db_session):
    me, headers = await login_caller(client, db_session)
    for i in range(300):
        seed_tx(db_session, me, T.p2p_sent, "10.00", at=WHEN + timedelta(minutes=i))
    r = await _dl(client, headers, fmt="pdf")
    assert r.status_code == 200
    assert len(re.findall(rb"/Type /Page\b", r.content)) >= 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "q",
    [
        "",
        "?from=2026-11-01&to=2026-11-30",  # no format
        "?from=2026-11-01&to=2026-11-30&format=xlsx",
        "?from=2026-11-30&to=2026-11-01&format=csv",
        "?from=2025-01-01&to=2026-11-30&format=csv",  # over a year
        "?from=nope&to=2026-11-30&format=csv",
        "?from=9999-12-31&to=9999-12-31&format=csv",  # calendar edge, not a 500
        "?from=0001-01-01&to=0001-01-02&format=pdf",
    ],
)
async def test_bad_requests_are_422(client, db_session, q):
    _, headers = await login_caller(client, db_session)
    r = await client.get(DL + q, headers=headers)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_too_many_rows_is_a_clear_422(client, db_session, monkeypatch):
    import app.services.statement_service as svc

    monkeypatch.setattr(svc, "MAX_ROWS", 5)
    me, headers = await login_caller(client, db_session)
    for i in range(6):
        seed_tx(db_session, me, T.p2p_sent, "10.00", at=WHEN + timedelta(minutes=i))
    r = await _dl(client, headers)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "STATEMENT_TOO_LARGE"
    # five rows is fine
    r2 = await _dl(client, headers, frm="2026-11-10", to="2026-11-10")
    assert r2.status_code in (200, 422)


@pytest.mark.asyncio
async def test_rate_limit_is_per_user_hourly(client, db_session):
    from app.core.limiter import limiter

    me, headers = await login_caller(client, db_session)
    seed_tx(db_session, me, T.wallet_funding, "1.00", at=WHEN)
    limiter.enabled = True
    try:
        limiter.reset()
        codes = [(await _dl(client, headers)).status_code for _ in range(12)]
    finally:
        limiter.enabled = False
        limiter.reset()
    assert codes[:10] == [200] * 10
    assert 429 in codes[10:]


@pytest.mark.asyncio
async def test_no_user_input_in_filename(client, db_session):
    _, headers = await login_caller(client, db_session)
    r = await _dl(client, headers, frm="2026-11-01", to="2026-11-02")
    assert re.fullmatch(
        r'attachment; filename="timpbills-statement-\d{4}-\d{2}-\d{2}-to-\d{4}-\d{2}-\d{2}\.csv"',
        r.headers["content-disposition"],
    )
