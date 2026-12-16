"""Timpbills QR codec: round trip, tamper, versions, keys, kinds."""

import base64
import secrets
from uuid import uuid4

import pytest

from app.core.config import Settings, settings
from app.services import scan_code as sc


def _raw(code: str) -> bytes:
    return base64.urlsafe_b64decode(code + "=" * (-len(code) % 4))


def _enc(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(64)).decode()


@pytest.mark.parametrize("kind", ["personal", "business"])
def test_static_round_trip_and_size(kind):
    uid = uuid4()
    code = sc.seal_static(kind, uid, 7)
    assert len(code) == 48
    assert sc.open_code(code) == sc.ScanCode(kind=kind, subject_id=uid, epoch=7)


def test_request_round_trip_and_size():
    rid = uuid4()
    code = sc.seal_request(rid)
    assert len(code) == 46
    assert sc.open_code(code) == sc.ScanCode(kind="request", subject_id=rid, epoch=None)


def test_static_code_is_deterministic_per_user_kind_and_epoch():
    uid = uuid4()
    a = sc.seal_static("personal", uid, 0)
    assert a == sc.seal_static("personal", uid, 0)
    assert a != sc.seal_static("personal", uid, 1)
    assert a != sc.seal_static("business", uid, 0)
    assert a != sc.seal_static("personal", uuid4(), 0)


def test_codes_hide_ids():
    uid, rid = uuid4(), uuid4()
    for code, i in ((sc.seal_static("personal", uid, 0), uid), (sc.seal_request(rid), rid)):
        assert i.bytes not in _raw(code)
        assert i.hex not in code


@pytest.mark.parametrize("epoch", [-1, 65536])
def test_epoch_bounds(epoch):
    with pytest.raises(ValueError):
        sc.seal_static("personal", uuid4(), epoch)


@pytest.mark.parametrize("make", ["personal", "request"])
def test_every_flipped_bit_is_invalid(make):
    code = (
        sc.seal_static("personal", uuid4(), 3) if make == "personal" else sc.seal_request(uuid4())
    )
    raw = _raw(code)
    for i in range(len(raw)):
        for bit in (0x01, 0x80):
            bad = bytearray(raw)
            bad[i] ^= bit
            with pytest.raises(sc.ScanCodeInvalid):
                sc.open_code(_enc(bytes(bad)))


def test_truncated_and_extended_codes_are_invalid():
    raw = _raw(sc.seal_static("personal", uuid4(), 0))
    for bad in (raw[:-1], raw + b"\x00", raw[:1], b""):
        with pytest.raises(sc.ScanCodeInvalid):
            sc.open_code(_enc(bad))


def test_unknown_version_is_invalid():
    raw = bytearray(_raw(sc.seal_static("personal", uuid4(), 0)))
    raw[0] = 2
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(_enc(bytes(raw)))


def test_sealed_but_malformed_plaintexts_are_invalid():
    uid = uuid4()
    for plain in (
        b"Z" + uid.bytes + b"\x00\x00",  # unknown kind, static length (M is merchant, B8)
        b"M" + uid.bytes,  # merchant kind, request length
        b"R" + uid.bytes + b"\x00\x00",  # request kind, static length
        b"S" + uid.bytes,  # static kind, request length
    ):
        with pytest.raises(sc.ScanCodeInvalid):
            sc.open_code(sc._seal(plain))


def test_dedicated_key_is_used_and_secret_key_rotation_does_not_matter(monkeypatch):
    monkeypatch.setattr(settings, "QR_SIGNING_KEY", _key())
    code = sc.seal_static("personal", uuid4(), 0)
    monkeypatch.setattr(settings, "SECRET_KEY", settings.SECRET_KEY + "-rotated")
    sc.open_code(code)  # still opens
    monkeypatch.setattr(settings, "QR_SIGNING_KEY", _key())
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(code)


def test_dev_fallback_differs_from_a_real_key(monkeypatch):
    monkeypatch.setattr(settings, "QR_SIGNING_KEY", None)
    code = sc.seal_request(uuid4())
    monkeypatch.setattr(settings, "QR_SIGNING_KEY", _key())
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(code)


@pytest.mark.parametrize("env", ["staging", "production", "prod"])
def test_unset_key_fails_closed_outside_dev(monkeypatch, env):
    monkeypatch.setattr(settings, "QR_SIGNING_KEY", None)
    monkeypatch.setattr(settings, "ENVIRONMENT", env)
    with pytest.raises(sc.QrUnavailable):
        sc.seal_static("personal", uuid4(), 0)


@pytest.mark.parametrize("bad", ["short", base64.urlsafe_b64encode(b"x" * 32).decode(), "!!!"])
def test_malformed_key_refuses_to_boot(monkeypatch, bad):
    monkeypatch.setenv("QR_SIGNING_KEY", bad)
    with pytest.raises(ValueError, match="QR_SIGNING_KEY"):
        Settings()


def test_valid_key_boots(monkeypatch):
    monkeypatch.setenv("QR_SIGNING_KEY", _key())
    assert Settings().QR_SIGNING_KEY


@pytest.mark.parametrize(
    "text",
    ["", "   ", "not a code", "abc+def/ghi", "a" * 600, "====", "https://example.com/"],
)
def test_garbage_is_invalid(text):
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(text)


def test_non_canonical_spelling_is_invalid():
    code = sc.seal_static("personal", uuid4(), 0)  # 36 bytes = 48 chars: no spare bits
    code2 = sc.seal_request(uuid4())  # 34 bytes = 46 chars: 2 spare bits
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    other = code2[:-1] + alphabet[alphabet.index(code2[-1]) ^ 1]
    with pytest.raises(sc.ScanCodeInvalid):
        sc.open_code(other)
    sc.open_code(code)


def test_qr_text_and_extract(monkeypatch):
    monkeypatch.setattr(settings, "MARKETING_BASE_URL", "https://timpbills.com/")
    uid = uuid4()
    code = sc.seal_static("personal", uid, 0)
    text = sc.qr_text(code)
    assert text == f"https://timpbills.com/pay/{code}"
    for variant in (text, text + "/", text + "?src=cam", f"  {text}#x ", code):
        assert sc.open_code(variant).subject_id == uid
