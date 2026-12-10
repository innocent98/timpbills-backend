"""Dev tool: capture real HTTP request/response pairs for GET /help (UI gap 17).

Runs the app locally (uvicorn). /help reads only the content file, no DB rows.
Bodies go to ``docs/captures/help-content/``.

Pass 1 serves the shipped ``app/content/help.json`` (empty FAQ list, published
contacts). Pass 2 swaps in a clearly labelled PLACEHOLDER file for the run
only, to capture the shape of a non-empty FAQ, and restores the shipped file
afterwards (it refuses to run if the shipped file has uncommitted edits).

    DATABASE_URL=... REDIS_URL=... SECRET_KEY=capture-secret ENVIRONMENT=development \\
    FORCE_FAKE_PROVIDERS=true poetry run python scripts/capture_help_content.py
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "captures" / "help-content"
CONTENT = ROOT / "app" / "content" / "help.json"
PORT = int(os.environ.get("SIM_PORT", "8023"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PLACEHOLDER = {
    "version": "placeholder-capture-1",
    "contacts": {
        "email": "support@example.com",
        "phone": "+2340000000000",
        "phone_display": "+234 000 000 0000",
        "whatsapp_url": "https://wa.me/2340000000000",
        "hours": "PLACEHOLDER hours",
    },
    "categories": [{"id": "wallet", "title": "PLACEHOLDER Wallet"}, {"id": "security", "title": "PLACEHOLDER Security"}],
    "faqs": [
        {"id": "wallet-1", "category": "wallet", "question": "PLACEHOLDER question one?",
         "answer": "PLACEHOLDER first paragraph.\n\nPLACEHOLDER second paragraph."},
        {"id": "security-1", "category": "security", "question": "PLACEHOLDER question two?",
         "answer": "PLACEHOLDER answer."},
    ],
}
_counter = 0
_KEEP = ("content-type", "cache-control", "etag")


def call(c, name, headers=None, note=""):
    global _counter
    resp = c.get(f"{BASE}/help", headers=headers or {}, timeout=20)
    _counter += 1
    body = resp.json() if resp.content else None
    cap = {
        "_note": ("Captured from the running app (local uvicorn) by scripts/capture_help_content.py. "
                  "Not a staging capture. " + note).strip(),
        "request": {"method": "GET", "path": "/help", "headers": headers or {}, "body": None},
        "response": {"status": resp.status_code,
                     "headers": {k: resp.headers[k] for k in _KEEP if k in resp.headers}, "body": body},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2, ensure_ascii=False) + "\n")
    print(f"{_counter:02d} {name}: GET /help -> {resp.status_code}")
    return resp


def server():
    log = open(os.environ.get("CAPTURE_API_LOG", "/tmp/help-content-api.log"), "ab")
    p = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env={**os.environ}, stdout=log, stderr=subprocess.STDOUT,
    )
    for _ in range(80):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                return p
        except httpx.HTTPError:
            time.sleep(0.5)
    p.kill()
    raise RuntimeError("API did not become healthy")


def stop(p):
    p.send_signal(signal.SIGINT)
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        p.kill()


def main() -> int:
    dirty = subprocess.run(["git", "status", "--porcelain", str(CONTENT)], cwd=ROOT, capture_output=True, text=True).stdout
    if dirty.strip():
        raise RuntimeError("app/content/help.json has uncommitted edits; refusing to swap it")
    shipped = CONTENT.read_text()
    p = server()
    try:
        with httpx.Client() as c:
            first = call(c, "help-shipped", note="The shipped content file: no FAQs yet, published contacts.")
            call(c, "help-revalidate-304", headers={"If-None-Match": first.headers["etag"]},
                 note="Same ETag sent back: 304, empty body.")
            call(c, "help-stale-etag", headers={"If-None-Match": '"0000000000000000"'},
                 note="An old ETag: full 200 body.")
    finally:
        stop(p)
    try:
        CONTENT.write_text(json.dumps(PLACEHOLDER, indent=2) + "\n")
        p = server()
        try:
            with httpx.Client() as c:
                call(c, "help-with-faqs", note="PLACEHOLDER content swapped in for this run only, to show a non-empty FAQ.")
        finally:
            stop(p)
    finally:
        CONTENT.write_text(shipped)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
