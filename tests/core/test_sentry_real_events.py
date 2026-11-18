"""Drive real sentry_sdk events (errors and transactions, through the
Starlette/FastAPI integrations) into an in-memory transport and assert no
secret survives. Nothing leaves the machine: the transport only appends."""

import json

import pytest
import sentry_sdk
from fastapi import FastAPI
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sentry_sdk.transport import Transport
from starlette.testclient import TestClient

from app.core.sentry_setup import sentry_options

SECRETS = ("4321PINBODY", "WEBHOOK-PIN-9876", "FRAMEVAR-PIN-5555", "CRUMB-PIN-1111", "MSG-PIN-2222")


class _MemoryTransport(Transport):
    def __init__(self, options=None):
        super().__init__(options)
        self.payloads: list[dict] = []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.payload.json is not None:
                self.payloads.append(item.payload.json)


@pytest.fixture
def captured():
    transport = _MemoryTransport()
    sentry_sdk.init(
        dsn="http://public@localhost.invalid/1",
        transport=transport,
        traces_sample_rate=1.0,
        integrations=[StarletteIntegration(), FastApiIntegration()],
        **sentry_options(),
    )
    yield transport.payloads
    sentry_sdk.get_client().close()
    sentry_sdk.init()  # detach


def _app() -> FastAPI:
    app = FastAPI()

    @app.post("/login")
    async def login(body: dict):
        sentry_sdk.add_breadcrumb(message="pin=CRUMB-PIN-1111", data={"pin": "CRUMB-PIN-1111"})
        sentry_sdk.capture_message("user sent pin=MSG-PIN-2222")
        return {"ok": True}

    @app.post("/api/v1/webhooks/vtpass")
    async def hook(body: dict):
        return {"ok": True}

    @app.get("/health")
    async def health():
        sentry_sdk.capture_message("pin=MSG-PIN-2222")
        return {"ok": True}

    @app.post("/boom")
    async def boom(body: dict):
        framevar = "FRAMEVAR-" + "PIN-5555"  # noqa: F841 (built at runtime: only a local var, not source text)
        raise RuntimeError("boom")

    return app


def test_transaction_and_error_events_are_scrubbed(captured):
    client = TestClient(_app(), raise_server_exceptions=False)
    client.post("/login", json={"pin": "4321PINBODY", "amount": 5})
    client.post("/api/v1/webhooks/vtpass", json={"Pin": "WEBHOOK-PIN-9876", "requestId": "R"})
    client.post("/boom", json={"pin": "4321PINBODY"})
    sentry_sdk.flush()

    assert any(p.get("type") == "transaction" for p in captured)
    assert any("exception" in p for p in captured)
    assert any(p.get("message") or p.get("logentry") for p in captured)

    blob = json.dumps(captured)
    for secret in SECRETS:
        assert secret not in blob, secret

    # Webhook request data is dropped entirely.
    hook_events = [p for p in captured if "webhooks" in json.dumps(p.get("request", {}))]
    assert hook_events
    assert all("data" not in p["request"] and "json" not in p["request"] for p in hook_events)
    # Non-sensitive body fields on the login transaction survive redaction.
    login_tx = [
        p
        for p in captured
        if p.get("type") == "transaction" and "/login" in json.dumps(p.get("request", {}))
    ]
    assert login_tx and login_tx[0]["request"]["data"]["pin"] == "[REDACTED]"
    assert login_tx[0]["request"]["data"]["amount"] == 5


def test_query_string_exception_span_and_logentry_are_scrubbed_in_budget(captured):
    import time

    client = TestClient(_app(), raise_server_exceptions=False)
    t0 = time.perf_counter()
    client.get("/health?pin=QS-" + "PIN-6666&amount=5&" + "pin" * 3500)
    elapsed = time.perf_counter() - t0
    try:
        raise RuntimeError("failed with pin=EXC-" + "PIN-3333")
    except RuntimeError as exc:
        sentry_sdk.capture_exception(exc)
    sentry_sdk.capture_event(
        {"logentry": {"message": "bad %s", "params": ["LOGPARAM-" + "PIN-4444"]}}
    )
    with sentry_sdk.start_transaction(name="job"):
        with sentry_sdk.start_span(op="db", description="SELECT pin=SPAN-" + "PIN-5555"):
            pass
    sentry_sdk.flush()

    blob = json.dumps(captured)
    for secret in (
        "QS-" + "PIN-6666",
        "EXC-" + "PIN-3333",
        "LOGPARAM-" + "PIN-4444",
        "SPAN-" + "PIN-5555",
    ):
        assert secret not in blob, secret
    assert elapsed < 1.5  # 10KB hostile query; the regex version added ~2s+
    qs = [
        p["request"]["query_string"] for p in captured if p.get("request", {}).get("query_string")
    ]
    assert qs and all("amount=5" in q for q in qs[:1])
    assert all(
        "params" not in p.get("logentry", {})
        for p in captured
        if isinstance(p.get("logentry"), dict)
    )
