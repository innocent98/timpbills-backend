"""One-off: put the BVN name (and gender) on existing verified profiles (UI gap 19).

Users verified before the identity lock kept the name they typed. This sets it
to the BVN legal name, per the decision in docs/sop/2026-12-09-identity-lock.md:

  name_matches          left alone
  name_same_words       full_name set to the BVN name, silently
  name_differs          full_name set to the BVN name, plus one inbox row
                        ("Your profile name now matches your BVN")
  no_bvn_name_stored    left alone: nothing to copy from
  gender_differs        gender set to the BVN gender (in the same transaction
                        as the name, when both change)

Verified = kyc tier 2 or above; anonymised users are skipped. Dry run by
default: counts what --apply would write and writes nothing.

    poetry run python scripts/backfill_identity_name.py            # dry run
    poetry run python scripts/backfill_identity_name.py --apply    # writes

One transaction per user, re-checked under a row lock, so a rerun (or a user
fixed in between) is a no-op. Prints counts only: no names, ids, BVNs or phones.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.report_identity_name_mismatch import classify  # noqa: E402

INBOX_EVENT = "profile_name_updated"
INBOX_TITLE = "Profile updated"
INBOX_BODY = "Your profile name now matches your BVN"

KEYS = (
    "verified_users",
    "name_matches",
    "name_same_words",
    "name_differs",
    "no_bvn_name_stored",
    "gender_differs",
    "names_set",
    "genders_set",
    "inbox_sent",
    "failed",
)


def _target(user, acct) -> tuple[str, str | None, str | None]:
    """(bucket, name to write or None, gender to write or None) for one user."""
    from app.services.identity_lock import legal_name_from_parts

    first, middle, last = (
        (acct.first_name, acct.middle_name, acct.last_name) if acct else (None, None, None)
    )
    bucket = classify(user.full_name, first, middle, last)
    name = (
        legal_name_from_parts(first, middle, last)
        if bucket in ("name_same_words", "name_differs")
        else None
    )
    bvn_gender = (acct.gender or "").strip().lower() if acct else ""
    gender = bvn_gender if bvn_gender and (user.gender or "").lower() != bvn_gender else None
    return bucket, name, gender


def _verified_query(db):
    from app.db.models.user import KycLevel, User

    verified = [lvl for lvl in KycLevel if lvl.numeric >= KycLevel.tier_2.numeric]
    return db.query(User).filter(User.kyc_level.in_(verified), User.anonymized_at.is_(None))


def _fix_one(db, user_id) -> tuple[bool, bool, bool]:
    """Fix one user in its own transaction. Returns (name set, gender set, inbox sent)."""
    from app.services.inbox_service import InboxService

    user = _verified_query(db).filter_by(id=user_id).with_for_update().one_or_none()
    if user is None:  # anonymised or downgraded since the scan
        db.rollback()
        return False, False, False
    bucket, name, gender = _target(user, user.anchor_account)
    if name:
        user.full_name = name
    if gender:
        user.gender = gender
    notify = bucket == "name_differs" and bool(name)
    if notify:
        # record() commits: the profile change and the inbox row land together.
        InboxService(db).record(
            user_id=user.id, event=INBOX_EVENT, title=INBOX_TITLE, body=INBOX_BODY, reference=None
        )
    else:
        db.commit()
    return bool(name), bool(gender), notify


def run(db, *, apply: bool) -> Counter:
    out: Counter = Counter()
    todo = []
    for user in _verified_query(db).yield_per(500):
        bucket, name, gender = _target(user, user.anchor_account)
        out["verified_users"] += 1
        out[bucket] += 1
        out["gender_differs"] += bool(gender)
        if name or gender:
            todo.append(user.id)
            if not apply:
                out["names_set"] += bool(name)
                out["genders_set"] += bool(gender)
                out["inbox_sent"] += bucket == "name_differs"
    db.rollback()  # end the read; each fix below is its own transaction
    if not apply:
        return out
    for user_id in todo:
        try:
            name_set, gender_set, sent = _fix_one(db, user_id)
        except Exception:  # noqa: BLE001  counted, never printed (may carry PII)
            db.rollback()
            out["failed"] += 1
            continue
        out["names_set"] += name_set
        out["genders_set"] += gender_set
        out["inbox_sent"] += sent
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="write the changes")
    args = parser.parse_args(argv)

    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        c = run(db, apply=args.apply)
    finally:
        db.close()
    print("mode: apply" if args.apply else "mode: dry run (nothing written)")
    for key in KEYS:
        print(f"{key}: {c.get(key, 0)}")
    return 1 if c.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
