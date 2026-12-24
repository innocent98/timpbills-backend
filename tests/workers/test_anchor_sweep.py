from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus as S
from app.db.models.user import User
from app.workers.tasks.anchor_tasks import sweep_anchor_accounts_impl


class _Recorder:
    def __init__(self):
        self.ids = []

    async def advance(self, user_id):
        self.ids.append(user_id)


def _row(db, status, age_s=300, **kw) -> AnchorAccount:
    u = User(
        email=f"{uuid4().hex[:8]}@t.co",
        phone=f"+234{uuid4().int % 10**10:010d}",
        full_name="Ada Obi",
        password_hash="x",
        email_verified=True,
    )
    db.add(u)
    db.commit()
    kw.setdefault("attempts", 0)
    a = AnchorAccount(user_id=u.id, status=status, **kw)
    db.add(a)
    db.commit()
    a.updated_at = datetime.now(UTC) - timedelta(seconds=age_s)
    db.commit()
    return a


async def _run(db):
    rec = _Recorder()

    @contextmanager
    def scope():
        yield db

    await sweep_anchor_accounts_impl(db, scope, lambda s: rec)
    return rec.ids


async def test_sweep_picks_stale_rows_only(db_session):
    stale = _row(db_session, S.kyc_pending, 300)
    _row(db_session, S.kyc_pending, 5)  # fresh
    _row(db_session, S.active, 300)  # terminal
    _row(db_session, S.phone_reverify, 300)  # not in list
    _row(db_session, S.awaiting_bvn, 300)
    assert await _run(db_session) == [stale.user_id]


async def test_sweep_respects_next_attempt_at(db_session):
    now = datetime.now(UTC)
    _row(db_session, S.kyc_error, 300, next_attempt_at=now + timedelta(minutes=5))
    due = _row(db_session, S.kyc_error, 300, next_attempt_at=now - timedelta(minutes=1))
    nul = _row(db_session, S.account_pending, 300)
    ids = await _run(db_session)
    assert set(ids) == {due.user_id, nul.user_id}


async def test_sweep_skips_leased_rows_and_orders_oldest_first(db_session):
    now = datetime.now(UTC)
    _row(db_session, S.number_pending, 300, lease_until=now + timedelta(seconds=60))
    newer = _row(db_session, S.customer_pending, 120)
    older = _row(db_session, S.number_pending, 900, lease_until=now - timedelta(seconds=5))
    assert await _run(db_session) == [older.user_id, newer.user_id]


async def test_sweep_limit_50(db_session):
    for _ in range(52):
        _row(db_session, S.kyc_pending, 300)
    assert len(await _run(db_session)) == 50


async def test_sweep_picks_awaiting_bvn_only_when_bvn_stored(db_session):
    lost = _row(db_session, S.awaiting_bvn, 300)
    lost_user = db_session.get(User, lost.user_id)
    lost_user.bvn_ciphertext = "k1:x"
    db_session.commit()
    _row(db_session, S.awaiting_bvn, 300)  # no BVN yet: nothing to do
    fresh = _row(db_session, S.awaiting_bvn, 5)  # inside the staleness window
    db_session.get(User, fresh.user_id).bvn_ciphertext = "k1:y"
    leased = _row(
        db_session, S.awaiting_bvn, 300, lease_until=datetime.now(UTC) + timedelta(minutes=5)
    )
    db_session.get(User, leased.user_id).bvn_ciphertext = "k1:z"
    db_session.commit()
    assert await _run(db_session) == [lost.user_id]


async def test_stuck_kyc_error_rows_do_not_starve_live_rows(db_session):
    for _ in range(50):  # older than the live row, backoff used up
        _row(db_session, S.kyc_error, 5000, attempts=5, next_attempt_at=None)
    live = _row(db_session, S.number_pending, 300)
    assert await _run(db_session) == [live.user_id]


async def test_kyc_error_with_backoff_left_is_still_swept(db_session):
    retry = _row(db_session, S.kyc_error, 300, attempts=4, next_attempt_at=None)
    assert await _run(db_session) == [retry.user_id]


async def test_deleted_and_anonymised_users_are_not_swept(db_session):
    now = datetime.now(UTC)
    for _ in range(50):
        gone = _row(db_session, S.kyc_pending, 5000)
        db_session.get(User, gone.user_id).deleted_at = now
    anon = _row(db_session, S.account_pending, 5000)
    db_session.get(User, anon.user_id).anonymized_at = now
    live = _row(db_session, S.customer_pending, 300)
    db_session.commit()
    assert await _run(db_session) == [live.user_id]


async def test_sweep_picks_phone_reverify_only_when_it_is_ours_to_resolve(db_session, monkeypatch):
    import base64

    from app.core.config import settings
    from app.core.pii_crypto import encrypt_pii

    monkeypatch.setattr(
        settings, "PII_ENCRYPTION_KEYS", "k1:" + base64.b64encode(b"\x01" * 32).decode()
    )
    monkeypatch.setattr(settings, "PII_ACTIVE_KEY_ID", "k1")
    monkeypatch.setattr(settings, "PII_BLIND_INDEX_KEY", "b" * 40)

    ours = _row(
        db_session, S.phone_reverify, 300, bvn_phone_ciphertext=encrypt_pii("08099998888")
    )  # parked by our own precheck: no Anchor reason
    _row(
        db_session,
        S.phone_reverify,
        300,
        bvn_phone_ciphertext=encrypt_pii("08099998888"),
        rejection_reason="phone does not match",
    )  # Anchor rejected it: the user has to act
    _row(db_session, S.phone_reverify, 300)  # BVN phone unknown: the user has to type it
    assert await _run(db_session) == [ours.user_id]
