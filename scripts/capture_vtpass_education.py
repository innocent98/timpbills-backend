"""Dev tool: capture real VTPass SANDBOX responses for quantity > 1 (waec)
and Showmax, to prove how `transactions.amount` behaves.

    VTPASS_ENV_FILE=/path/to/.env poetry run python scripts/capture_vtpass_education.py

Reads only the four VTPASS_* lines from the env file. Aborts unless the base
URL is exactly https://sandbox.vtpass.com. Never prints credentials. Saves
bodies to docs/captures/vtpass-education/ with PINs, serials, tokens and
vouchers replaced by PLACEHOLDER-* values (structure otherwise verbatim).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.utils.references import new_transaction_reference  # noqa: E402

OUT = ROOT / "docs" / "captures" / "vtpass-education"
ENV_FILE = Path(os.environ.get(
    "VTPASS_ENV_FILE",
    "/Users/adebayovictor/Documents/mobile/timp/timpbills-backend/.env",
))
WANTED = {"VTPASS_API_KEY", "VTPASS_PUBLIC_KEY", "VTPASS_SECRET_KEY", "VTPASS_BASE_URL"}
SANDBOX = "https://sandbox.vtpass.com"
_SECRET_KEYS = {"pin", "serial", "token", "voucher", "purchased_code", "cards_pin",
                "Pin", "Serial", "Token", "Voucher", "extras"}
# Merchant contact details echoed back by VTPass: personal data, not committed.
_PII = {"email": "merchant@example.invalid", "phone": "08000000000"}


def _load_env() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in ENV_FILE.read_text().splitlines():
        k, sep, v = line.partition("=")
        if sep and k.strip() in WANTED:
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if key in _PII and isinstance(obj, str):
        return _PII[key]
    if key in _SECRET_KEYS and isinstance(obj, str):
        return f"PLACEHOLDER-{key.upper()}"
    if key == "purchased_code" and isinstance(obj, str):
        return "PLACEHOLDER-PURCHASED-CODE"
    return obj


def _redact_cards(body):
    """Number the card PINs/serials so structure shows N distinct cards."""
    cards = (body.get("content") or {}).get("cards") if isinstance(body, dict) else None
    if isinstance(cards, list):
        for i, c in enumerate(cards, 1):
            if isinstance(c, dict):
                for k in list(c):
                    if k.lower() in {"pin", "serial"}:
                        c[k] = f"PLACEHOLDER-{k.upper()}-{i}"
    return body


def _save(name: str, body) -> None:
    body = _redact_cards(_redact(body))
    (OUT / f"{name}.json").write_text(json.dumps(body, indent=2) + "\n")


def main() -> int:
    env = _load_env()
    if env.get("VTPASS_BASE_URL", "").rstrip("/") != SANDBOX:
        print("ABORT: VTPASS_BASE_URL is not the sandbox")
        return 2
    if not all(env.get(k) for k in WANTED):
        print("ABORT: missing VTPASS_* settings")
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    post_h = {"api-key": env["VTPASS_API_KEY"], "secret-key": env["VTPASS_SECRET_KEY"],
              "Content-Type": "application/json"}
    uid = "00000000-0000-0000-0000-000000000001"
    cases = {
        "waec_quantity_2": {"serviceID": "waec", "variation_code": "waecdirect",
                            "quantity": 2, "phone": "08011111111"},
        "showmax": {"serviceID": "showmax", "billersCode": "08011111111",
                    "variation_code": "full_3", "phone": "08011111111"},
    }
    with httpx.Client(timeout=30.0) as c:
        for name, payload in cases.items():
            rid = new_transaction_reference(user_id=uid)
            payload = {"request_id": rid, **payload}
            r = c.post(f"{SANDBOX}/api/pay", json=payload, headers=post_h)
            body = r.json()
            _save(f"{name}_pay", body)
            print(name, "pay http", r.status_code, "code", body.get("code"))
            rq = c.post(f"{SANDBOX}/api/requery", json={"request_id": rid}, headers=post_h)
            rbody = rq.json()
            _save(f"{name}_requery", rbody)
            print(name, "requery http", rq.status_code, "code", rbody.get("code"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
