"""Scan to pay codec: round trip, tamper, versions, keys, expiry."""

import base64
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.config import settings
from app.services import scan_code as sc

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def _raw(code: str) -> bytes:
    return base64.urlsafe_b64decode(code + "=" * (-len(code) % 4))


def _enc(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def test_static_round_trip_and_size():
    uid = uuid4()
    code = sc.seal_static(uid)
    assert len(code) == 47
    opened = sc.open_code(code, now=NOW)
    assert opened == sc.ScanCode(kind="static", user_id=uid, amount=None, expires_at=None)


def test_static_code_is_deterministic_and_per_user():
    uid = uuid4()
    assert sc.seal_static(uid) == sc.seal_static(uid)
    assert sc.seal_static(uid) != sc.seal_static(uuid4())


def test_static_code_hides_user_id():
    uid = uuid4()
    raw = _raw(sc.seal_static(uid))
    assert uid.bytes not in raw
    assert uid.hex not in sc.seal_static(uid)


def test_request_round_trip_and_size():
    uid = uuid4()
    exp = NOW + timedelta(minutes=15)
    code = sc.seal_request(uid, Decimal("5000.50"), exp)
    assert len(code) == 68
    opened = sc.open_code(code, now=NOW)
    assert opened.kind == "request"
    assert opened.user_id == uid
    assert opened.amount == Decimal("5000.50")
    assert opened.expires_at == exp.replace(microsecond=0)


def test_request_codes_differ_each_time():
    uid = uuid4()
    exp = NOW + timedelta(minutes=15)
    assert sc.seal_request(uid, Decimal("100"), exp) != sc.seal_request(uid, Decimal("100"), exp)


def test_request_code_expires():
    exp = NOW + timedelta(minutes=15)
    code = sc.seal_request(uuid4(), Decimal("100"), exp)
    sc.open_code(code, now=exp - timedelta(seconds=1))
    with pytest.raises(sc.ScanCodeExpired):
        sc.open_code(code, now=exp)


@pytest.mark.parametrize("kind", ["static", "request"])
def test_every_flipped_byte_is_invalid(kind):
    uid = uuid4()
    code = (
        sc.seal_static(uid)
        if kind == "static"
        else sc.seal_request(uid, Decimal("100"), NOW + timedelta(minutes=15))
    )
    raw = _raw(code)
    for i in range(len(raw)):
        for bit in (0x01, 0x80):
            bad = bytearray(raw)
            bad[i] ^= bit
            with pytest.raises(sc.ScanCodeInvalid):
                sc.open_code(_enc(bytes(bad)), now=NOW)


def test_truncated_and_extended_codes_are_invalid():
    raw = _raw(sc.seal_static(uuid4()))
    for bad in (raw[:-1], raw + b"\x00", raw[:1], b""):
        with pytest.raises(sc.ScanCodeInvalid):
            sc.open_code(_enc(bad), now=NOW)


def test_unknown_version_is_invalid():
    raw = bytearray(_raw(sc.seal_static(uuid4())))
    raw[0] = 2
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(_enc(bytes(raw)), now=NOW)


def test_code_from_another_key_is_invalid(monkeypatch):
    code = sc.seal_static(uuid4())
    monkeypatch.setattr(settings, "SECRET_KEY", settings.SECRET_KEY + "-rotated")
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(code, now=NOW)


def test_static_plaintext_with_request_tail_is_invalid():
    # A sealed S plaintext with 16 extra bytes must not open as anything.
    uid = uuid4()
    plain = sc._HEAD.pack(b"S", uid.bytes, 0) + b"\x00" * sc._TAIL.size
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(sc._seal(plain), now=NOW)


def test_nonzero_epoch_and_unknown_kind_are_invalid():
    uid = uuid4()
    for plain in (sc._HEAD.pack(b"S", uid.bytes, 1), sc._HEAD.pack(b"M", uid.bytes, 0)):
        with pytest.raises(sc.ScanCodeInvalid):
            sc.open_code(sc._seal(plain), now=NOW)


def test_zero_amount_request_is_invalid():
    uid = uuid4()
    plain = sc._HEAD.pack(b"R", uid.bytes, 0) + sc._TAIL.pack(0, int(NOW.timestamp()) + 600, 1)
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(sc._seal(plain), now=NOW)


@pytest.mark.parametrize(
    "text",
    ["", "   ", "not a code", "abc+def/ghi", "a" * 600, "====", "https://example.com/"],
)
def test_garbage_is_invalid(text):
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(text, now=NOW)


def test_non_canonical_spelling_is_invalid():
    code = sc.seal_static(uuid4())
    # 35 bytes -> 47 chars; the last char carries 2 unused bits. Flip one.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = alphabet.index(code[-1])
    other = code[:-1] + alphabet[last ^ 1]
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(other, now=NOW)


def test_qr_text_and_extract(monkeypatch):
    monkeypatch.setattr(settings, "MARKETING_BASE_URL", "https://timpbills.com/")
    uid = uuid4()
    code = sc.seal_static(uid)
    text = sc.qr_text(code)
    assert text == f"https://timpbills.com/pay/{code}"
    for variant in (text, text + "/", text + "?src=cam", f"  {text}#x ", code):
        assert sc.open_code(variant, now=NOW).user_id == uid
