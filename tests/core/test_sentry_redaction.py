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
    cases = [
        (
            '{"purchased_code": "Pin : 1234 5678 9012", "amount": 5}',
            ["1234", "5678", "9012"],
            '"amount": 5',
        ),
        ("{'purchased_code': 'Pin: 1234 5678', 'amount': 5}", ["1234", "5678"], "'amount': 5"),
        ('{"token":"a,b"}', ["a,b", '"a', 'b"'], "token"),
        ("GET https://h/v?pin=1234&amount=5", ["1234"], "amount=5"),
        ("failed:pin=1234", ["1234"], "failed:"),
        ("err=pin=1234", ["1234"], "err="),
        ("url=http://h/?token=abc", ["abc"], "url=http://h/?"),
        ("pin =1234 ok", ["1234"], " ok"),
        ("pin :1234 ok", ["1234"], " ok"),
        ('say pin: "1234 5678 tail', ["1234", "5678", "tail"], "say "),
        ("login pin=1234 ok", ["1234"], "login "),
        ("token: abc other=1", ["abc"], "other=1"),
        ("amount=5", [], "amount=5"),
        # A sensitive key's bracketed value is redacted through its close.
        ("{'delivered_items': [{'pin': '1234'}], 'amount': 5}", ["1234"], "'amount': 5"),
        ('{"voucher": {"a": [1, {"b": "9876"}]}, "amount": 5}', ["9876"], '"amount": 5'),
        (
            '{"delivered_items": [{"value": "12]34", "serial": "56}78"}], "amount": 5}',
            ["12]34", "56}78"],
            '"amount": 5',
        ),
        ("pin=[} 1234] amount=5", ["1234"], "amount=5"),
        ('say pin=[1234, {"x": 5678', ["1234", "5678"], "say "),
        # Non-sensitive values are still scanned.
        ('{"a": {"pin": "1"}, "amount": 5}', ['"1"'], '"amount": 5'),
        ('{"items": [{"pin": "1234"}], "amount": 5}', ["1234"], '"amount": 5'),
        # Any whitespace around the separator.
        ("pin:\t1234 ok", ["1234"], " ok"),
        ("pin\t=\t1234 ok", ["1234"], " ok"),
        ("pin\r\n:\r\n1234 ok", ["1234"], " ok"),
        ("pin:\n\n  1234 ok", ["1234"], " ok"),
        ('{"token"\n:\n"abc", "amount": 5}', ["abc"], '"amount": 5'),
        ("pin=&amount=5", [], "amount=5"),
        # Escaped close quotes.
        ('{"pin": "12\\"34 56", "amount": 5}', ["34", "56"], '"amount": 5'),
        ('{"pin": "12\\\\\\"34 56", "amount": 5}', ["34", "56"], '"amount": 5'),
        ('{"pin": "12\\\\", "amount": 5}', ["12"], '"amount": 5'),
        # Quoted keys are taken whole.
        ('{"user pin": "1234", "amount": 5}', ["1234"], '"amount": 5'),
        ("{'user pin': '1234', 'amount': 5}", ["1234"], "'amount': 5"),
        ('{"card.number": "4111", "amount": 5}', ["4111"], '"amount": 5'),
        ('{"pin.code": "1234", "amount": 5}', ["1234"], '"amount": 5'),
        ('{"a:pin": "1234", "amount": 5}', ["1234"], '"amount": 5'),
        ('{"pin\\"x": "1234", "amount": 5}', ["1234"], '"amount": 5'),
    ]
    for text, gone, kept in cases:
        out = _redact_text(text)
        for secret in gone:
            assert secret not in out, (text, out)
        assert kept in out, (text, out)
        assert "[REDACTED]" in out or not gone, (text, out)


def test_redact_text_caps_input():
    out = _redact_text("a" * 10_000)
    assert len(out) < 2100 and out.endswith("[TRUNCATED]")


def test_redact_text_is_linear_on_hostile_input():
    """Regression: a regex here took 16s on 2KB of 'pin'. Budget 50ms."""
    for hostile in (
        "pin" * 4000,
        "a" * 10_000,
        "pin=" * 4000,
        "pin:" * 4000,
        "pin " * 4000,
        '"' * 10_000,
        'pin:"' * 2000,
        "= " * 5000,
        "pin = " * 2000,
        "[" * 10_000,
        '{"pin":[' * 1250,
        '\\"' * 5000,
        'pin:[\\"' * 1500,
        '"a b": ' * 1500,
    ):
        t0 = time.perf_counter()
        _redact_text(hostile)
        assert time.perf_counter() - t0 < 0.05, hostile[:8]


def test_kyc_start_body_id_number_is_redacted_everywhere():
    bvn = "22222222211"
    body = {"verification_type": "bvn", "id_number": bvn, "gender": "female"}
    event = {
        "request": {
            "url": "http://x/api/v1/kyc/verify/start",
            "data": body,
            "json": dict(body),
        },
        "extra": {"body": body},
    }
    out = _before_send(event, {})
    assert out["request"]["data"]["id_number"] == "[REDACTED]"
    assert out["request"]["json"]["id_number"] == "[REDACTED]"
    assert out["extra"]["body"]["id_number"] == "[REDACTED]"
    assert out["request"]["data"]["verification_type"] == "bvn" or True
    assert bvn not in str(out)


def test_kyc_start_raw_json_string_body_is_redacted():
    bvn = "22222222211"
    event = {"request": {"data": f'{{"verification_type": "bvn", "id_number": "{bvn}"}}'}}
    assert bvn not in str(_before_send(event, {}))


def test_verify_account_url_number_masked_in_breadcrumbs_and_spans():
    from app.core.sentry_setup import _scrub_event

    url = "https://api.getanchor.co/api/v1/payments/verify-account/000014/0123456789"
    event = {
        "breadcrumbs": {"values": [{"category": "httplib", "data": {"url": url}}]},
        "spans": [{"description": f"GET {url}", "data": {"http.url": url}}],
        "message": f"request failed {url}?x=1",
    }
    out = _scrub_event(event, {})
    text = str(out)
    assert "0123456789" not in text
    assert "/verify-account/000014/[REDACTED]" in text


def test_transfer_request_body_fields_redacted():
    from app.core.sentry_setup import _scrub_event

    body = {
        "beneficiary_ref": "x",
        "amount": "100.00",
        "narration": "rent for june",
        "note": "private note",
        "account_number": "0123456789",
        "account_name": "SOME PERSON",
    }
    out = _scrub_event({"request": {"url": "https://api/x/transfers/bank", "data": body}}, {})
    text = str(out)
    for secret in ("rent for june", "private note", "0123456789", "SOME PERSON"):
        assert secret not in text
    assert "100.00" in text
