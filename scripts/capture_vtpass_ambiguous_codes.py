"""Capture how the VTPass sandbox answers the ambiguous cases behind the
083/015 refund fix: a requery of an id it never saw, a repeat /api/pay on a
request_id already used (what `_post_pay`'s retry sends), and the sandbox's
scripted odd numbers.

Sandbox only: refuses to run unless VTPASS_BASE_URL is the sandbox host.

    python scripts/capture_vtpass_ambiguous_codes.py path/to/.env
"""
import json
import secrets
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

OUT = Path(__file__).resolve().parents[1] / "docs" / "captures" / "vtpass-ambiguous-codes"


def load_env(path: str) -> dict[str, str]:
    env = {}
    for line in Path(path).read_text().splitlines():
        if line.startswith("VTPASS_") and "=" in line:
            key, value = line.split("=", 1)
            env[key] = value.strip().strip("'\"")
    return env


def request_id() -> str:
    lagos = datetime.now(UTC) + timedelta(hours=1)
    return lagos.strftime("%Y%m%d%H%M") + "TMPCAP" + secrets.token_hex(5)


def main() -> None:
    env = load_env(sys.argv[1])
    base = env["VTPASS_BASE_URL"].rstrip("/")
    if "sandbox" not in base:
        raise SystemExit("refusing to run: VTPASS_BASE_URL is not the sandbox")
    headers = {"api-key": env["VTPASS_API_KEY"], "secret-key": env["VTPASS_SECRET_KEY"]}
    OUT.mkdir(parents=True, exist_ok=True)

    def call(name: str, path: str, payload: dict, timeout: float = 45.0) -> None:
        try:
            r = httpx.post(f"{base}{path}", json=payload, headers=headers, timeout=timeout)
            body = {"http_status": r.status_code, "body": r.json()}
        except httpx.TimeoutException:
            body = {"http_status": None, "body": "client timeout"}
        except ValueError:
            body = {"http_status": r.status_code, "body": r.text[:500]}
        (OUT / f"{name}.json").write_text(json.dumps(body, indent=2) + "\n")
        inner = body["body"] if isinstance(body["body"], dict) else {}
        print(name, body["http_status"], inner.get("code"), inner.get("response_description"))

    def pay(rid: str, phone: str) -> dict:
        return {"request_id": rid, "serviceID": "mtn", "amount": 50, "phone": phone}

    call("requery-unknown-id", "/api/requery", {"request_id": request_id()})

    rid = request_id()
    call("pay-first-attempt", "/api/pay", pay(rid, "08011111111"))
    call("pay-repeat-same-request-id", "/api/pay", pay(rid, "08011111111"))
    time.sleep(1)
    call("requery-after-repeat", "/api/requery", {"request_id": rid})

    rid = request_id()
    call("pay-unexpected-number", "/api/pay", pay(rid, "500000000000"))
    call("pay-unexpected-number-requery", "/api/requery", {"request_id": rid})

    rid = request_id()
    call("pay-no-response-number", "/api/pay", pay(rid, "400000000000"))
    call("pay-no-response-number-requery", "/api/requery", {"request_id": rid})


if __name__ == "__main__":
    main()
