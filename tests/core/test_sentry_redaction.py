"""Sentry before_send PII redaction.

Sentry SDK itself is not active in tests (SENTRY_DSN unset → setup_sentry()
is a no-op). We still verify the pure redaction logic because the
consequences of leaking a PIN or card number into Sentry are severe.
"""
from app.core.sentry_setup import _before_send, _redact_mapping


def test_redacts_top_level_password():
    event = {"request": {"json": {"email": "a@b.co", "password": "secret"}}}
    out = _before_send(event, {})
    assert out["request"]["json"]["password"] == "[REDACTED]"
    assert out["request"]["json"]["email"] == "a@b.co"


def test_redacts_nested_pin_token():
    event = {
        "request": {
            "headers": {"Authorization": "Bearer x", "X-Pin-Token": "y"},
            "data": {"nested": {"pin": "1234", "amount": "1000"}},
        }
    }
    out = _before_send(event, {})
    assert out["request"]["headers"]["Authorization"] == "[REDACTED]"
    assert out["request"]["headers"]["X-Pin-Token"] == "[REDACTED]"
    assert out["request"]["data"]["nested"]["pin"] == "[REDACTED]"
    # Non-sensitive fields untouched.
    assert out["request"]["data"]["nested"]["amount"] == "1000"


def test_redacts_card_variants():
    payload = {
        "card_number": "4084084084084081",
        "card_cvv": "408",
        "cvv": "408",
        "bvn": "22212345678",
        "nin": "12345678901",
        "new_password": "hunter2",
    }
    redacted = _redact_mapping(payload)
    for k in payload:
        assert redacted[k] == "[REDACTED]", f"expected {k} redacted"


def test_leaves_non_sensitive_fields_alone():
    payload = {"email": "a@b.co", "amount": "500.00", "reference": "TMP-x"}
    assert _redact_mapping(payload) == payload


def test_handles_lists():
    payload = {"items": [{"pin": "1234", "ref": "r1"}, {"pin": "5678", "ref": "r2"}]}
    out = _redact_mapping(payload)
    assert out["items"][0]["pin"] == "[REDACTED]"
    assert out["items"][0]["ref"] == "r1"
    assert out["items"][1]["pin"] == "[REDACTED]"


def test_redacts_delivered_items_voucher_and_purchased_code():
    event = {
        "extra": {
            "delivered_items": [{"kind": "pin", "value": "3678251321392432", "serial": "S1"}],
            "Voucher": ["SHMV1"],
            "purchased_code": "c",
            "amount": "900",
        }
    }
    out = _before_send(event, {})
    assert out["extra"]["delivered_items"] == "[REDACTED]"
    assert out["extra"]["Voucher"] == "[REDACTED]"
    assert out["extra"]["purchased_code"] == "[REDACTED]"
    assert out["extra"]["amount"] == "900"


def test_value_key_is_not_redacted_in_general():
    """Redaction is by key substring; a bare ``value`` key is too common
    to blanket-redact, so only the ``delivered_items`` container is."""
    out = _before_send({"extra": {"value": "x", "price_value": "y"}}, {})
    assert out["extra"] == {"value": "x", "price_value": "y"}


import time  # noqa: E402

from app.core.sentry_setup import _redact_text  # noqa: E402


def test_redact_text_pairs():
    assert _redact_text("login pin=1234 ok") == "login pin=[REDACTED] ok"
    assert _redact_text('{"pin": "1234", "amount": 5}') == '{"pin": [REDACTED], "amount": 5}'
    assert _redact_text("token: abc other=1") == "token: [REDACTED] other=1"
    assert _redact_text("amount=5") == "amount=5"


def test_redact_text_caps_input():
    out = _redact_text("a" * 10_000)
    assert len(out) < 2100 and out.endswith("[TRUNCATED]")


def test_redact_text_is_linear_on_hostile_input():
    """Regression: a regex here took 16s on 2KB of 'pin'. Budget 50ms."""
    for hostile in ("pin" * 4000, "a" * 10_000, "pin=" * 4000, "pin:" * 4000, "pin " * 4000):
        t0 = time.perf_counter()
        _redact_text(hostile)
        assert time.perf_counter() - t0 < 0.05, hostile[:8]
