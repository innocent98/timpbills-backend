"""Dev tool: capture real HTTP request/response pairs for service logo fields.

Betting ``logo_url`` and the cable list's ``streaming`` entries.

Runs the app locally (uvicorn) against a SCRATCH Postgres + Redis with the FAKE
providers. It never talks to Sogo. Bodies go to ``docs/captures/service-logos/``.

No betting logo files ship today, so the first pass is the real current shape
(every ``logo_url`` null). For the second pass the script writes a placeholder
``bet9ja.png`` (not a real logo), captures the URL and file shapes, and removes
it again.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55489/scratch \\
    REDIS_URL=redis://localhost:56489/0 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true BILL_BETTING_ENABLED=true \\
    poetry run python scripts/capture_service_logos.py

The scratch DB must already be migrated (``alembic upgrade head``).
"""

from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OUT = ROOT / "docs" / "captures" / "service-logos"
LOGO = ROOT / "app" / "static" / "betting_logos" / "bet9ja.png"
PORT = int(os.environ.get("SIM_PORT", "8029"))
HOST = f"http://127.0.0.1:{PORT}"
PHONE, PASSWORD, PIN = "+2348000000001", "Test1234!", "1357"
# A 1x1 transparent PNG.
PLACEHOLDER_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
_counter = 0


def save(name: str, request: dict, response: dict, note: str) -> None:
    global _counter
    _counter += 1
    cap = {
        "_note": (
            "Captured from the running app (local uvicorn, scratch DB, FAKE providers) by "
            "scripts/capture_service_logos.py. Not a staging or live capture. " + note
        ).strip(),
        "request": request,
        "response": response,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {request['path']} -> {response['status']}")


def seed() -> None:
    from app.core.security import hash_password, hash_pin
    from app.db.models.user import KycLevel, User
    from app.db.models.wallet import Wallet
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        if db.query(User).filter(User.phone == PHONE).one_or_none() is None:
            u = User(
                phone=PHONE, email="capture-user@example.invalid", full_name="Capture Tester",
                password_hash=hash_password(PASSWORD), pin_hash=hash_pin(PIN),
                kyc_level=KycLevel.tier_2, is_phone_verified=True, email_verified=True,
                is_active=True,
            )
            db.add(u)
            db.flush()
            db.add(Wallet(user_id=u.id, balance=Decimal("0.00")))
        db.commit()
    finally:
        db.close()


def start_server() -> subprocess.Popen:
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/service-logos-api.log"), "ab")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env={**os.environ}, stdout=log, stderr=subprocess.STDOUT,
    )
    for _ in range(80):
        try:
            if httpx.get(f"{HOST}/health", timeout=1).status_code == 200:
                return server
        except httpx.HTTPError:
            time.sleep(0.5)
    server.kill()
    raise RuntimeError("API did not become healthy")


def stop(server: subprocess.Popen) -> None:
    server.send_signal(signal.SIGINT)
    try:
        server.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.kill()


def providers(client: httpx.Client, name: str, note: str) -> list[dict]:
    r = client.post(f"{HOST}/api/v1/auth/login", json={"phone": PHONE, "password": PASSWORD})
    r.raise_for_status()
    token = r.json()["data"]["tokens"]["access_token"]
    path = "/api/v1/bills/betting/providers"
    r = client.get(f"{HOST}{path}", headers={"Authorization": f"Bearer {token}"})
    save(
        name,
        {"method": "GET", "path": path,
         "headers": {"Authorization": "Bearer PLACEHOLDER-ACCESS-TOKEN"}, "body": None},
        {"status": r.status_code, "body": r.json()},
        note,
    )
    return r.json()["data"]["providers"]


def cable_providers(client: httpx.Client) -> None:
    r = client.post(f"{HOST}/api/v1/auth/login", json={"phone": PHONE, "password": PASSWORD})
    r.raise_for_status()
    token = r.json()["data"]["tokens"]["access_token"]
    path = "/api/v1/bills/cable/providers"
    r = client.get(f"{HOST}{path}", headers={"Authorization": f"Bearer {token}"})
    save(
        "cable-providers",
        {"method": "GET", "path": path,
         "headers": {"Authorization": "Bearer PLACEHOLDER-ACCESS-TOKEN"}, "body": None},
        {"status": r.status_code, "body": r.json()},
        "Catalog entries and image URLs are the fake VTPass client's, not real VTPass data.",
    )


def logo_file(client: httpx.Client, name: str, path: str, note: str) -> None:
    r = client.get(f"{HOST}{path}")
    keep = ("content-type", "content-length", "cache-control", "x-content-type-options",
            "content-security-policy")
    is_json = r.headers.get("content-type", "").startswith("application/json")
    save(
        name,
        {"method": "GET", "path": path, "headers": {}, "body": None},
        {"status": r.status_code, "headers": {k: r.headers[k] for k in keep if k in r.headers},
         "body": r.json() if is_json else f"<binary, {len(r.content)} bytes>"},
        note,
    )


def main() -> int:
    import redis

    redis.Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    seed()
    if LOGO.exists():
        raise RuntimeError(f"{LOGO.name} already exists; this script only writes a placeholder")
    with httpx.Client(timeout=20) as client:
        server = start_server()
        try:
            providers(client, "providers-no-logo-files", "No logo file exists, as shipped.")
            logo_file(client, "logo-file-missing", "/static/betting-logos/bet9ja.png",
                      "No file for this operator.")
            cable_providers(client)
        finally:
            stop(server)
        try:
            LOGO.write_bytes(PLACEHOLDER_PNG)
            server = start_server()
            try:
                rows = providers(client, "providers-with-one-logo",
                                 "A placeholder bet9ja.png (not a real logo) was added for this pass.")
                url = next(p["logo_url"] for p in rows if p["slug"] == "bet9ja")
                logo_file(client, "logo-file", url.replace(HOST, ""),
                          "The 1x1 placeholder; no auth needed.")
            finally:
                stop(server)
        finally:
            LOGO.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
