"""The gap 19 report counts buckets and never prints identity data."""

import uuid

from app.db.models.anchor_account import AnchorAccount, AnchorAccountStatus
from app.db.models.user import KycLevel, User
from scripts import report_identity_name_mismatch as rep


def _u(db, n, *, full_name, kyc=KycLevel.tier_2, names=None, gender=None, bvn_gender=None):
    u = User(
        id=uuid.uuid4(),
        email=f"rep{n}@x.co",
        phone=f"+23480200{n:05d}",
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
                account_number=f"72{n:08d}",
                first_name=first,
                middle_name=middle,
                last_name=last,
                gender=bvn_gender,
            )
        )
    db.commit()


def test_buckets(db_session):
    _u(db_session, 1, full_name="ada obi", names=("ADA", None, "OBI"))
    _u(db_session, 2, full_name="Obi Ada", names=("Ada", None, "Obi"))
    _u(
        db_session,
        3,
        full_name="Ada O.",
        names=("Ada", None, "Obi"),
        gender="male",
        bvn_gender="Female",
    )
    _u(db_session, 4, full_name="Typed Only")
    _u(db_session, 5, full_name="Not Verified", kyc=KycLevel.tier_1, names=("X", None, "Y"))
    c = rep.counts(db_session)
    assert c["verified_users"] == 4
    assert (c["name_matches"], c["name_same_words"], c["name_differs"]) == (1, 1, 1)
    assert c["no_bvn_name_stored"] == 1
    assert c["gender_differs"] == 1


def test_output_is_counts_only(db_session, capsys, monkeypatch):
    _u(db_session, 6, full_name="Zainab Placeholder", names=("ZAINAB", None, "PLACEHOLDER"))

    monkeypatch.setattr("app.db.session.SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    rep.main()
    out = capsys.readouterr().out
    assert "zainab" not in out.lower() and "placeholder" not in out.lower()
    assert all(line.split(": ")[0] in rep.KEYS for line in out.strip().splitlines())
