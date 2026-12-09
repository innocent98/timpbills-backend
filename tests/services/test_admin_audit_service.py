"""AdminAuditService: hash chain, tamper detection, PII masking (Task 1)."""

import uuid

import pytest
from sqlalchemy import text

from app.core.security import hash_password
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminUser
from app.services.admin_audit_service import (
    GENESIS_HASH,
    AdminAuditService,
    AuditPiiError,
    mask_for_audit,
)


def _admin(db, email="ops@x.com"):
    a = AdminUser(email=email, password_hash=hash_password("pw"), full_name="Ops")
    db.add(a)
    db.commit()
    db.refresh(a)
    return a


def _record(db, admin, n=1, **kw):
    kw.setdefault("target_type", "user")
    kw.setdefault("target_id", str(uuid.uuid4()))
    kw.setdefault("before", {"status": "a"})
    kw.setdefault("after", {"status": "b"})
    rows = []
    for _ in range(n):
        rows.append(AdminAuditService.record(db, actor=admin, action="user.update", **kw))
    db.commit()
    return rows


def test_first_row_chains_from_genesis_and_next_links_to_it(db_session):
    admin = _admin(db_session)
    r1, r2 = _record(db_session, admin, n=2)
    assert r1.prev_hash == GENESIS_HASH
    assert r2.prev_hash == r1.row_hash
    assert len(r1.row_hash) == 64 and r1.row_hash != r2.row_hash


def test_record_adds_to_session_without_committing(db_session):
    admin = _admin(db_session)
    AdminAuditService.record(db_session, actor=admin, action="x.y", target_type=None, target_id=None)
    db_session.rollback()
    assert db_session.query(AdminAuditLog).count() == 0


def test_record_snapshots_actor_role_email_and_request_context(db_session):
    admin = _admin(db_session)

    class _C:
        host = "203.0.113.9"

    class _S:
        request_id = "req-123"

    class _R:
        client = _C()
        headers = {"user-agent": "pytest-agent"}
        state = _S()

    row = AdminAuditService.record(
        db_session, actor=admin, action="user.update", target_type="user",
        target_id="u1", reason="because", request=_R(),
    )
    db_session.commit()
    assert row.actor_admin_id == admin.id
    assert row.actor_email == "ops@x.com"
    assert row.actor_role == "superadmin"
    assert row.ip_address == "203.0.113.9"
    assert row.user_agent == "pytest-agent"
    assert row.request_id == "req-123"
    assert row.reason == "because"


def test_actor_none_is_allowed_for_failed_logins(db_session):
    row = AdminAuditService.record(
        db_session, actor=None, action="admin.login_failed", target_type="admin_login", target_id=None
    )
    db_session.commit()
    assert row.actor_admin_id is None and row.actor_role is None


def test_verify_chain_ok_on_untouched_log(db_session):
    admin = _admin(db_session)
    _record(db_session, admin, n=5)
    rep = AdminAuditService.verify_chain(db_session)
    assert rep.ok is True and rep.checked == 5 and rep.first_break_id is None


def test_verify_chain_empty_log_is_ok(db_session):
    rep = AdminAuditService.verify_chain(db_session)
    assert rep.ok is True and rep.checked == 0


def test_chain_detects_tamper(db_session):
    admin = _admin(db_session)
    rows = _record(db_session, admin, n=4)
    # SQLite has no trigger, so a raw UPDATE succeeds; verify must catch it.
    db_session.execute(
        text("UPDATE admin_audit_log SET reason = 'edited' WHERE id = :i"), {"i": rows[2].id}
    )
    db_session.commit()
    rep = AdminAuditService.verify_chain(db_session)
    assert rep.ok is False
    assert rep.first_break_id == rows[2].id


def test_chain_detects_deleted_row(db_session):
    admin = _admin(db_session)
    rows = _record(db_session, admin, n=4)
    db_session.execute(text("DELETE FROM admin_audit_log WHERE id = :i"), {"i": rows[1].id})
    db_session.commit()
    rep = AdminAuditService.verify_chain(db_session)
    assert rep.ok is False
    assert rep.first_break_id == rows[2].id  # its prev_hash no longer matches


def test_verify_chain_limit_checks_most_recent_window_only(db_session):
    admin = _admin(db_session)
    _record(db_session, admin, n=6)
    rep = AdminAuditService.verify_chain(db_session, limit=3)
    assert rep.ok is True and rep.checked == 3


def test_before_after_masks_pii(db_session):
    admin = _admin(db_session)
    row = AdminAuditService.record(
        db_session, actor=admin, action="user.update", target_type="user", target_id="u1",
        before={"email": "ada.obi@example.com", "phone": "+2348031234567", "full_name": "Ada Obi"},
        after={"email": "new.name@example.com", "phone": "+2348039999999"},
    )
    db_session.commit()
    blob = str(row.before) + str(row.after)
    for raw in ("ada.obi@example.com", "+2348031234567", "Ada Obi", "new.name@example.com", "+2348039999999"):
        assert raw not in blob
    assert row.before["email"].startswith("a***@e***.com~")
    assert row.before["phone"].startswith("***567~")
    assert row.after["phone"].startswith("***999~")
    assert row.before["full_name"].startswith("A** O**~")


@pytest.mark.parametrize("key", ["bvn", "nin", "BVN", "password", "pin", "totp_secret", "recovery_code", "account_number"])
def test_forbidden_fields_are_never_accepted(db_session, key):
    admin = _admin(db_session)
    with pytest.raises(AuditPiiError):
        AdminAuditService.record(
            db_session, actor=admin, action="user.update", target_type="user", target_id="u1",
            before=None, after={key: "12345678901"},
        )


def test_forbidden_field_nested_is_rejected(db_session):
    admin = _admin(db_session)
    with pytest.raises(AuditPiiError):
        AdminAuditService.record(
            db_session, actor=admin, action="x", target_type=None, target_id=None,
            after={"kyc": {"bvn": "12345678901"}},
        )


def test_mask_for_audit_formats():
    assert mask_for_audit("email", "Ada.Obi@Example.com").startswith("a***@e***.com~")
    assert mask_for_audit("phone", "+2348031234567").startswith("***567~")
    # Same value, same hash suffix (an auditor holding the value can verify).
    assert mask_for_audit("email", "ada.obi@example.com") == mask_for_audit("email", "ADA.OBI@example.com")
    assert mask_for_audit("email", "a@b.com") != mask_for_audit("email", "c@d.com")
    suffix = mask_for_audit("phone", "+2348031234567").split("~")[1]
    assert len(suffix) == 6


def test_mask_for_audit_rejects_bvn_and_nin():
    for f in ("bvn", "nin"):
        with pytest.raises(AuditPiiError):
            mask_for_audit(f, "12345678901")


def test_oversized_client_supplied_fields_are_bounded(db_session):
    """X-Request-Id and friends are attacker-controlled: they must be truncated
    so an oversized value can never make the audit insert fail (which would
    both block the action and hide a failed login)."""
    class _C:
        host = "2001:0db8:85a3:0000:0000:8a2e:0370:7334" + "9" * 40

    class _S:
        request_id = "r" * 5000

    class _R:
        client = _C()
        headers = {"user-agent": "u" * 5000}
        state = _S()

    row = AdminAuditService.record(
        db_session, actor=None, action="admin.login_failed", target_type="t" * 99,
        target_id="i" * 500, request=_R(),
    )
    db_session.commit()
    assert len(row.request_id) == 64 and len(row.ip_address) == 45
    assert len(row.user_agent) == 256 and len(row.target_id) == 64 and len(row.target_type) == 32
    assert AdminAuditService.verify_chain(db_session).ok is True


def test_pii_tag_is_keyed_so_a_table_copy_cannot_confirm_a_guess(monkeypatch):
    """The 6 character tag is an HMAC under a server-held pepper: without the
    key an attacker cannot hash a guessed email or phone to test for a match."""
    import hashlib

    from app.core.config import settings

    value = "ada.obi@example.com"
    tag = mask_for_audit("email", value).split("~")[1]
    assert tag != hashlib.sha256(value.encode()).hexdigest()[:6]  # not a bare sha256
    monkeypatch.setattr(settings, "SECRET_KEY", "a-different-server-key")
    assert mask_for_audit("email", value).split("~")[1] != tag


@pytest.mark.parametrize(
    "key", ["user_bvn", "new_password", "access_token", "otp_code", "totpSecret", "customer-nin",
            "api_key", "bank_account_number", "recovery_codes", "Authorization"],
)
def test_forbidden_keys_match_compounds_not_just_exact(db_session, key):
    admin = _admin(db_session)
    with pytest.raises(AuditPiiError):
        AdminAuditService.record(
            db_session, actor=admin, action="x", target_type=None, target_id=None, after={key: "v"}
        )


@pytest.mark.parametrize("key", ["status", "running", "pinned_note_id", "amount", "reason_code"])
def test_ordinary_keys_are_not_refused(db_session, key):
    admin = _admin(db_session)
    AdminAuditService.record(
        db_session, actor=admin, action="x", target_type=None, target_id=None, after={key: "v"}
    )


def test_free_text_reason_is_scrubbed_of_emails_and_long_numbers(db_session):
    admin = _admin(db_session)
    row = AdminAuditService.record(
        db_session, actor=admin, action="x", target_type=None, target_id=None,
        reason="called ada@example.com on +234 803 123 4567, bvn 22212345678, ticket 4411",
    )
    db_session.commit()
    assert "ada@example.com" not in row.reason and "803" not in row.reason and "2221234" not in row.reason
    assert "ticket 4411" in row.reason  # short numbers are not PII


def test_verify_chain_works_across_multiple_batches(db_session, monkeypatch):
    from app.services import admin_audit_service

    monkeypatch.setattr(admin_audit_service, "_VERIFY_BATCH", 2)
    admin = _admin(db_session)
    rows = _record(db_session, admin, n=5)
    assert AdminAuditService.verify_chain(db_session).checked == 5
    db_session.execute(
        text("UPDATE admin_audit_log SET reason = 'edited' WHERE id = :i"), {"i": rows[4].id}
    )
    db_session.commit()
    rep = AdminAuditService.verify_chain(db_session)
    assert rep.ok is False and rep.first_break_id == rows[4].id


def test_record_flushes_pending_action_writes_before_the_chain_step(db_session):
    """autoflush is off in prod: record() must flush the action's own writes
    first so the chain lock is never held while they wait on row locks."""
    admin = _admin(db_session)
    admin.full_name = "Changed"  # pending, unflushed
    seen = {}
    orig = db_session.flush

    def spy():
        seen.setdefault("dirty_before", bool(db_session.dirty))
        return orig()

    db_session.flush = spy
    AdminAuditService.record(db_session, actor=admin, action="x", target_type=None, target_id=None)
    assert seen["dirty_before"] is True
