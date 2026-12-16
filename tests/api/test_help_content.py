"""Gap 17: GET /help serves the FAQ and support contacts from a content file,
so copy changes ship with a backend deploy instead of an app release."""

import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.services import help_content
from app.services.help_content import HelpContentInvalid, load_help_content

URL = "/api/v1/help"

_SAMPLE = {
    "version": "2026-12-09.1",
    "contacts": {
        "email": "support@example.com",
        "phone": "+2340000000000",
        "phone_display": "+234 000 000 0000",
        "whatsapp_url": "https://wa.me/2340000000000",
        "hours": "Placeholder hours",
    },
    "categories": [
        {"id": "wallet", "title": "Wallet"},
        {"id": "security", "title": "Security"},
    ],
    "faqs": [
        {
            "id": "w1",
            "category": "wallet",
            "question": "Placeholder question one?",
            "answer": "Placeholder answer.\n\nSecond paragraph.",
        },
        {
            "id": "s1",
            "category": "security",
            "question": "Placeholder question two?",
            "answer": "Placeholder answer two.",
        },
    ],
}


def _write(tmp_path, content) -> str:
    p = tmp_path / "help.json"
    p.write_text(json.dumps(content))
    return str(p)


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
def sample(tmp_path, monkeypatch):
    path = _write(tmp_path, _SAMPLE)
    monkeypatch.setattr(help_content, "CONTENT_PATH", path)
    help_content.current.cache_clear()
    yield
    help_content.current.cache_clear()


def test_the_shipped_file_is_valid():
    help_content.current.cache_clear()
    content = help_content.current()
    assert content.contacts.email
    assert content.version


@pytest.mark.asyncio
async def test_public_shape_and_order(client, sample):
    r = await client.get(URL)  # no token: help is reachable before sign-in
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert set(data) == {"version", "contacts", "categories", "faqs"}
    assert set(data["contacts"]) == {"email", "phone", "phone_display", "whatsapp_url", "hours"}
    assert [f["id"] for f in data["faqs"]] == ["w1", "s1"]  # file order kept
    assert set(data["faqs"][0]) == {"id", "category", "question", "answer"}
    assert data["faqs"][0]["answer"] == "Placeholder answer.\n\nSecond paragraph."
    assert "max-age=" in r.headers["cache-control"]
    assert r.headers["etag"]


@pytest.mark.asyncio
async def test_etag_gives_304(client, sample):
    first = await client.get(URL)
    again = await client.get(URL, headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304
    assert again.content == b""


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c["faqs"].append(dict(c["faqs"][0])),  # duplicate faq id
        lambda c: c["faqs"][0].update(category="nope"),  # unknown category
        lambda c: c["faqs"][0].update(question=" "),  # blank question
        lambda c: c["contacts"].update(email="not-an-email"),
        lambda c: c["contacts"].update(whatsapp_url="http://wa.me/1"),  # not https
        lambda c: c["categories"].append({"id": "wallet", "title": "Again"}),
        lambda c: c.update(extra="field"),
    ],
)
def test_invalid_content_is_refused(tmp_path, mutate):
    content = json.loads(json.dumps(_SAMPLE))
    mutate(content)
    with pytest.raises(HelpContentInvalid):
        load_help_content(_write(tmp_path, content))


def test_contacts_may_be_null(tmp_path):
    content = json.loads(json.dumps(_SAMPLE))
    content["contacts"] = {k: None for k in content["contacts"]}
    content["faqs"], content["categories"] = [], []
    loaded = load_help_content(_write(tmp_path, content))
    assert loaded.contacts.email is None and loaded.faqs == []
