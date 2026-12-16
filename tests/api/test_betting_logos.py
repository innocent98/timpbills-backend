"""logo_url on betting providers and the betting logo file route."""

import hashlib

import pytest

import tests.api.test_betting as betting_mod
from app.services import betting_logos
from app.services.bank_logos import LogoRegistry
from tests.api.test_betting import URL
from tests.e2e.test_auth_full_flows import _seed_logged_in_user

client = betting_mod.client
_betting_on = betting_mod._betting_on

PNG = b"\x89PNG\r\n\x1a\nplaceholder-bytes"  # not a real image
V = hashlib.sha256(PNG).hexdigest()[:10]


@pytest.fixture(autouse=True)
def logos(tmp_path, monkeypatch):
    (tmp_path / "bet9ja.png").write_bytes(PNG)
    (tmp_path / "README.md").write_text("not a logo")
    reg = LogoRegistry(tmp_path, betting_logos.NAME, betting_logos.ROUTE_PREFIX)
    monkeypatch.setattr(betting_logos, "default_registry", lambda: reg)
    return reg


@pytest.mark.asyncio
async def test_providers_carry_logo_url_or_null(client, db_session):
    _, headers = await _seed_logged_in_user(client)
    r = await client.get(f"{URL}/providers", headers=headers)
    assert r.status_code == 200, r.text
    providers = {p["slug"]: p for p in r.json()["data"]["providers"]}
    assert providers["bet9ja"]["logo_url"] == f"http://test/static/betting-logos/bet9ja.png?v={V}"
    others = [p for slug, p in providers.items() if slug != "bet9ja"]
    assert others and all(p["logo_url"] is None for p in others)


@pytest.mark.asyncio
async def test_betting_logo_route_serves_registered_files_only(client):
    r = await client.get("/static/betting-logos/bet9ja.png")
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    for name in ["betway.png", "README.md", "..%2f..%2fapp%2fmain.py"]:
        assert (await client.get(f"/static/betting-logos/{name}")).status_code == 404


def test_shipped_logos_are_pngs_named_by_operator_slug():
    files = sorted(betting_logos.LOGO_DIR.glob("*.png"))
    assert [f.stem for f in files] == [
        "1xbet",
        "betking",
        "betway",
        "livescorebet",
        "sportybet",
        "supabet",
    ]
    for f in files:
        assert f.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"), f.name
