"""Dev tool: capture real responses for passwordless biometric sign in.

Starts uvicorn against a smoke DB seeded with scripts/seed_dev_user.py and acts
as the phone: it holds a real P-256 key (``cryptography``) and signs exactly as
the app does (v1 message for enroll and pay, v2 message for login). Every
request/response pair is written to
``docs/fe-integration-captures/biometric-login/NN-name.json``.

    DATABASE_URL=postgresql://test_user:test_password@localhost:55433/timpbills_smoke \\
    REDIS_URL=redis://localhost:56380/6 FORCE_FAKE_PROVIDERS=true \\
    ENVIRONMENT=development SECRET_KEY=smoke-secret \\
    poetry run python scripts/capture_biometric_login.py

Everything is real HTTP, with these exceptions (each is labelled in the capture
``_how`` field and in the FE guide):

* States reached by writing to Postgres/Redis directly: PIN lock is reached with
  five real wrong PINs; account disabled, unverified email and the 30 day
  inactivity expiry are set in the database; the pause is reached with five
  real bad signatures (limiter buckets are cleared between batches because
  challenge + login share a 10/min bucket).
* The "This was not me" token is minted in-process with
  ``create_bio_not_me_token`` (the email goes to a fake provider). The expired
  and wrong-scope tokens are crafted with the same secret.
* Flag-off rows restart uvicorn with the flag off.

Captures are redacted at write time: JWTs keep their first 12 chars + "...",
the seeded phone/email/name/user id are replaced with placeholders, the PIN is
"0000". key_id becomes a labelled placeholder UUID (stable per real value, so
the same key reads the same across files), device_id PLACEHOLDER_device_id_<n>,
nonce PLACEHOLDER_nonce_<n>, signature PLACEHOLDER_signature, public_key
PLACEHOLDER_public_key. The placeholders will not verify against anything.
"""
from __future__ import annotations

import base64
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import redis as redis_lib
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # the venv may have another checkout installed
OUT = ROOT / "docs" / "fe-integration-captures" / "biometric-login"
PORT = int(os.environ.get("SIM_PORT", "8013"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"
PHONE, PASSWORD, PIN = "+2348000000001", "Test1234!", "1357"
DEVICE_A = "bio_capture_device_a_0001"
DEVICE_B = "bio_capture_device_b_0002"
LOG = os.environ.get("SIM_SERVER_LOG", "/tmp/claude-501/bio-login-api.log")

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")
_counter = 0
_server: subprocess.Popen | None = None
_user_id = ""
_how = ""
_R = redis_lib.Redis.from_url(os.environ["REDIS_URL"])


# ---------------------------------------------------------------- server mgmt
def stop_server() -> None:
    global _server
    if _server is not None:
        _server.send_signal(signal.SIGINT)
        try:
            _server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _server.kill()
        _server = None


def start_server(extra_env: dict[str, str] | None = None) -> None:
    stop_server()
    env = {
        **os.environ,
        "AUTH_BIOMETRIC_ENABLED": "true",
        "AUTH_BIOMETRIC_LOGIN_ENABLED": "true",
        "FORCE_FAKE_PROVIDERS": "true",
        "ENVIRONMENT": "development",
        **(extra_env or {}),
    }
    Path(LOG).parent.mkdir(parents=True, exist_ok=True)
    log = open(LOG, "ab")
    global _server
    _server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=log, stderr=log,
    )
    for _ in range(60):
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                reset_limiter()
                return
        except httpx.HTTPError:
            time.sleep(0.5)
    raise RuntimeError("API did not become healthy")


def reset_limiter() -> None:
    """Clear slowapi buckets (they live in Redis) without touching other state."""
    for pattern in ("LIMITS:*",):
        keys = list(_R.scan_iter(pattern))
        if keys:
            _R.delete(*keys)


# ------------------------------------------------------------------- redaction
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_ZERO_KEY = "00000000-0000-4000-8000-000000000000"  # deliberate "unknown key" sentinel
_key_map: dict[str, str] = {}
_device_map: dict[str, str] = {}
_nonce_map: dict[str, str] = {}


def _key_placeholder(real: str) -> str:
    low = real.lower()
    if low not in _key_map:
        _key_map[low] = f"00000000-0000-4000-8000-{len(_key_map) + 10:012x}"
    ph = _key_map[low]
    return ph.upper() if real != low else ph


def _device_placeholder(real: str) -> str:
    if real not in _device_map:
        _device_map[real] = f"PLACEHOLDER_device_id_{len(_device_map) + 1}"
    return _device_map[real]


def _nonce_placeholder(real: str) -> str:
    if real not in _nonce_map:
        _nonce_map[real] = f"PLACEHOLDER_nonce_{len(_nonce_map) + 1}"
    return _nonce_map[real]


def _is_real_nonce(v: str) -> bool:
    return len(v) >= 40 and set(v) != {"x"} and not v.startswith("not-a-real")


def _redact_str(s: str) -> str:
    s = _JWT.sub(lambda m: m.group(0)[:12] + "...", s)
    # Real ids can also sit inside paths and messages: replace known values.
    for real, ph in sorted(_device_map.items(), key=lambda kv: -len(kv[0])):
        s = s.replace(real, ph)
    for real, fake in ((PHONE, "+2340000000000"), ("dev@timpbills.test", "user@example.com"),
                       ("Dev Tester", "Test User"), (_user_id, "00000000-0000-0000-0000-000000000000")):
        if real:
            s = s.replace(real, fake)
    return s


def _redact(obj, key: str = ""):
    if isinstance(obj, dict):
        return {k: _redact(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, key) for v in obj]
    if isinstance(obj, str):
        if key == "pin":
            return "0000"
        if key == "signature" and len(obj) >= 40:
            return "PLACEHOLDER_signature"
        if key == "public_key" and len(obj) >= 40:
            return "PLACEHOLDER_public_key"
        if key == "nonce" and _is_real_nonce(obj):
            return _nonce_placeholder(obj)
        if key == "key_id" and _UUID.match(obj) and obj.lower() != _ZERO_KEY:
            return _key_placeholder(obj)
        if key == "device_id" and obj.startswith("bio_capture_device_"):
            return _device_placeholder(obj)
        return _redact_str(obj)
    return obj


def how(text: str) -> None:
    """Label how the NEXT captures reached their state (empty = plain live call)."""
    global _how
    _how = text


def record(name, method, path, headers, body, resp: httpx.Response) -> httpx.Response:
    global _counter
    _counter += 1
    try:
        resp_body = resp.json() if resp.content else None
    except ValueError:
        resp_body = resp.text
    cap = {
        "_note": ("Captured live by scripts/capture_biometric_login.py. Tokens trimmed to 12 chars, "
                  "phone/email/name/user id and PIN replaced by placeholders; key ids, device ids, "
                  "nonces, signatures and public keys are PLACEHOLDER values that will not verify."),
        "request": {"method": method, "path": _redact_str(path), "headers": _redact(headers), "body": _redact(body)},
        "response": {"status": resp.status_code, "body": _redact(resp_body)},
    }
    if _how:
        cap["_how"] = _how
    if resp.headers.get("retry-after"):
        cap["response"]["headers"] = {"Retry-After": resp.headers["retry-after"]}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{_counter:02d}-{name}.json").write_text(json.dumps(cap, indent=2) + "\n")
    print(f"{_counter:02d} {name}: {method} {_redact_str(path)} -> {resp.status_code}")
    return resp


_bio_hits = 0
_auto_reset = True


def call(name, method, path, *, body=None, token=None) -> httpx.Response:
    global _bio_hits
    if _auto_reset and "/auth/biometric/login" in path:
        _bio_hits += 1
        if _bio_hits > 8:  # challenge + login share a 10/min bucket: stay under it
            reset_limiter()
            _bio_hits = 1
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = httpx.request(method, BASE + path, headers=headers, json=body, timeout=20)
    return record(name, method, path, headers, body, resp)


# ------------------------------------------------------------------ DB helpers
def _user_update(**fields) -> None:
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        for k, v in fields.items():
            setattr(u, k, v)
        db.commit()
    finally:
        db.close()


def reset_dev_user() -> None:
    """Known starting state: seeded password/PIN, verified, no key, no stamps."""
    from app.core.security import hash_password, hash_pin
    from app.db.models.biometric_key import BiometricKey
    from app.db.models.user import User
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        u = db.query(User).filter(User.phone == PHONE).one()
        u.password_hash = hash_password(PASSWORD)
        u.pin_hash = hash_pin(PIN)
        u.tokens_revoked_at = None
        u.email_verified = True
        u.is_phone_verified = True
        u.is_active = True
        u.deleted_at = None
        db.query(BiometricKey).filter(BiometricKey.user_id == u.id).delete()
        db.commit()
    finally:
        db.close()
    for pat in (f"pin_attempts:{_user_id}", f"pin_locked:{_user_id}"):
        _R.delete(pat)
    for pat in (f"bio_pay_block:{_user_id}*", f"bio_pay_ok:{_user_id}:*"):
        for k in _R.scan_iter(pat):
            _R.delete(k)
    for k in list(_R.scan_iter("bio_login_*")) + list(_R.scan_iter("bio_not_me_used:*")):
        _R.delete(k)
    reset_limiter()


def backdate_key(*, days: int) -> None:
    from app.db.models.biometric_key import BiometricKey
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        row = db.query(BiometricKey).first()
        old = datetime.now(UTC) - timedelta(days=days)
        row.enrolled_at, row.last_used_at, row.last_login_at = old, None, None
        db.commit()
    finally:
        db.close()


# ------------------------------------------------------------------ device sim
class Phone:
    """Stands in for the Secure Enclave / Keystore: a real P-256 key."""

    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.key = ec.generate_private_key(ec.SECP256R1())
        spki = self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.public_key_b64 = base64.b64encode(spki).decode()
        self.key_id: str | None = None

    def _sign(self, message: str) -> str:
        return base64.b64encode(self.key.sign(message.encode(), ec.ECDSA(hashes.SHA256()))).decode()

    def sign_v1(self, purpose: str, nonce: str) -> str:
        return self._sign(f"timpbills-bio-v1|{purpose}|{nonce}|{_user_id}|{self.device_id}")

    def sign_login(self, nonce: str, key_id: str | None = None) -> str:
        return self._sign(f"timpbills-bio-v2|login|{nonce}|{key_id or self.key_id}|{self.device_id}")


class Session:
    access = ""
    refresh = ""

    def set(self, tokens: dict) -> None:
        self.access, self.refresh = tokens["access_token"], tokens["refresh_token"]


S = Session()


def password_login(name: str | None = None) -> httpx.Response:
    global _user_id
    reset_limiter()  # /auth/login allows 5 per minute per IP
    body = {"phone": PHONE, "password": PASSWORD}
    r = call(name, "POST", "/auth/login", body=body) if name else httpx.post(
        f"{BASE}/auth/login", json=body, timeout=20)
    r.raise_for_status()
    S.set(r.json()["data"]["tokens"])
    if not _user_id:
        _user_id = httpx.get(f"{BASE}/auth/me", headers={"Authorization": f"Bearer {S.access}"},
                             timeout=20).json()["data"]["user_id"]
    return r


def enroll(phone: Phone, tag: str, *, expect_ok=True) -> httpx.Response:
    n = call(f"{tag}-challenge-enroll", "POST", "/auth/biometric/challenge",
             body={"purpose": "enroll", "device_id": phone.device_id}, token=S.access).json()["data"]["nonce"]
    r = call(f"{tag}-enroll", "POST", "/auth/biometric/enroll", token=S.access, body={
        "device_id": phone.device_id, "public_key": phone.public_key_b64, "platform": "ios",
        "biometric_type": "face_id", "pin": PIN, "nonce": n, "signature": phone.sign_v1("enroll", n)})
    if expect_ok:
        phone.key_id = r.json()["data"]["key_id"]
    return r


def login_challenge(name, key_id, device_id) -> httpx.Response:
    return call(name, "POST", "/auth/biometric/login/challenge",
                body={"key_id": key_id, "device_id": device_id})


def bio_login(name, phone: Phone, nonce: str, *, signature: str | None = None, key_id=None,
              biometric_type="face_id") -> httpx.Response:
    r = call(name, "POST", "/auth/biometric/login", body={
        "key_id": key_id or phone.key_id, "device_id": phone.device_id, "nonce": nonce,
        "signature": signature or phone.sign_login(nonce, key_id), "biometric_type": biometric_type})
    return r


def nonce_of(r: httpx.Response) -> str:
    return r.json()["data"]["nonce"]


def full_login(name_prefix: str, phone: Phone, *, set_session=True) -> httpx.Response:
    c = login_challenge(f"{name_prefix}-challenge", phone.key_id, phone.device_id)
    r = bio_login(f"{name_prefix}", phone, nonce_of(c))
    if set_session and r.status_code == 200 and r.json()["data"].get("tokens"):
        S.set(r.json()["data"]["tokens"])
    return r


def pay_verify(name_prefix: str, phone: Phone) -> httpx.Response:
    n = call(f"{name_prefix}-challenge-pay", "POST", "/auth/biometric/challenge",
             body={"purpose": "pay", "device_id": phone.device_id}, token=S.access).json()["data"]["nonce"]
    return call(f"{name_prefix}-verify", "POST", "/auth/biometric/verify", token=S.access,
                body={"device_id": phone.device_id, "nonce": n, "signature": phone.sign_v1("pay", n)})


def fund(name: str, pin_token: str) -> httpx.Response:
    global _idem
    _idem += 1
    headers = {"Authorization": f"Bearer {S.access}", "X-Pin-Token": pin_token,
               "Idempotency-Key": f"00000000-0000-4000-8000-9{_idem:011d}",
               "Content-Type": "application/json"}
    body = {"amount": "5000.00"}
    resp = httpx.post(f"{BASE}/wallet/fund", headers=headers, json=body, timeout=20)
    return record(name, "POST", "/wallet/fund", {**headers, "X-Pin-Token": "<pin_token>"}, body, resp)


_idem = 0


def me(name: str) -> httpx.Response:
    return call(name, "GET", "/auth/me", token=S.access)


# ------------------------------------------------------------------------ main
def pin_block_session() -> None:
    """Two sessions of one user: the first-payment PIN block belongs to the
    biometric sign-in session (its ``bsid`` claim), not to the user.

    Run alone with ``CAPTURE_ONLY=pin-block-session``: keeps the existing
    captures and appends files numbered from 105.
    """
    global _counter, _user_id
    _counter = 104
    a = Phone(DEVICE_A)
    _device_placeholder(DEVICE_A)
    start_server()
    _user_id = ""
    reset_dev_user()
    password_login()
    reset_dev_user()
    password_login()
    enroll(a, "pbs-enroll")
    # Session A: signed in with the face. Its tokens carry the bsid.
    full_login("pbs-a-login", a)
    a_access, a_refresh = S.access, S.refresh
    # Session B: the same user signed in with the password on another device.
    password_login("pbs-b-password-login")
    b_pin = call("pbs-b-pin-verify", "POST", "/auth/pin/verify", token=S.access, body={"pin": PIN})
    b_pin_token = b_pin.json()["data"]["pin_token"]
    # The PIN typed in session B does not unblock session A.
    S.access, S.refresh = a_access, a_refresh
    pay_verify("error-pbs-a-pay-after-pin-in-session-b", a)
    how("The pin_token was minted in session B by /auth/pin/verify; the bearer is session A's access token.")
    fund("error-pbs-a-fund-with-session-b-pin-token-403", b_pin_token)
    how("")
    # Rotation keeps the session identity: still blocked after /auth/refresh.
    rr = call("pbs-a-refresh", "POST", "/auth/refresh", body={"refresh_token": S.refresh})
    S.set(rr.json()["data"])
    pay_verify("error-pbs-a-pay-after-refresh-still-blocked", a)
    # The PIN typed in session A clears A's block.
    a_pin = call("pbs-a-pin-verify", "POST", "/auth/pin/verify", token=S.access, body={"pin": PIN})
    pay_verify("pbs-a-pay-after-pin-in-session-a", a)
    how("Fake payment provider (FORCE_FAKE_PROVIDERS=true); the authorization_url is not a real checkout.")
    fund("pbs-a-fund-after-pin-in-session-a-200", a_pin.json()["data"]["pin_token"])
    how("")
    stop_server()
    reset_dev_user()


def known_gaps() -> None:
    """2026-12-02 known-gap fixes, live.

    Run alone with ``CAPTURE_ONLY=known-gaps``: keeps the existing captures and
    appends files numbered from 121. (1) A biometric session is blocked with no
    Redis key at all (fail closed), and enrolling with the PIN in that session
    lifts its own block. (2) A password sign in straight after a "This was not
    me" revoke is valid (no wait).
    """
    global _counter, _user_id
    from app.core.security import create_bio_not_me_token

    _counter = 120
    a = Phone(DEVICE_A)
    _device_placeholder(DEVICE_A)
    start_server()
    _user_id = ""
    reset_dev_user()
    password_login()
    enroll(a, "kg-enroll")
    full_login("kg-a-login", a)
    pay_verify("error-kg-a-pay-before-pin-403", a)
    # Re-enrol in the same session: the PIN typed here lifts this session's block.
    enroll(a, "kg-a-reenroll-with-pin")
    pay_verify("kg-a-pay-after-enroll-200", a)
    # Not-me revoke, then a password sign in with no wait.
    how("Token minted in the script with create_bio_not_me_token (the real one only exists inside the "
        "email, which goes to a fake provider); the endpoint call itself is real HTTP.")
    call("kg-notme-success", "POST", "/auth/biometric/not-me",
         body={"token": create_bio_not_me_token(user_id=_user_id)})
    how("Sent immediately after the not-me call, no sleep: usually the same wall-clock second.")
    password_login("kg-password-login-right-after-notme")
    me("kg-me-right-after-notme-200")
    how("")
    stop_server()
    reset_dev_user()


def main() -> None:
    global _user_id
    if os.environ.get("CAPTURE_ONLY") == "pin-block-session":
        pin_block_session()
        return
    if os.environ.get("CAPTURE_ONLY") == "known-gaps":
        known_gaps()
        return
    for old in OUT.glob("*.json") if OUT.exists() else []:
        old.unlink()
    a, b = Phone(DEVICE_A), Phone(DEVICE_B)
    _device_placeholder(DEVICE_A), _device_placeholder(DEVICE_B)

    # Resolve the seeded user id first (needed for v1 signing and redaction).
    start_server()
    _user_id = ""
    reset_dev_user()
    password_login()
    reset_dev_user()

    # ---- Group 1: happy path -------------------------------------------------
    start_server()
    password_login("password-login-for-comparison")
    me("me-before-enroll")
    enroll(a, "01")
    call("status-this-device", "GET", f"/auth/biometric?device_id={a.device_id}", token=S.access)
    call("status-other-device", "GET", f"/auth/biometric?device_id={b.device_id}", token=S.access)
    me("me-after-enroll")
    # A money-ops PIN token minted BEFORE the biometric sign in (used below).
    old_pin_token = call("pin-verify-before-logout", "POST", "/auth/pin/verify",
                         token=S.access, body={"pin": PIN}).json()["data"]["pin_token"]
    # Warm path for comparison: /unlock returns PinLoginResponse + key_id.
    uc = call("unlock-challenge", "POST", "/auth/biometric/unlock/challenge",
              body={"device_id": a.device_id, "refresh_token": S.refresh})
    ur = call("unlock-success", "POST", "/auth/biometric/unlock", body={
        "refresh_token": S.refresh, "device_id": a.device_id, "nonce": nonce_of(uc),
        "signature": a.sign_v1("unlock", nonce_of(uc))})
    S.set(ur.json()["data"]["tokens"])

    # The session ends: sign out, then sign in with the key alone.
    call("logout", "POST", "/auth/logout", token=S.access, body={"refresh_token": S.refresh})
    r = full_login("login-after-logout", a)  # login challenge + login 200
    call("me-after-biometric-login", "GET", "/auth/me", token=S.access)
    first_access = S.access

    # First payment after a biometric sign in needs the PIN.
    pay_verify("pay-before-pin", a)
    # Server side enforcement: a PIN token minted before the sign in is refused on money routes.
    how("The pin_token was minted by /auth/pin/verify before the biometric sign in (pin-verify-before-logout).")
    fund("error-fund-old-pin-token-403-pin-required", old_pin_token)
    how("")
    new_pin = call("pin-verify", "POST", "/auth/pin/verify", token=S.access, body={"pin": PIN})
    how("Fake payment provider (FORCE_FAKE_PROVIDERS=true); the authorization_url is not a real checkout.")
    fund("fund-after-pin-verify-200", new_pin.json()["data"]["pin_token"])
    how("")
    pay_verify("pay-after-pin", a)

    # Sign out and in again: the key survives.
    call("logout-second", "POST", "/auth/logout", token=S.access, body={"refresh_token": S.refresh})
    call("me-after-second-logout-access-token-dead", "GET", "/auth/me", token=first_access)
    full_login("login-after-second-logout", a)

    # ---- Group 2: error rows -------------------------------------------------
    start_server(); reset_limiter()
    stale_key_id = a.key_id
    login_challenge("error-challenge-unknown-key-id", "00000000-0000-4000-8000-000000000000", a.device_id)
    login_challenge("error-challenge-device-mismatch", a.key_id, b.device_id)
    call("error-challenge-422-key-id-not-uuid", "POST", "/auth/biometric/login/challenge",
         body={"key_id": "not-a-uuid", "device_id": a.device_id})
    call("error-challenge-422-device-id-short", "POST", "/auth/biometric/login/challenge",
         body={"key_id": a.key_id, "device_id": "short"})
    call("error-login-422-missing-signature", "POST", "/auth/biometric/login",
         body={"key_id": a.key_id, "device_id": a.device_id, "nonce": "x", "biometric_type": "face_id"})
    # 410: a nonce can be used once.
    c = login_challenge("login-challenge-for-reuse", a.key_id, a.device_id)
    n = nonce_of(c)
    bio_login("login-first-use-of-nonce", a, n)
    bio_login("error-login-nonce-reused-410", a, n)
    # 410: a nonce nobody issued.
    bio_login("error-login-nonce-unknown-410", a, "not-a-real-nonce-xxxxxxxxxxxxxxxxxxxxxxxx")
    # 410: a pay (v1) nonce cannot be used for login.
    password_login()
    pn = call("pay-challenge-for-wrong-purpose", "POST", "/auth/biometric/challenge",
              body={"purpose": "pay", "device_id": a.device_id}, token=S.access).json()["data"]["nonce"]
    bio_login("error-login-with-pay-nonce-410", a, pn, signature=a.sign_v1("pay", pn))
    # 401: signature from another key.
    c = login_challenge("login-challenge-for-bad-signature", a.key_id, a.device_id)
    n = nonce_of(c)
    bio_login("error-login-invalid-signature-401", a, n, signature=b.sign_login(n, a.key_id))
    # 401: the v1 unlock-style message is not a valid login signature.
    c = login_challenge("login-challenge-for-v1-signature", a.key_id, a.device_id)
    n = nonce_of(c)
    bio_login("error-login-v1-signature-401", a, n, signature=a.sign_v1("unlock", n))
    # Signed key_id must be exactly as returned (uppercase breaks the signature).
    c = login_challenge("login-challenge-for-uppercase-key-id", a.key_id, a.device_id)
    n = nonce_of(c)
    bio_login("error-login-signed-uppercase-key-id-401", a, n, signature=a.sign_login(n, a.key_id.upper()))
    # Bad signatures never touch the PIN counter (PIN still works).
    call("pin-verify-after-bad-signatures", "POST", "/auth/pin/verify", token=S.access, body={"pin": PIN})

    # 423 BIOMETRIC_PAUSED: five real bad signatures (we already made 3 above).
    _R.delete(f"bio_login_fail:{a.key_id}")
    reset_limiter()
    how("Five real bad signatures; the limiter buckets were cleared halfway because "
        "challenge + login share a 10 per minute bucket.")
    for i in range(1, 5):
        c = login_challenge(f"pause-challenge-{i}", a.key_id, a.device_id)
        n = nonce_of(c)
        bio_login(f"pause-bad-signature-{i}", a, n, signature=b.sign_login(n, a.key_id))
    reset_limiter()
    c = login_challenge("pause-challenge-5", a.key_id, a.device_id)
    n = nonce_of(c)
    bio_login("pause-bad-signature-5", a, n, signature=b.sign_login(n, a.key_id))
    how("")
    login_challenge("error-challenge-paused-423", a.key_id, a.device_id)
    # A challenge issued before the pause cannot be used either.
    how("Pause key set directly in Redis, then a challenge cannot be minted; "
        "a login with a nonce minted earlier still gets 423.")
    _R.delete(f"bio_login_paused:{a.key_id}")
    c = login_challenge("login-challenge-before-pause", a.key_id, a.device_id)
    _R.set(f"bio_login_paused:{a.key_id}", "1", ex=1800)
    bio_login("error-login-paused-423", a, nonce_of(c))
    how("")
    _R.delete(f"bio_login_paused:{a.key_id}", f"bio_login_fail:{a.key_id}")
    reset_limiter()

    # 423 PIN_LOCKED: five real wrong PINs.
    how("Five real wrong PINs on /auth/pin/verify lock the PIN; cleared afterwards in Redis.")
    for i in range(1, 6):
        call(f"pin-locked-wrong-pin-{i}", "POST", "/auth/pin/verify", token=S.access, body={"pin": "9999"})
    how("")
    login_challenge("error-challenge-pin-locked-423", a.key_id, a.device_id)
    _R.delete(f"pin_attempts:{_user_id}", f"pin_locked:{_user_id}")
    reset_limiter()

    # 403 ACCOUNT_DISABLED.
    how("users.is_active set to false in Postgres, restored afterwards.")
    _user_update(is_active=False)
    login_challenge("error-challenge-account-disabled-403", a.key_id, a.device_id)
    _user_update(is_active=True)
    how("")

    # Gate routing: email unverified. Same gates as /auth/login.
    how("users.email_verified set to false in Postgres, restored afterwards. The email OTP goes to a fake provider.")
    _user_update(email_verified=False)
    c = login_challenge("gate-challenge-email-unverified", a.key_id, a.device_id)
    bio_login("gate-login-email-unverified-routed", a, nonce_of(c))
    call("gate-password-login-email-unverified-for-comparison", "POST", "/auth/login",
         body={"phone": PHONE, "password": PASSWORD})
    _user_update(email_verified=True)
    how("")
    reset_limiter()

    # 30 day inactivity: backdated row.
    how("biometric_keys.enrolled_at set to 31 days ago and last_used_at/last_login_at cleared in Postgres; "
        "the 30 day timer itself was not waited out.")
    backdate_key(days=31)
    login_challenge("error-challenge-inactive-30-days-404", a.key_id, a.device_id)
    how("")
    login_challenge("error-challenge-after-inactive-expiry-row-gone-404", a.key_id, a.device_id)

    # 429: 11th request in a minute for a verified pair.
    password_login()
    enroll(a, "02")
    reset_limiter()
    global _auto_reset
    _auto_reset = False
    for i in range(10):
        httpx.post(f"{BASE}/auth/biometric/login/challenge", timeout=20,
                   json={"key_id": a.key_id, "device_id": a.device_id})
    login_challenge("error-challenge-rate-limited-429", a.key_id, a.device_id)
    _auto_reset = True
    reset_limiter()

    # Re-enrol replaces the key: old key_id is dead, new one works.
    old_key_id = a.key_id
    enroll(a, "03")
    assert a.key_id != old_key_id
    login_challenge("error-challenge-old-key-id-after-reenroll-404", old_key_id, a.device_id)
    # The old phone (device A) vs a second phone enrolling: device B takes over.
    enroll(b, "04")
    login_challenge("error-challenge-first-phone-after-second-phone-enrolled-404", a.key_id, a.device_id)
    c = login_challenge("login-challenge-second-phone", b.key_id, b.device_id)
    full = bio_login("login-second-phone", b, nonce_of(c))
    S.set(full.json()["data"]["tokens"])
    reset_limiter()

    # ---- Group 3: "This was not me" -----------------------------------------
    start_server(); reset_limiter()
    from app.core.config import settings
    from app.core.security import create_bio_not_me_token
    from jose import jwt as jose_jwt

    # A fresh biometric session with a known access token.
    c = login_challenge("notme-login-challenge", b.key_id, b.device_id)
    r = bio_login("notme-login", b, nonce_of(c))
    S.set(r.json()["data"]["tokens"])
    victim_access = S.access
    me("notme-me-before")
    good = create_bio_not_me_token(user_id=_user_id)
    expired = create_bio_not_me_token(user_id=_user_id, expires_in=timedelta(seconds=-60))
    wrong_scope = jose_jwt.encode({"sub": _user_id, "scope": "other", "jti": "x",
                                   "exp": datetime.now(UTC) + timedelta(days=7)},
                                  settings.SECRET_KEY, algorithm="HS256")
    call("error-notme-garbage-token-410", "POST", "/auth/biometric/not-me", body={"token": "not-a-token"})
    how("Token crafted in the script with the server secret and an expiry in the past; the endpoint call is real HTTP.")
    call("error-notme-expired-token-410", "POST", "/auth/biometric/not-me", body={"token": expired})
    how("Token crafted in the script with the server secret and scope 'other'; the endpoint call is real HTTP.")
    call("error-notme-wrong-scope-token-410", "POST", "/auth/biometric/not-me", body={"token": wrong_scope})
    how("")
    call("error-notme-empty-token-422", "POST", "/auth/biometric/not-me", body={"token": ""})
    how("Token minted in the script with create_bio_not_me_token (the real one only exists inside the "
        "email, which goes to a fake provider); the endpoint call itself is real HTTP.")
    call("notme-success", "POST", "/auth/biometric/not-me", body={"token": good})
    call("error-notme-reuse-410", "POST", "/auth/biometric/not-me", body={"token": good})
    how("")
    call("error-notme-me-old-access-token-401", "GET", "/auth/me", token=victim_access)
    call("error-notme-refresh-old-refresh-token-401", "POST", "/auth/refresh",
         body={"refresh_token": S.refresh})
    login_challenge("error-notme-challenge-key-deleted-404", b.key_id, b.device_id)
    # Password sign in still works after not-me (the link does not lock the password).
    # Tokens carry iat_ms and the revocation compare is millisecond-exact, so a sign in
    # straight after the revoke is valid: no wait needed.
    password_login("notme-password-login-still-works")
    me("notme-me-after-password-login-biometric-off")

    # ---- Group 4: kill switches ----------------------------------------------
    start_server(); reset_limiter()
    enroll(a, "05")
    start_server({"AUTH_BIOMETRIC_LOGIN_ENABLED": "false"})
    me("loginflag-off-me")
    login_challenge("error-challenge-login-flag-off-503", a.key_id, a.device_id)
    bio_login("error-login-login-flag-off-503", a, "x" * 43)
    # Flag off: sign out still deletes the key (spec 8).
    call("loginflag-off-logout", "POST", "/auth/logout", token=S.access, body={"refresh_token": S.refresh})
    password_login()
    call("loginflag-off-status-after-logout", "GET", f"/auth/biometric?device_id={a.device_id}", token=S.access)

    start_server({"AUTH_BIOMETRIC_ENABLED": "false"})
    me("biometric-off-me")
    login_challenge("error-challenge-biometric-off-503", a.key_id, a.device_id)
    bio_login("error-login-biometric-off-503", a, "x" * 43)
    # The not-me kill path is deliberately not behind the flags (token unused here: expect 410).
    call("biometric-off-notme-still-reachable", "POST", "/auth/biometric/not-me", body={"token": "not-a-token"})

    stop_server()
    reset_dev_user()


if __name__ == "__main__":
    try:
        main()
    finally:
        stop_server()
