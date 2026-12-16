"""The gap 19 backfill: BVN name (and gender) onto existing verified profiles.

Dry run writes nothing; --apply fixes each bucket; a rerun is a no-op; the
output is counts only.
"""

import uuid

from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.inbox_notification import InboxNotification
from app.db.models.user import KycLevel, User
from scripts import backfill_identity_name as bf


def _u(db, n, *, full_name, kyc=KycLevel.tier_2, names=None, gender=None, bvn_gender=None):
    u = User(
        id=uuid.uuid4(),
        email=f"bf{n}@x.co",
        phone=f"+23480300{n:05d}",
        full_name=full_name,
        password_hash="x",
        kyc_level=kyc,
        gender=gender,
    )
    db.add(u)
    db.flush()
    if names is not None or bvn_gender is not None:
        first, middle, last = names or (None, None, None)
        db.add(
            AnchorAccount(
                user_id=u.id,
                status=AnchorAccountStatus.active,
                account_number=f"73{n:08d}",
                first_name=first,
                middle_name=middle,
                last_name=last,
                gender=bvn_gender,
            )
        )
    db.commit()
    return u.id


def _seed(db):
    return {
        "matches": _u(db, 1, full_name="Ada Obi", names=("ADA", None, "OBI")),
        "same_words": _u(db, 2, full_name="obi ada", names=("ADA", None, "OBI")),
        "differs": _u(
            db,
            3,
            full_name="Ada O.",
            names=("ADA", "NGOZI", "OBI"),
            gender="male",
            bvn_gender="Female",
        ),
        "no_bvn": _u(db, 4, full_name="Typed Only"),
        "tier_1": _u(db, 5, full_name="Not Verified", kyc=KycLevel.tier_1, names=("X", None, "Y")),
    }


def _anonymised(db):
    uid = _u(db, 6, full_name="Gone User", names=("OTHER", None, "PERSON"))
    from datetime import UTC, datetime

    db.get(User, uid).anonymized_at = datetime.now(UTC)
    db.commit()
    return uid


def _profile(db, uid):
    db.expire_all()
    u = db.get(User, uid)
    return u.full_name, u.gender


def _inbox(db, uid):
    return db.query(InboxNotification).filter(InboxNotification.user_id == uid).all()


def test_dry_run_writes_nothing(db_session):
    ids = _seed(db_session)
    gone = _anonymised(db_session)
    before = {k: _profile(db_session, v) for k, v in {**ids, "gone": gone}.items()}

    c = bf.run(db_session, apply=False)

    assert c["verified_users"] == 4
    assert (c["name_matches"], c["name_same_words"], c["name_differs"]) == (1, 1, 1)
    assert c["no_bvn_name_stored"] == 1
    assert c["gender_differs"] == 1
    # What --apply would write.
    assert (c["names_set"], c["genders_set"], c["inbox_sent"]) == (2, 1, 1)
    after = {k: _profile(db_session, v) for k, v in {**ids, "gone": gone}.items()}
    assert after == before
    assert db_session.query(InboxNotification).count() == 0


def test_apply_fixes_each_bucket(db_session):
    ids = _seed(db_session)
    gone = _anonymised(db_session)

    c = bf.run(db_session, apply=True)

    assert (c["names_set"], c["genders_set"], c["inbox_sent"], c["failed"]) == (2, 1, 1, 0)
    # name_matches: untouched.
    assert _profile(db_session, ids["matches"]) == ("Ada Obi", None)
    # name_same_words: BVN name, silently.
    assert _profile(db_session, ids["same_words"]) == ("Ada Obi", None)
    assert _inbox(db_session, ids["same_words"]) == []
    # name_differs: BVN name and gender, plus one inbox row.
    assert _profile(db_session, ids["differs"]) == ("Ada Ngozi Obi", "female")
    [row] = _inbox(db_session, ids["differs"])
    assert row.body == bf.INBOX_BODY == "Your profile name now matches your BVN"
    assert row.event == bf.INBOX_EVENT
    assert row.read_at is None
    for text in (row.title, row.body):
        assert "—" not in text and "–" not in text and " - " not in text
    # no_bvn_name_stored, tier 1 and anonymised: untouched.
    assert _profile(db_session, ids["no_bvn"]) == ("Typed Only", None)
    assert _profile(db_session, ids["tier_1"]) == ("Not Verified", None)
    assert _profile(db_session, gone) == ("Gone User", None)
    assert _inbox(db_session, gone) == []


def test_gender_only_difference_is_fixed_without_inbox(db_session):
    uid = _u(
        db_session,
        7,
        full_name="Ada Obi",
        names=("ADA", None, "OBI"),
        gender="female",
        bvn_gender="Male",
    )

    c = bf.run(db_session, apply=True)

    assert (c["names_set"], c["genders_set"], c["inbox_sent"]) == (0, 1, 0)
    assert _profile(db_session, uid) == ("Ada Obi", "male")
    assert _inbox(db_session, uid) == []


def test_rerun_is_a_no_op(db_session):
    ids = _seed(db_session)
    bf.run(db_session, apply=True)
    first = {k: _profile(db_session, v) for k, v in ids.items()}

    c = bf.run(db_session, apply=True)

    assert (c["names_set"], c["genders_set"], c["inbox_sent"], c["failed"]) == (0, 0, 0, 0)
    assert c["name_matches"] == 3 and c["gender_differs"] == 0
    assert {k: _profile(db_session, v) for k, v in ids.items()} == first
    assert len(_inbox(db_session, ids["differs"])) == 1


def test_one_failing_user_does_not_stop_the_rest(db_session, monkeypatch):
    ids = _seed(db_session)
    real = bf._fix_one
    calls = {"n": 0}

    def flaky(db, user_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return real(db, user_id)

    monkeypatch.setattr(bf, "_fix_one", flaky)
    c = bf.run(db_session, apply=True)

    assert c["failed"] == 1
    assert c["names_set"] + c["genders_set"] >= 1
    assert db_session.get(User, ids["matches"]) is not None


def _main_out(db, capsys, monkeypatch, argv):
    monkeypatch.setattr("app.db.session.SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    code = bf.main(argv)
    return code, capsys.readouterr().out


def test_output_is_counts_only(db_session, capsys, monkeypatch):
    uid = _u(
        db_session,
        8,
        full_name="Zainab Typed",
        names=("ZAINAB", None, "PLACEHOLDER"),
    )

    for argv in ([], ["--apply"]):
        code, out = _main_out(db_session, capsys, monkeypatch, argv)
        assert code == 0
        low = out.lower()
        for secret in ("zainab", "placeholder", "typed", str(uid), "+234", "@x.co"):
            assert secret not in low
        lines = out.strip().splitlines()
        assert lines[0] in ("mode: dry run (nothing written)", "mode: apply")
        assert all(line.split(": ")[0] in bf.KEYS for line in lines[1:])
    assert _profile(db_session, uid)[0] == "Zainab Placeholder"
