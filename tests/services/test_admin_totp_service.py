"""TOTP second factor for admins (AML plan Task 3)."""

import pyotp
import pytest

from app.core.security import hash_password
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_totp import AdminRecoveryCode, AdminTotp
from app.db.models.admin_user import AdminUser
from app.services import admin_totp_service as mod
from app.services.admin_totp_service import AdminTotpError, AdminTotpService, admin_mfa_enforced


class Clock:
    def __init__(self, t=1_800_000_000.0):  # a multiple of 30: step boundaries are exact
        self.t = t - (t % 30)

    def __call__(self):
        return self.t


@pytest.fixture
def admin(db_session):
    a = AdminUser(email="ops@example.com", password_hash=hash_password("pw"), full_name="Ops")
    db_session.add(a)
    db_session.commit()
    return a


def _enrol(db, admin, clock):
    svc = AdminTotpService(db, clock=clock)
    secret = svc.start_enrolment(admin)["secret"]
    totp = pyotp.TOTP(secret)
    codes = svc.confirm_enrolment(admin, totp.at(clock.t))
    return svc, totp, codes


def test_valid_code_logs_in(db_session, admin):
    clock = Clock()
    svc, totp, _ = _enrol(db_session, admin, clock)
    clock.t += 30  # next step
    assert svc.verify(admin, code=totp.at(clock.t)) == "totp"


def test_code_from_the_neighbouring_step_is_accepted_for_clock_drift(db_session, admin):
    clock = Clock()
    svc, totp, _ = _enrol(db_session, admin, clock)
    clock.t += 30
    assert svc.verify(admin, code=totp.at(clock.t + 30)) == "totp"


def test_code_replay_rejected(db_session, admin):
    clock = Clock()
    svc, totp, _ = _enrol(db_session, admin, clock)
    clock.t += 30
    code = totp.at(clock.t)
    assert svc.verify(admin, code=code) == "totp"
    with pytest.raises(AdminTotpError) as ei:
        svc.verify(admin, code=code)  # same code, same step
    assert ei.value.code == "ADMIN_2FA_INVALID"
    with pytest.raises(AdminTotpError):
        svc.verify(admin, code=totp.at(clock.t - 30))  # an older step than the last used


def test_the_enrolment_code_cannot_be_replayed_to_log_in(db_session, admin):
    clock = Clock()
    svc = AdminTotpService(db_session, clock=clock)
    totp = pyotp.TOTP(svc.start_enrolment(admin)["secret"])
    code = totp.at(clock.t)
    svc.confirm_enrolment(admin, code)
    with pytest.raises(AdminTotpError):
        svc.verify(admin, code=code)


def test_recovery_code_single_use(db_session, admin):
    clock = Clock()
    svc, _totp, codes = _enrol(db_session, admin, clock)
    assert len(codes) == 10 and len(set(codes)) == 10
    assert svc.verify(admin, recovery_code=codes[0]) == "recovery"
    with pytest.raises(AdminTotpError):
        svc.verify(admin, recovery_code=codes[0])
    assert svc.verify(admin, recovery_code=codes[1].upper().replace("-", " ")) == "recovery"
    assert svc.recovery_codes_remaining(admin.id) == 8
    row = db_session.query(AdminAuditLog).filter_by(action="admin.2fa_recovery_used").first()
    assert row is not None and row.after == {"remaining": 9}


def test_recovery_codes_are_stored_only_as_hashes(db_session, admin):
    _svc, _totp, codes = _enrol(db_session, admin, Clock())
    stored = {r.code_hash for r in db_session.query(AdminRecoveryCode).all()}
    assert len(stored) == 10
    assert not stored & set(codes) and not stored & {c.replace("-", "") for c in codes}


def test_five_failures_lock_15_minutes(db_session, admin):
    clock = Clock()
    svc, totp, _ = _enrol(db_session, admin, clock)
    clock.t += 30
    for _ in range(5):
        with pytest.raises(AdminTotpError) as ei:
            svc.verify(admin, code="000000")
        assert ei.value.code == "ADMIN_2FA_INVALID"
    good = totp.at(clock.t)
    with pytest.raises(AdminTotpError) as ei:
        svc.verify(admin, code=good)  # right code, but locked
    assert ei.value.code == "ADMIN_2FA_LOCKED" and ei.value.status == 423
    with pytest.raises(AdminTotpError) as ei:  # recovery codes do not get around it
        svc.verify(admin, recovery_code="aaaaa-bbbbb")
    assert ei.value.code == "ADMIN_2FA_LOCKED"
    clock.t += 15 * 60 - 31  # one second short of 15 minutes
    with pytest.raises(AdminTotpError) as ei:
        svc.verify(admin, code=totp.at(clock.t))
    assert ei.value.code == "ADMIN_2FA_LOCKED"
    clock.t += 31
    assert svc.verify(admin, code=totp.at(clock.t)) == "totp"
    assert db_session.query(AdminAuditLog).filter_by(action="admin.2fa_locked").count() == 1


def test_a_success_resets_the_failure_count(db_session, admin):
    clock = Clock()
    svc, totp, _ = _enrol(db_session, admin, clock)
    for step in range(1, 5):
        clock.t += 30
        for _ in range(4):
            with pytest.raises(AdminTotpError):
                svc.verify(admin, code="000000")
        assert svc.verify(admin, code=totp.at(clock.t)) == "totp"  # never reaches 5 in a row


def test_secret_encrypted_at_rest(db_session, admin):
    svc = AdminTotpService(db_session, clock=Clock())
    secret = svc.start_enrolment(admin)["secret"]
    row = db_session.get(AdminTotp, admin.id)
    assert secret not in row.secret_enc and row.secret_enc.startswith("gAAAA")  # a Fernet token
    assert mod._cipher().decrypt(row.secret_enc.encode()).decode() == secret
    # the raw database value never holds it either
    raw = db_session.execute(
        mod.AdminTotp.__table__.select().where(AdminTotp.admin_id == admin.id)
    ).one()
    assert secret not in " ".join(str(v) for v in raw)


def test_enrolment_rules(db_session, admin):
    clock = Clock()
    svc = AdminTotpService(db_session, clock=clock)
    with pytest.raises(AdminTotpError) as ei:
        svc.confirm_enrolment(admin, "123456")  # not started
    assert ei.value.code == "ADMIN_2FA_NOT_STARTED"
    totp = pyotp.TOTP(svc.start_enrolment(admin)["secret"])
    with pytest.raises(AdminTotpError):
        svc.confirm_enrolment(admin, "000000")  # wrong code leaves it unconfirmed
    assert not svc.is_enrolled(admin.id)
    svc.confirm_enrolment(admin, totp.at(clock.t))
    assert svc.is_enrolled(admin.id)
    with pytest.raises(AdminTotpError) as ei:
        svc.start_enrolment(admin)  # cannot silently replace a confirmed secret
    assert ei.value.code == "ADMIN_2FA_ALREADY_ENROLLED"


def test_start_twice_before_confirming_gives_a_new_secret(db_session, admin):
    svc = AdminTotpService(db_session, clock=Clock())
    first = svc.start_enrolment(admin)["secret"]
    assert svc.start_enrolment(admin)["secret"] != first


def test_reset_removes_secret_and_codes(db_session, admin):
    svc, _totp, _ = _enrol(db_session, admin, Clock())
    svc.reset(admin)
    db_session.commit()
    assert not svc.is_enrolled(admin.id)
    assert db_session.query(AdminRecoveryCode).count() == 0


def test_mfa_cannot_be_switched_off_outside_dev_and_test(monkeypatch):
    monkeypatch.setattr(mod.settings, "ADMIN_MFA_REQUIRED", False)
    monkeypatch.setattr(mod.settings, "ENVIRONMENT", "test")
    assert admin_mfa_enforced() is False  # the unit-test relaxation (ENVIRONMENT=test only)
    for env in ("production", "prod", "staging", "live", "", "development", "dev", "local"):
        monkeypatch.setattr(mod.settings, "ENVIRONMENT", env)
        assert admin_mfa_enforced() is True, env




def test_each_wrong_code_after_a_lock_locks_for_twice_as_long(db_session, admin):
    clock = Clock()
    svc, totp, _ = _enrol(db_session, admin, clock)
    clock.t += 30
    for _ in range(5):
        with pytest.raises(AdminTotpError):
            svc.verify(admin, code="000000")
    row = db_session.get(AdminTotp, admin.id)
    assert (row.locked_until.replace(tzinfo=mod.UTC) - svc._now()).total_seconds() == 900
    seen = []
    for expected in (1800, 3600, 7200):
        clock.t += 24 * 3600  # long after any lock has ended
        with pytest.raises(AdminTotpError) as ei:
            svc.verify(admin, code="000000")  # one wrong guess is enough to lock again
        assert ei.value.code == "ADMIN_2FA_INVALID"
        db_session.refresh(row)
        seen.append(int((row.locked_until.replace(tzinfo=mod.UTC) - svc._now()).total_seconds()))
        assert seen[-1] == min(expected, 24 * 3600)
    # a correct code after the lock ends clears the count: back to the first rung
    clock.t += 24 * 3600
    assert svc.verify(admin, code=totp.at(clock.t)) == "totp"
    db_session.refresh(row)
    assert row.failed_attempts == 0


def test_restarting_enrolment_does_not_clear_a_lock(db_session, admin):
    clock = Clock()
    svc = AdminTotpService(db_session, clock=clock)
    svc.start_enrolment(admin)
    for _ in range(5):
        with pytest.raises(AdminTotpError):
            svc.confirm_enrolment(admin, "000000")
    svc.start_enrolment(admin)  # a fresh secret, but the lock stays
    with pytest.raises(AdminTotpError) as ei:
        svc.confirm_enrolment(admin, "000000")
    assert ei.value.code == "ADMIN_2FA_LOCKED"


def test_a_secret_that_cannot_be_decrypted_is_a_503_not_a_crash(db_session, admin, monkeypatch):
    clock = Clock()
    svc, totp, _ = _enrol(db_session, admin, clock)
    monkeypatch.setattr(mod.settings, "SECRET_KEY", "a-different-secret-key-after-rotation")
    clock.t += 30
    with pytest.raises(AdminTotpError) as ei:
        svc.verify(admin, code=totp.at(clock.t))
    assert ei.value.status == 503 and ei.value.code == "ADMIN_2FA_UNAVAILABLE"


def test_secret_uses_the_app_key_ring_when_one_is_configured(db_session, admin, monkeypatch):
    import base64

    ring = "k1:" + base64.b64encode(bytes(range(32))).decode()
    monkeypatch.setattr(mod.settings, "PII_ENCRYPTION_KEYS", ring)
    monkeypatch.setattr(mod.settings, "PII_ACTIVE_KEY_ID", "k1")
    clock = Clock()
    svc, totp, _ = _enrol(db_session, admin, clock)
    stored = db_session.get(AdminTotp, admin.id).secret_enc
    assert stored.startswith("k1:") and totp.secret not in stored
    clock.t += 30
    assert svc.verify(admin, code=totp.at(clock.t)) == "totp"
    # an older admin row written under the derived key still reads once a ring is set
    monkeypatch.setattr(mod.settings, "PII_ENCRYPTION_KEYS", None)
    assert mod._decrypt_secret(mod._encrypt_secret("ABCDEF")) == "ABCDEF"
