"""Dev tool: capture HTTP bodies of the international airtime purchase, with
the app's pay and requery calls going to the real VTPass SANDBOX.

Boots the app on a scratch Postgres + Redis with fake providers, then swaps
two methods of the fake VTPass client for the real client. The catalog stays
fake on purpose: the sandbox sends every variation fixed at 0.00 with no rate,
so it cannot be priced (docs/captures/vtpass-intl-airtime). Aborts unless the
base URL in the env file is exactly https://sandbox.vtpass.com.

    VTPASS_ENV_FILE=/path/to/.env \\
    DATABASE_URL=postgresql://test_user:test_password@localhost:55432/timpbills_newsvc_capture \\
    REDIS_URL=redis://localhost:56379/7 SECRET_KEY=capture-secret \\
    ENVIRONMENT=development FORCE_FAKE_PROVIDERS=true BILL_INTL_AIRTIME_ENABLED=true \\
    poetry run python scripts/capture_intl_airtime_purchase.py

The scratch DB must already be migrated. Bodies go to
docs/captures/intl-airtime-purchase/, redacted as capture_new_services does.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import capture_new_services as harness  # noqa: E402

WANTED = {"VTPASS_API_KEY", "VTPASS_PUBLIC_KEY", "VTPASS_SECRET_KEY", "VTPASS_BASE_URL"}
SANDBOX = "https://sandbox.vtpass.com"
INTL = "/bills/airtime/international"
NOTE = (
    "Captured from the running app (local uvicorn, scratch DB) by "
    "scripts/capture_intl_airtime_purchase.py. Pay and requery went to the real VTPass "
    "sandbox. The variation catalog is the fake provider's, because sandbox rows carry no "
    "price. Tokens, PINs and seeded identity data are replaced by placeholders."
)


def _sandbox_client():
    values: dict[str, str] = {}
    for line in Path(os.environ["VTPASS_ENV_FILE"]).read_text().splitlines():
        k, sep, v = line.partition("=")
        if sep and k.strip() in WANTED:
            values[k.strip()] = v.strip().strip('"').strip("'")
    if values.get("VTPASS_BASE_URL", "").rstrip("/") != SANDBOX:
        raise SystemExit("refusing: base URL is not the sandbox")

    from app.core.config import settings
    from app.integrations.vtpass.client import VTPassClient

    settings.VTPASS_API_KEY = values["VTPASS_API_KEY"]
    settings.VTPASS_PUBLIC_KEY = values["VTPASS_PUBLIC_KEY"]
    settings.VTPASS_SECRET_KEY = values["VTPASS_SECRET_KEY"]
    settings.VTPASS_BASE_URL = SANDBOX
    return VTPassClient()


def main() -> None:
    real = _sandbox_client()

    from app.integrations.vtpass import factory
    from app.main import app

    fake = factory.get_fake_singleton()
    fake.purchase_intl_airtime = real.purchase_intl_airtime
    fake.requery = real.requery

    harness.TIMEOUT = 150
    harness.OUT = ROOT / "docs" / "captures" / "intl-airtime-purchase"
    harness.OUT.mkdir(parents=True, exist_ok=True)
    harness.seed()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=harness.PORT, log_level="warning")
    )
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)

    from uuid import uuid4

    with httpx.Client() as c:
        auth, pin = harness.login(c)

        def buy(name: str, body: dict, key: str | None = None):
            headers = {**auth, **pin, "Idempotency-Key": key or str(uuid4())}
            return harness.call(c, name, "POST", INTL, body=body, headers=headers)

        def get(name: str, path: str):
            return harness.call(c, name, "GET", path, headers=auth)

        flexible = {
            "country_code": "GH",
            "operator_id": "5",
            "variation_code": "5",
            "phone": "08011111111",
            "amount": "5",
            "expected_amount": "661.15",
        }
        get("variations-gh-mtn", f"{INTL}/variations?operator_id=5")
        get("variations-empty", f"{INTL}/variations?operator_id=278")
        key = str(uuid4())
        ref = buy("flexible-purchase-sandbox", flexible, key).json()["data"]["reference"]
        get("flexible-transaction-detail", f"/transactions/{ref}")
        get("wallet-after-flexible", "/wallet")
        buy("flexible-replay", flexible, key)
        buy("idempotency-conflict", {**flexible, "amount": "6", "expected_amount": "793.38"}, key)
        fixed = {**flexible, "variation_code": "18263", "expected_amount": "330.56"}
        fixed.pop("amount")
        buy("sandbox-rejects-variation-refunded", fixed)
        ref = buy("recipient-test-number-delivered", {**flexible, "phone": "201000000000"}).json()[
            "data"
        ]["reference"]
        get("recipient-test-number-detail", f"/transactions/{ref}")
        buy("price-changed-409", {**flexible, "expected_amount": "600.00"})
        buy("amount-too-high-400", {**flexible, "amount": "500.01", "expected_amount": "66116.32"})
        no_amount = dict(flexible)
        no_amount.pop("amount")
        buy("flexible-no-amount-400", no_amount)
        buy("unknown-operator-400", {**flexible, "country_code": "GB"})
        buy("unknown-variation-400", {**flexible, "variation_code": "nope"})
        buy("bad-phone-422", {**flexible, "phone": "12"})
    server.should_exit = True
    # The shared harness labels every body as fake-provider; say what ran here.
    for f in harness.OUT.glob("*.json"):
        cap = json.loads(f.read_text())
        cap["_note"] = NOTE
        f.write_text(json.dumps(cap, indent=2) + "\n")


if __name__ == "__main__":
    main()
