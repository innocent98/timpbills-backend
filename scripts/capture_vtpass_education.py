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
                "Pin", "Serial", "Token", "Voucher", "extras", "tokens", "Tokens"}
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


def _shape(v):
    """Mask digits/letters so the FORMAT of a secret is recordable, never its value."""
    import re
    return re.sub(r"[A-Za-z]", "A", re.sub(r"\d", "9", v)) if isinstance(v, str) else v


def _save(name: str, body) -> None:
    if isinstance(body, dict):
        for k in ("purchased_code", "Pin", "Serial", "Token"):
            if k in body:
                print(f"  shape {name}.{k}:", repr(_shape(body[k])))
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
    only = os.environ.get("CAPTURE_ONLY")  # "extra" runs only the pending/jamb cases
    cases = {} if only == "extra" else {
        "waec_quantity_2": {"serviceID": "waec", "variation_code": "waecdirect",
                            "quantity": 2, "phone": "08011111111"},
        "showmax": {"serviceID": "showmax", "billersCode": "08011111111",
                    "variation_code": "full_3", "phone": "08011111111"},
    }
    # Extra cases: JAMB verify+pay, WAEC registration, and the sandbox
    # "pending" simulation (phone/billersCode 201000000000).
    extra = {
        "waec_registration": {"serviceID": "waec-registration",
                              "variation_code": "waec-registraion",  # sic: VTPass spelling
                              "quantity": 1, "phone": "08011111111"},
        "showmax_pending": {"serviceID": "showmax", "billersCode": "201000000000",
                            "variation_code": "full_3", "phone": "201000000000"},
        "waec_pending": {"serviceID": "waec", "variation_code": "waecdirect",
                         "quantity": 1, "phone": "201000000000"},
    }
    with httpx.Client(timeout=30.0) as c:
        vr = c.get(f"{SANDBOX}/api/service-variations", params={"serviceID": "jamb"})
        vbody = vr.json()
        _save("jamb_variations", vbody)
        variations = (vbody.get("content") or {}).get("variations") or (
            vbody.get("content") or {}).get("varations") or []
        print("jamb variations", [(v.get("variation_code"), v.get("variation_amount"))
                                  for v in variations])
        if variations:
            var = variations[0]
            vc = var["variation_code"]
            mv = c.post(f"{SANDBOX}/api/merchant-verify", headers=post_h,
                        json={"billersCode": "0123456789", "serviceID": "jamb", "type": vc})
            mbody = mv.json()
            _save("jamb_merchant_verify", mbody)
            print("jamb verify http", mv.status_code, "code", mbody.get("code"))
            extra["jamb"] = {"serviceID": "jamb", "variation_code": vc,
                             "billersCode": "0123456789", "phone": "08011111111",
                             "amount": int(float(var.get("variation_amount") or 0))}
        cases.update(extra)
        for name, payload in cases.items():
            rid = new_transaction_reference(user_id=uid)
            payload = {"request_id": rid, **payload}
            r = c.post(f"{SANDBOX}/api/pay", json=payload, headers=post_h)
            body = r.json()
            _save(f"{name}_pay", body)
            print(name, "pay http", r.status_code, "code", body.get("code"),
                  "tx.status", ((body.get("content") or {}).get("transactions") or {}).get("status"))
            rq = c.post(f"{SANDBOX}/api/requery", json={"request_id": rid}, headers=post_h)
            rbody = rq.json()
            _save(f"{name}_requery", rbody)
            print(name, "requery http", rq.status_code, "code", rbody.get("code"),
                  "tx.status", ((rbody.get("content") or {}).get("transactions") or {}).get("status"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
