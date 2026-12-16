"""Admin sign-in with a second factor (AML plan Task 3)."""
import pyotp
import pytest

from app.api.deps import get_admin_session_store
from app.core.config import settings
from app.core.security import hash_password
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminRole, AdminUser
from app.main import app
from app.services import admin_totp_service as totp_mod
from app.services.admin_session_store import AdminSessionStore

API = "/api/v1/admin"
PW = "x" * 16


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t - (t % 30)

    def __call__(self):
        return self.t


@pytest.fixture
def mfa(monkeypatch):
    """Switch the second factor ON (the unit suite runs with it relaxed) and
    pin the TOTP clock to a movable value."""
    monkeypatch.setattr(settings, "ADMIN_MFA_REQUIRED", True)
    monkeypatch.setattr(settings, "ADMIN_COOKIE_SECURE", False)
    clock = Clock()
    monkeypatch.setattr(totp_mod, "_wall_clock", clock)
    return clock


def _seed(db, email="ops@example.com", role=AdminRole.superadmin):
    a = AdminUser(email=email, password_hash=hash_password(PW), full_name="Ops", role=role)
    db.add(a)
    db.commit()
    return a


async def _password_step(client, email="ops@example.com"):
    r = await client.post(f"{API}/login", json={"email": email, "password": PW})
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def _enrol(client, clock, email="ops@example.com"):
    """Password step -> enrol start -> confirm. Returns (totp, recovery_codes, confirm response)."""
    data = await _password_step(client, email)
    assert data["status"] == "mfa_enrol_required"
    tok = data["enrol_token"]
    start = await client.post(f"{API}/2fa/enrol/start", json={"enrol_token": tok})
    assert start.status_code == 200, start.text
    totp = pyotp.TOTP(start.json()["data"]["secret"])
    r = await client.post(
        f"{API}/2fa/enrol/confirm", json={"enrol_token": tok, "code": totp.at(clock.t)}
    )
    assert r.status_code == 200, r.text
    return totp, r.json()["data"]["recovery_codes"], r


@pytest.mark.asyncio
async def test_login_without_enrolment_only_reaches_enrol(admin_ctx, mfa):
    client, db, _ = admin_ctx
    _seed(db)
    data = await _password_step(client)
    assert set(data) == {"status", "enrol_token"}
    assert settings.ADMIN_SESSION_COOKIE_NAME not in client.cookies  # no session yet
    assert (await client.get(f"{API}/me")).status_code == 401
    # the enrol token is not a session: it opens nothing but the enrolment routes
    client.headers["Authorization"] = f"Bearer {data['enrol_token']}"
    assert (await client.get(f"{API}/admins")).status_code == 401
    del client.headers["Authorization"]
    # and it cannot stand in for a login challenge
    r = await client.post(
        f"{API}/login/2fa", json={"challenge_token": data["enrol_token"], "code": "123456"}
    )
    assert r.status_code == 401 and r.json()["error"]["code"] == "ADMIN_2FA_CHALLENGE_EXPIRED"


@pytest.mark.asyncio
async def test_enrol_then_sign_in_with_a_code(admin_ctx, mfa):
    client, db, _ = admin_ctx
    _seed(db)
    totp, codes, confirm = await _enrol(client, mfa)
    body = confirm.json()["data"]
    assert body["status"] == "ok" and body["admin"]["email"] == "ops@example.com"
    assert len(codes) == 10 and body["csrf_token"]
    assert (await client.get(f"{API}/me")).json()["data"]["mfa_enrolled"] is True  # signed in by confirm

    client.cookies.clear()
    data = await _password_step(client)
    assert set(data) == {"status", "challenge_token"} and data["status"] == "mfa_required"
    assert settings.ADMIN_SESSION_COOKIE_NAME not in client.cookies
    mfa.t += 30  # the enrolment code's step is used up
    r = await client.post(
        f"{API}/login/2fa", json={"challenge_token": data["challenge_token"], "code": totp.at(mfa.t)}
    )
    assert r.status_code == 200 and r.json()["data"]["status"] == "ok"
    assert (await client.get(f"{API}/me")).status_code == 200


@pytest.mark.asyncio
async def test_wrong_code_and_replay_are_refused(admin_ctx, mfa):
    client, db, _ = admin_ctx
    _seed(db)
    totp, _codes, _ = await _enrol(client, mfa)
    client.cookies.clear()
    chal = (await _password_step(client))["challenge_token"]
    r = await client.post(f"{API}/login/2fa", json={"challenge_token": chal, "code": "000000"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "ADMIN_2FA_INVALID"
    mfa.t += 30
    code = totp.at(mfa.t)
    ok = await client.post(f"{API}/login/2fa", json={"challenge_token": chal, "code": code})
    assert ok.status_code == 200
    # the challenge is spent, and the same code cannot be used again
    again = await client.post(f"{API}/login/2fa", json={"challenge_token": chal, "code": code})
    assert again.status_code == 401 and again.json()["error"]["code"] == "ADMIN_2FA_CHALLENGE_EXPIRED"
    client.cookies.clear()
    chal2 = (await _password_step(client))["challenge_token"]
    replay = await client.post(f"{API}/login/2fa", json={"challenge_token": chal2, "code": code})
    assert replay.status_code == 401 and replay.json()["error"]["code"] == "ADMIN_2FA_INVALID"


@pytest.mark.asyncio
async def test_recovery_code_signs_in_once(admin_ctx, mfa):
    client, db, _ = admin_ctx
    _seed(db)
    _totp, codes, _ = await _enrol(client, mfa)
    client.cookies.clear()
    chal = (await _password_step(client))["challenge_token"]
    r = await client.post(f"{API}/login/2fa", json={"challenge_token": chal, "recovery_code": codes[0]})
    assert r.status_code == 200 and r.json()["data"]["recovery_codes_remaining"] == 9
    client.cookies.clear()
    chal = (await _password_step(client))["challenge_token"]
    again = await client.post(f"{API}/login/2fa", json={"challenge_token": chal, "recovery_code": codes[0]})
    assert again.status_code == 401 and again.json()["error"]["code"] == "ADMIN_2FA_INVALID"


@pytest.mark.asyncio
async def test_five_failures_lock_15_minutes(admin_ctx, mfa):
    client, db, _ = admin_ctx
    _seed(db)
    totp, _codes, _ = await _enrol(client, mfa)
    client.cookies.clear()
    chal = (await _password_step(client))["challenge_token"]
    for _ in range(5):
        r = await client.post(f"{API}/login/2fa", json={"challenge_token": chal, "code": "000000"})
        assert r.status_code == 401
    mfa.t += 30
    locked = await client.post(f"{API}/login/2fa", json={"challenge_token": chal, "code": totp.at(mfa.t)})
    assert locked.status_code == 423 and locked.json()["error"]["code"] == "ADMIN_2FA_LOCKED"
    mfa.t += 15 * 60
    ok = await client.post(f"{API}/login/2fa", json={"challenge_token": chal, "code": totp.at(mfa.t)})
    assert ok.status_code == 200
    actions = {r.action for r in db.query(AdminAuditLog).all()}
    assert {"admin.2fa_failed", "admin.2fa_locked", "admin.2fa_enrolled", "admin.login"} <= actions


@pytest.mark.asyncio
async def test_login_audit_row_says_how_two_factor_was_proved(admin_ctx, mfa):
    client, db, _ = admin_ctx
    _seed(db)
    await _enrol(client, mfa)
    row = db.query(AdminAuditLog).filter_by(action="admin.login").one()
    assert row.after == {"factor": "enrol"}


@pytest.mark.asyncio
async def test_challenge_for_a_disabled_admin_is_refused(admin_ctx, mfa):
    client, db, _ = admin_ctx
    admin = _seed(db)
    totp, _codes, _ = await _enrol(client, mfa)
    client.cookies.clear()
    chal = (await _password_step(client))["challenge_token"]
    admin.is_active = False
    db.commit()
    mfa.t += 30
    r = await client.post(f"{API}/login/2fa", json={"challenge_token": chal, "code": totp.at(mfa.t)})
    assert r.status_code == 403 and r.json()["error"]["code"] == "ADMIN_DISABLED"


@pytest.mark.asyncio
async def test_enrolled_admin_cannot_enrol_again_with_a_token(admin_ctx, mfa):
    client, db, _ = admin_ctx
    _seed(db)
    await _enrol(client, mfa)
    client.cookies.clear()
    # an enrolled admin never gets an enrol token from the password step
    assert (await _password_step(client))["status"] == "mfa_required"


@pytest.mark.asyncio
async def test_disable_admin_kills_sessions(admin_ctx, login_admin, mfa):
    client, db, fake_redis = admin_ctx
    csrf = await login_admin(email="boss@example.com", role=AdminRole.superadmin)
    victim = _seed(db, email="victim@example.com", role=AdminRole.support)
    store = AdminSessionStore(redis=fake_redis, ttl_seconds=1800)
    sids = [
        await store.create(admin_id=str(victim.id), role="support", mfa_at=store.now())
        for _ in range(2)
    ]
    r = await client.patch(
        f"{API}/admins/{victim.id}", json={"is_active": False, "reason": "left the company"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200, r.text
    assert [await store.get(s) for s in sids] == [None, None]
    # reactivating does not bring an old cookie back
    r = await client.patch(
        f"{API}/admins/{victim.id}", json={"is_active": True, "reason": "back again"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 200
    assert [await store.get(s) for s in sids] == [None, None]


@pytest.mark.asyncio
async def test_csrf_bound_to_session(admin_ctx, login_admin):
    """A csrf token that is valid for one session is useless in another, even when
    the cookie and header agree with each other."""
    client, db, fake_redis = admin_ctx
    await login_admin(email="boss@example.com", role=AdminRole.superadmin)  # csrf-test-token
    body = {"email": "n@example.com", "full_name": "New Person", "role": "support",
            "password": ("x" * 16)}
    ok = await client.post(f"{API}/admins", json=body, headers={"X-CSRF-Token": "csrf-test-token"})
    assert ok.status_code == 201

    # same session cookie, but cookie and header carry a token from some other session
    client.cookies.set(settings.ADMIN_CSRF_COOKIE_NAME, "token-from-another-session")
    bad = await client.post(
        f"{API}/admins", json={**body, "email": "m@example.com"},
        headers={"X-CSRF-Token": "token-from-another-session"},
    )
    assert bad.status_code == 403 and bad.json()["error"]["code"] == "CSRF_FAILED"
    # header and cookie disagreeing is still refused
    client.cookies.set(settings.ADMIN_CSRF_COOKIE_NAME, "csrf-test-token")
    assert (
        await client.post(
            f"{API}/admins", json={**body, "email": "k@example.com"}, headers={"X-CSRF-Token": "x"}
        )
    ).status_code == 403


@pytest.mark.asyncio
async def test_login_response_csrf_is_the_session_csrf(admin_ctx, monkeypatch):
    client, db, _ = admin_ctx
    monkeypatch.setattr(settings, "ADMIN_COOKIE_SECURE", False)
    _seed(db)  # MFA relaxed (unit suite default): single-step login
    data = await _password_step(client)
    assert data["status"] == "ok"
    r = await client.post(
        f"{API}/admins",
        json={"email": "p@example.com", "full_name": "Pp Pp", "role": "support",
              "password": ("x" * 16)},
        headers={"X-CSRF-Token": data["csrf_token"]},
    )
    assert r.status_code == 201


@pytest.mark.asyncio
async def test_step_up_required_then_granted(admin_ctx, mfa):
    from fastapi import Depends, FastAPI  # noqa: F401

    from app.api.deps import require_admin, require_step_up

    client, db, fake_redis = admin_ctx
    _seed(db)
    totp, _codes, _ = await _enrol(client, mfa)

    @app.get("/api/v1/_test/needs-step-up")
    async def _probe(admin=Depends(require_step_up(300))):  # noqa: B008
        return {"ok": True}

    try:
        store = AdminSessionStore(redis=fake_redis, ttl_seconds=1800)
        sid = client.cookies.get(settings.ADMIN_SESSION_COOKIE_NAME)
        csrf = client.cookies.get(settings.ADMIN_CSRF_COOKIE_NAME)
        data = await store.get(sid)
        assert (await client.get("/api/v1/_test/needs-step-up")).status_code == 200  # just signed in
        await store.set_mfa_at(sid, data["mfa_at"] - 301)  # the proof is now 5 min 1 s old
        r = await client.get("/api/v1/_test/needs-step-up")
        assert r.status_code == 403 and r.json()["error"]["code"] == "STEP_UP_REQUIRED"
        assert r.json()["error"]["details"] == {"max_age_seconds": 300}
        mfa.t += 30
        bad = await client.post(f"{API}/2fa/step-up", json={"code": "000000"}, headers={"X-CSRF-Token": csrf})
        assert bad.status_code == 401
        ok = await client.post(
            f"{API}/2fa/step-up", json={"code": totp.at(mfa.t)}, headers={"X-CSRF-Token": csrf}
        )
        assert ok.status_code == 200 and ok.json()["data"] == {"step_up_valid_seconds": 300}
        assert (await client.get("/api/v1/_test/needs-step-up")).status_code == 200
        assert db.query(AdminAuditLog).filter_by(action="admin.step_up").count() == 1
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/api/v1/_test/needs-step-up"]
        _ = require_admin


@pytest.mark.asyncio
async def test_idle_session_is_refused_with_session_expired(admin_ctx):
    client, db, fake_redis = admin_ctx

    class _C:
        t = 1_000_000.0

        def __call__(self):
            return self.t

    clock = _C()
    store = AdminSessionStore(redis=fake_redis, ttl_seconds=1800, clock=clock)
    app.dependency_overrides[get_admin_session_store] = lambda: store
    try:
        admin = _seed(db)
        sid = await store.create(admin_id=str(admin.id), role="superadmin", mfa_at=clock())
        client.cookies.set(settings.ADMIN_SESSION_COOKIE_NAME, sid)
        assert (await client.get(f"{API}/me")).status_code == 200
        clock.t += 1801
        r = await client.get(f"{API}/me")
        assert r.status_code == 401 and r.json()["error"]["code"] == "ADMIN_SESSION_EXPIRED"
    finally:
        app.dependency_overrides.pop(get_admin_session_store, None)


@pytest.mark.asyncio
async def test_me_reports_mfa_enrolled_false_before_enrolment(admin_ctx, login_admin):
    client, _db, _ = admin_ctx
    await login_admin()
    assert (await client.get(f"{API}/me")).json()["data"]["mfa_enrolled"] is False


@pytest.mark.asyncio
async def test_enrol_token_is_spent_by_confirm(admin_ctx, mfa):
    client, db, _ = admin_ctx
    _seed(db)
    tok = (await _password_step(client))["enrol_token"]
    start = await client.post(f"{API}/2fa/enrol/start", json={"enrol_token": tok})
    totp = pyotp.TOTP(start.json()["data"]["secret"])
    ok = await client.post(f"{API}/2fa/enrol/confirm", json={"enrol_token": tok, "code": totp.at(mfa.t)})
    assert ok.status_code == 200
    again = await client.post(f"{API}/2fa/enrol/start", json={"enrol_token": tok})
    assert again.status_code == 401 and again.json()["error"]["code"] == "ADMIN_2FA_ENROL_EXPIRED"


@pytest.mark.asyncio
async def test_wrong_step_up_codes_count_toward_the_same_lockout(admin_ctx, mfa):
    client, db, _ = admin_ctx
    _seed(db)
    totp, _codes, _ = await _enrol(client, mfa)
    csrf = client.cookies.get(settings.ADMIN_CSRF_COOKIE_NAME)
    for _ in range(5):
        r = await client.post(f"{API}/2fa/step-up", json={"code": "000000"}, headers={"X-CSRF-Token": csrf})
        assert r.status_code == 401
    mfa.t += 30
    r = await client.post(f"{API}/2fa/step-up", json={"code": totp.at(mfa.t)}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 423 and r.json()["error"]["code"] == "ADMIN_2FA_LOCKED"


@pytest.mark.asyncio
async def test_five_wrong_passwords_lock_the_account_for_the_right_one_too(admin_ctx, monkeypatch):
    client, db, fake_redis = admin_ctx
    monkeypatch.setattr(settings, "ADMIN_COOKIE_SECURE", False)
    admin = _seed(db)  # unit suite: 2FA relaxed, so a good login returns a session
    for _ in range(5):
        r = await client.post(f"{API}/login", json={"email": "ops@example.com", "password": "wrong"})
        assert r.status_code == 401
    locked = await client.post(f"{API}/login", json={"email": "ops@example.com", "password": PW})
    assert locked.status_code == 401 and locked.json()["error"]["code"] == "ADMIN_INVALID_CREDENTIALS"
    reasons = [r.reason for r in db.query(AdminAuditLog).filter_by(action="admin.login_failed")]
    assert reasons[-1] == "account_locked"
    await fake_redis.delete(f"admin_pw_fail:{admin.id}")  # the 15 minutes pass
    ok = await client.post(f"{API}/login", json={"email": "ops@example.com", "password": PW})
    assert ok.status_code == 200 and ok.json()["data"]["status"] == "ok"
    # a good login resets the count
    for _ in range(4):
        await client.post(f"{API}/login", json={"email": "ops@example.com", "password": "wrong"})
    assert (await client.post(f"{API}/login", json={"email": "ops@example.com", "password": PW})).status_code == 200


@pytest.mark.asyncio
async def test_a_wrong_password_for_an_unknown_email_creates_no_lock_state(admin_ctx):
    client, db, fake_redis = admin_ctx
    for _ in range(6):
        await client.post(f"{API}/login", json={"email": "ghost@example.com", "password": "wrong"})
    assert [k async for k in fake_redis.scan_iter("admin_pw_fail:*")] == []


@pytest.mark.asyncio
async def test_parallel_password_guesses_are_capped_before_they_are_checked(admin_ctx, monkeypatch):
    import asyncio

    from app.api.v1.endpoints import admin_auth

    client, db, _ = admin_ctx
    monkeypatch.setattr(settings, "ADMIN_COOKIE_SECURE", False)
    admin = _seed(db)
    checked = []
    real = admin_auth.verify_password_async

    async def counting(pw, hashed):
        checked.append(hashed)
        return await real(pw, hashed)

    monkeypatch.setattr(admin_auth, "verify_password_async", counting)
    await asyncio.gather(*[
        client.post(f"{API}/login", json={"email": "ops@example.com", "password": f"guess-{i}"})
        for i in range(20)
    ])
    # every attempt runs one verify (real or dummy hash), but only five slots
    # were ever spent on the real hash: the other fifteen hit the lock first.
    assert len(checked) == 20
    assert checked.count(admin.password_hash) == settings.ADMIN_PASSWORD_LOCKOUT_ATTEMPTS
    ok = await client.post(f"{API}/login", json={"email": "ops@example.com", "password": PW})
    assert ok.status_code == 401  # locked: even the right password is refused
