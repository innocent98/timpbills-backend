"""Gap 16: GET /notifications, unread count, mark one read, mark all read."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.db.models.inbox_notification import InboxNotification
from app.db.models.user import KycLevel, User
from tests.api import statement_fixtures
from tests.api.statement_fixtures import login_caller

client = statement_fixtures.client  # the shared async client fixture
URL = "/api/v1/notifications"
KEYS = {
    "id", "type", "title", "body", "reference", "destination", "read", "read_at", "created_at",
}


def _data(r, status=200):
    assert r.status_code == status, r.text
    return r.json()["data"]


def _seed(db, user_id, n, *, start=None, event="bill_success"):
    base = start or datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    rows = []
    for i in range(n):
        row = InboxNotification(
            user_id=user_id,
            event=event,
            title=f"Title {i}",
            body=f"Body {i}",
            reference=f"REF{i}",
        )
        row.created_at = base + timedelta(minutes=i)
        db.add(row)
        rows.append(row)
    db.commit()
    return rows


def _stranger(db) -> User:
    u = User(
        email="stranger@test.co",
        phone="+2348019990001",
        full_name="Someone Else",
        password_hash="x",
        kyc_level=KycLevel.tier_1,
    )
    db.add(u)
    db.commit()
    return u


@pytest.mark.asyncio
async def test_empty_inbox(client, db_session):
    _, headers = await login_caller(client, db_session)
    data = _data(await client.get(URL, headers=headers))
    assert data == {"notifications": [], "unread_count": 0, "next_cursor": None}


@pytest.mark.asyncio
async def test_requires_auth(client, db_session):
    for r in (
        await client.get(URL),
        await client.get(f"{URL}/unread-count"),
        await client.post(f"{URL}/read-all"),
        await client.post(f"{URL}/{uuid4()}/read"),
    ):
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_list_newest_first_with_shape(client, db_session):
    me, headers = await login_caller(client, db_session)
    _seed(db_session, me.id, 3)
    data = _data(await client.get(URL, headers=headers))
    items = data["notifications"]
    assert [n["title"] for n in items] == ["Title 2", "Title 1", "Title 0"]
    assert set(items[0]) == KEYS
    first = items[0]
    assert first["type"] == "bill_success"
    assert first["reference"] == "REF2"
    assert first["read"] is False and first["read_at"] is None
    assert data["unread_count"] == 3
    assert data["next_cursor"] is None


@pytest.mark.asyncio
async def test_paging_by_cursor(client, db_session):
    me, headers = await login_caller(client, db_session)
    _seed(db_session, me.id, 5)
    page1 = _data(await client.get(URL, params={"limit": 2}, headers=headers))
    assert [n["title"] for n in page1["notifications"]] == ["Title 4", "Title 3"]
    page2 = _data(
        await client.get(
            URL,
            params={"limit": 2, "cursor": page1["next_cursor"]},
            headers=headers,
        )
    )
    assert [n["title"] for n in page2["notifications"]] == ["Title 2", "Title 1"]
    page3 = _data(
        await client.get(
            URL,
            params={"limit": 2, "cursor": page2["next_cursor"]},
            headers=headers,
        )
    )
    assert [n["title"] for n in page3["notifications"]] == ["Title 0"]
    assert page3["next_cursor"] is None


@pytest.mark.asyncio
async def test_bad_cursor_and_limit(client, db_session):
    _, headers = await login_caller(client, db_session)
    r = await client.get(URL, params={"cursor": "not-a-cursor"}, headers=headers)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "INVALID_CURSOR"
    for limit in (0, 51):
        r = await client.get(URL, params={"limit": limit}, headers=headers)
        assert r.status_code == 422
        assert r.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_only_my_rows(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = _stranger(db_session)
    _seed(db_session, me.id, 1)
    _seed(db_session, other.id, 4)
    data = _data(await client.get(URL, headers=headers))
    assert len(data["notifications"]) == 1
    assert data["unread_count"] == 1
    assert _data(await client.get(f"{URL}/unread-count", headers=headers)) == {"unread_count": 1}


@pytest.mark.asyncio
async def test_mark_one_read_is_idempotent(client, db_session):
    me, headers = await login_caller(client, db_session)
    rows = _seed(db_session, me.id, 2)
    target = str(rows[0].id)
    first = _data(await client.post(f"{URL}/{target}/read", headers=headers))
    assert first["notification"]["id"] == target
    assert first["notification"]["read"] is True
    assert first["notification"]["read_at"]
    assert first["unread_count"] == 1
    again = _data(await client.post(f"{URL}/{target}/read", headers=headers))
    assert again["notification"]["read_at"] == first["notification"]["read_at"]
    assert again["unread_count"] == 1


@pytest.mark.asyncio
async def test_mark_read_foreign_unknown_or_garbage_is_404(client, db_session):
    _, headers = await login_caller(client, db_session)
    other = _stranger(db_session)
    theirs = _seed(db_session, other.id, 1)[0]
    for ident in (str(theirs.id), str(uuid4()), "not-a-uuid"):
        r = await client.post(f"{URL}/{ident}/read", headers=headers)
        assert r.status_code == 404, ident
        assert r.json()["error"]["code"] == "NOTIFICATION_NOT_FOUND"
    db_session.refresh(theirs)
    assert theirs.read_at is None


@pytest.mark.asyncio
async def test_read_all_marks_only_mine(client, db_session):
    me, headers = await login_caller(client, db_session)
    other = _stranger(db_session)
    _seed(db_session, me.id, 3)
    _seed(db_session, other.id, 2)
    data = _data(await client.post(f"{URL}/read-all", headers=headers))
    assert data == {"marked": 3, "unread_count": 0}
    assert _data(await client.post(f"{URL}/read-all", headers=headers)) == {
        "marked": 0,
        "unread_count": 0,
    }
    still = db_session.query(InboxNotification).filter_by(user_id=other.id, read_at=None).count()
    assert still == 2
