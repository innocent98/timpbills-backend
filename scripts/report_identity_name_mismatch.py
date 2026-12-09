"""Counts only: how existing BVN-verified users' profile name and gender compare
with their stored BVN identity (UI gap 19). Prints NO names, ids or other PII.

Read only. Run where the database is (staging or production):

    poetry run python scripts/report_identity_name_mismatch.py

Buckets (verified = kyc tier 2 or above, not anonymised):
  name_matches          profile name equals the BVN name (case and spacing ignored)
  name_same_words       same words, different order or case (e.g. surname first)
  name_differs          different words: a nickname, a typo, or another person
  no_bvn_name_stored    verified outside the Anchor rollout gate: nothing to compare
  gender_differs        a BVN gender is stored and the profile gender is different
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _words(raw: str | None) -> list[str]:
    return (raw or "").lower().split()


def classify(full_name: str | None, first, middle, last) -> str:
    bvn = _words(" ".join(p for p in (first, middle, last) if p))
    if not bvn:
        return "no_bvn_name_stored"
    mine = _words(full_name)
    if mine == bvn:
        return "name_matches"
    if sorted(mine) == sorted(bvn):
        return "name_same_words"
    return "name_differs"


def counts(db) -> Counter:
    from app.db.models.anchor_account import AnchorAccount
    from app.db.models.user import KycLevel, User

    verified = [lvl for lvl in KycLevel if lvl.numeric >= KycLevel.tier_2.numeric]
    rows = (
        db.query(
            User.full_name,
            User.gender,
            AnchorAccount.first_name,
            AnchorAccount.middle_name,
            AnchorAccount.last_name,
            AnchorAccount.gender,
        )
        .outerjoin(AnchorAccount, AnchorAccount.user_id == User.id)
        .filter(User.kyc_level.in_(verified), User.anonymized_at.is_(None))
        .yield_per(1000)
    )
    out: Counter = Counter()
    for full_name, gender, first, middle, last, bvn_gender in rows:
        out["verified_users"] += 1
        out[classify(full_name, first, middle, last)] += 1
        if bvn_gender and (gender or "").lower() != bvn_gender.lower():
            out["gender_differs"] += 1
    return out


KEYS = (
    "verified_users",
    "name_matches",
    "name_same_words",
    "name_differs",
    "no_bvn_name_stored",
    "gender_differs",
)


def main() -> int:
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        c = counts(db)
    finally:
        db.close()
    for key in KEYS:
        print(f"{key}: {c.get(key, 0)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
