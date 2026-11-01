"""Dev tool: capture real VTPass SANDBOX responses for international airtime,
to prove how a flexible variation treats `amount`.

    VTPASS_ENV_FILE=/path/to/.env poetry run python scripts/capture_vtpass_intl_airtime.py

Reads only the four VTPASS_* lines from the env file. Aborts unless the base
URL is exactly https://sandbox.vtpass.com. Never prints credentials. Saves
bodies to docs/captures/vtpass-intl-airtime/ with merchant contact details
replaced by placeholders (structure otherwise verbatim).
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

OUT = ROOT / "docs" / "captures" / "vtpass-intl-airtime"
ENV_FILE = Path(os.environ["VTPASS_ENV_FILE"])
WANTED = {"VTPASS_API_KEY", "VTPASS_PUBLIC_KEY", "VTPASS_SECRET_KEY", "VTPASS_BASE_URL"}
SANDBOX = "https://sandbox.vtpass.com"
_PII = {"email": "merchant@example.invalid", "phone": "08000000000"}
SANDBOX_EMAIL = "sandbox@example.invalid"
# Countries probed for variations: enough to find flexible and fixed rows.
PROBE = ["GH", "KE", "US", "CM", "GB"]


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
    return obj


def _save(name: str, request: dict | None, status: int, body) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    payload = {"request": _redact(request), "status_code": status, "response": _redact(body)}
    (OUT / f"{name}.json").write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n")
    print(f"saved {name} status={status}")


def main() -> int:
    env = _load_env()
    base = env.get("VTPASS_BASE_URL", "").rstrip("/")
    if base != SANDBOX:
        print("refusing: base URL is not the sandbox")
        return 2
    read_headers = {"api-key": env["VTPASS_API_KEY"], "public-key": env["VTPASS_PUBLIC_KEY"]}
    pay_headers = {"api-key": env["VTPASS_API_KEY"], "secret-key": env["VTPASS_SECRET_KEY"]}

    with httpx.Client(base_url=base, timeout=60) as c:
        found: list[dict] = []
        for code in PROBE:
            r = c.get(
                "/api/get-international-airtime-product-types",
                params={"code": code},
                headers=read_headers,
            )
            _save(f"product-types-{code}", {"code": code}, r.status_code, r.json())
            r = c.get(
                "/api/get-international-airtime-operators",
                params={"code": code, "product_type_id": 1},
                headers=read_headers,
            )
            ops = r.json().get("content") or []
            _save(f"operators-{code}", {"code": code}, r.status_code, r.json())
            for op in ops[:3]:
                op_id = op.get("operator_id")
                params = {
                    "serviceID": "foreign-airtime",
                    "operator_id": op_id,
                    "product_type_id": 1,
                }
                r = c.get("/api/service-variations", params=params, headers=read_headers)
                _save(f"variations-{code}-{op_id}", params, r.status_code, r.json())
                content = r.json().get("content") or {}
                rows = content.get("variations") or []
                found.extend(
                    {
                        "country": code,
                        "operator_id": op_id,
                        "row": v,
                        "currency": content.get("currency"),
                    }
                    for v in rows
                )

        flexible = next((f for f in found if f["row"].get("fixedPrice") == "No"), None)
        # The sandbox marks every row fixed at 0.00, so also try a row whose
        # name is a range: the nearest thing to a flexible variation there.
        ranged = next((f for f in found if f["row"]["name"].startswith("0.10 - 100USD")), None)
        fixed = next((f for f in found if f["row"].get("fixedPrice") == "Yes"), None)
        print("flexible:", json.dumps(flexible))
        print("fixed:", json.dumps(fixed))

        def pay(
            name: str, pick: dict, amount, *, omit_email: bool = False, phone: str = "08011111111"
        ) -> None:
            request_id = new_transaction_reference(user_id="000000capture")
            payload = {
                "request_id": request_id,
                "serviceID": "foreign-airtime",
                "billersCode": phone,
                "variation_code": pick["row"]["variation_code"],
                "operator_id": pick["operator_id"],
                "country_code": pick["country"],
                "product_type_id": 1,
                "phone": phone,
                "email": SANDBOX_EMAIL,
            }
            if omit_email:
                payload.pop("email")
            if amount is not None:
                payload["amount"] = amount
            r = c.post("/api/pay", json=payload, headers=pay_headers)
            _save(name, payload, r.status_code, r.json())
            q = c.post("/api/requery", json={"request_id": request_id}, headers=pay_headers)
            _save(f"{name}-requery", {"request_id": request_id}, q.status_code, q.json())

        if flexible:
            lo = float(flexible["row"].get("variation_amount_min") or 1)
            hi = float(flexible["row"].get("variation_amount_max") or lo)
            pay("pay-flexible-min", flexible, lo)
            pay("pay-flexible-mid", flexible, round((lo + hi) / 2, 2))
            pay("pay-flexible-no-amount", flexible, None)
            pay("pay-flexible-above-max", flexible, hi * 10)
            pay("pay-flexible-below-min", flexible, lo / 10)
        if fixed:
            pay("pay-fixed-no-amount", fixed, None)
            pay("pay-fixed-with-amount", fixed, 15)
        if ranged:
            pay("pay-ranged-5", ranged, 5)
            pay("pay-ranged-50", ranged, 50)
            pay("pay-ranged-decimal", ranged, 2.5)
            pay("pay-ranged-no-amount", ranged, None)
            pay("pay-ranged-above-range", ranged, 5000)
            pay("pay-no-email", ranged, 5, omit_email=True)
            # Documented sandbox test numbers.
            pay("pay-pending-number", ranged, 5, phone="201000000000")
            pay("pay-failed-number", ranged, 5, phone="08022222222")
            pay("pay-unexpected-number", ranged, 5, phone="500000000000")
    return 0


if __name__ == "__main__":
    sys.exit(main())
