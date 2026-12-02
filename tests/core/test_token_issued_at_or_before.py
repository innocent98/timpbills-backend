"""Sub-second revocation compare: ``iat_ms`` claim + ``token_issued_at_or_before``."""

from datetime import UTC, datetime, timedelta

from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    token_issued_at_or_before,
)

# 2026-12-02T10:00:00Z exactly, so every expectation below is plain arithmetic.
T0 = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
T0_S = int(T0.timestamp())
T0_MS = T0_S * 1000


def _p(**claims):
    return claims


def test_revoked_at_none_is_not_revoked():
    assert token_issued_at_or_before(_p(iat=T0_S, iat_ms=T0_MS), None) is False


def test_missing_iat_is_rejected():
    assert token_issued_at_or_before(_p(), T0) is True
    assert token_issued_at_or_before(_p(iat_ms=T0_MS), T0) is True  # no iat at all


def test_same_second_issued_after_the_stamp_is_accepted():
    stamp = T0 + timedelta(milliseconds=200)
    assert token_issued_at_or_before(_p(iat=T0_S, iat_ms=T0_MS + 300), stamp) is False


def test_same_second_issued_before_the_stamp_is_rejected():
    stamp = T0 + timedelta(milliseconds=200)
    assert token_issued_at_or_before(_p(iat=T0_S, iat_ms=T0_MS + 100), stamp) is True


def test_same_millisecond_is_rejected():
    stamp = T0 + timedelta(milliseconds=200, microseconds=900)
    assert token_issued_at_or_before(_p(iat=T0_S, iat_ms=T0_MS + 200), stamp) is True
    assert token_issued_at_or_before(_p(iat=T0_S, iat_ms=T0_MS + 201), stamp) is False


def test_legacy_token_without_iat_ms_keeps_second_precision():
    stamp = T0 + timedelta(milliseconds=200)
    assert token_issued_at_or_before(_p(iat=T0_S), stamp) is True  # same second: revoked
    assert token_issued_at_or_before(_p(iat=T0_S - 1), stamp) is True
    assert token_issued_at_or_before(_p(iat=T0_S + 1), stamp) is False


def test_iat_as_datetime_is_accepted():
    assert token_issued_at_or_before(_p(iat=T0), T0) is True
    assert token_issued_at_or_before(_p(iat=T0 + timedelta(seconds=1)), T0) is False


def test_naive_revoked_at_is_treated_as_utc():
    naive = T0.replace(tzinfo=None) + timedelta(milliseconds=200)
    assert token_issued_at_or_before(_p(iat=T0_S, iat_ms=T0_MS + 100), naive) is True
    assert token_issued_at_or_before(_p(iat=T0_S, iat_ms=T0_MS + 300), naive) is False


def test_tokens_carry_iat_ms_consistent_with_iat():
    for token in (
        create_access_token(subject="u"),
        create_refresh_token(subject="u", jti="j"),
    ):
        claims = decode_token(token)
        assert claims["iat_ms"] // 1000 == claims["iat"]


def test_overridden_iat_drives_iat_ms():
    when = T0 + timedelta(milliseconds=250)
    access = decode_token(create_access_token(subject="u", extra={"iat": when}))
    refresh = decode_token(create_refresh_token(subject="u", jti="j", issued_at=when))
    assert access["iat_ms"] == refresh["iat_ms"] == T0_MS + 250
    assert access["iat"] == refresh["iat"] == T0_S
