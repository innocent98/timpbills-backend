"""Sanctions and PEP screening of a business and its directors and owners
(business plan 4.3 and 4.7, Task B6).

Each officer and the business's own name go through AML Task 10's
``ScreeningService`` (the provider and the watch list) when an officer is added
or changed, at submit, when the name changes and at every periodic review. A
match stores a ``screening_results`` row, raises R13 on the owner (the case is
about the business, and cases are kept on a person) and leaves the officer at
``possible_match``, which blocks submit and approval until compliance decides.

Entries compliance already decided on (a false positive, or a PEP it accepted)
are not raised again for the same person, matched by BVN blind index so a
remove and add does not reopen them. A decision holds only for the name and
birth date it was made on (kept on each match as a hash), and a
confirmed sanctions match is never skipped.

Nothing here reaches the customer (tipping off).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models._enums import OfficerScreening
from app.db.models.business import Business
from app.db.models.business_officer import BusinessOfficer
from app.db.models.screening_result import ScreeningResult
from app.services.aml.screening import ScreeningService, normalize_name

OFFICER_SUBJECT = "business_officer"
BUSINESS_SUBJECT = "business"
BUSINESS_SUBJECTS = (OFFICER_SUBJECT, BUSINESS_SUBJECT)
CONTEXT = "business"

# Decision stored on the rows a compliance answer closes.
FALSE_POSITIVE = "false_positive"
CONFIRMED = "confirmed"
PEP_MARK = "accepted_pep"


def officer_name(o: BusinessOfficer) -> str:
    return " ".join(p for p in (o.first_name, o.middle_name, o.last_name) if p)


def _live_officers(db: Session, business_id: UUID) -> list[BusinessOfficer]:
    return (
        db.query(BusinessOfficer)
        .filter(BusinessOfficer.business_id == business_id, BusinessOfficer.removed_at.is_(None))
        .order_by(BusinessOfficer.created_at)
        .all()
    )


def _siblings(db: Session, officer: BusinessOfficer) -> list[BusinessOfficer]:
    """Every officer row of this business for the same person (removed too)."""
    return (
        db.query(BusinessOfficer)
        .filter(
            BusinessOfficer.business_id == officer.business_id,
            BusinessOfficer.bvn_bidx == officer.bvn_bidx,
        )
        .all()
    )


def _sibling_ids(db: Session, officer: BusinessOfficer) -> list[str]:
    return [str(o.id) for o in _siblings(db, officer)]


def _subject_key(name: str, dob: date | None = None) -> str:
    """Who was screened: a hash of the normalised name and birth date (both
    are plain columns already, so it needs no key)."""
    text = f"{normalize_name(name) or ''}|{dob.isoformat() if dob else ''}"
    return hashlib.sha256(text.encode()).hexdigest()


def results_for(db: Session, subject_type: str, subject_ids: list[str]) -> list[ScreeningResult]:
    return (
        db.query(ScreeningResult)
        .filter(
            ScreeningResult.subject_type == subject_type,
            ScreeningResult.subject_id.in_(subject_ids),
        )
        .order_by(ScreeningResult.checked_at.desc())
        .all()
    )


def _key(match: dict) -> str:
    return (
        f"{match.get('source')}|{match.get('kind')}|{match.get('entry_id') or match.get('display')}"
    )


def _decided(rows: list[ScreeningResult], subject_key: str) -> frozenset[str]:
    """Entries not to raise again for this exact subject: false positives, and
    matches compliance accepted as politically exposed (marked on the match;
    a ``confirmed`` row without that mark is a sanctions decision)."""
    return frozenset(
        _key(m)
        for r in rows
        for m in r.matches or []
        if m.get("subject_key") == subject_key
        and (r.resolution == FALSE_POSITIVE or (r.resolution == CONFIRMED and m.get(PEP_MARK)))
    )


def screen_officer(
    db: Session,
    b: Business,
    officer: BusinessOfficer,
    *,
    actor_id: UUID | None = None,
    now: datetime | None = None,
) -> ScreeningResult:
    """Screen one officer and move their status. Flushes, does not commit."""
    siblings = _siblings(db, officer)
    rows = results_for(db, OFFICER_SUBJECT, [str(o.id) for o in siblings])
    subject_key = _subject_key(officer_name(officer), officer.date_of_birth)
    result = ScreeningService.screen_subject(
        db,
        subject_type=OFFICER_SUBJECT,
        subject_id=str(officer.id),
        context=CONTEXT,
        name=officer_name(officer),
        dob=officer.date_of_birth,
        ids={"phone": officer.phone} if officer.phone else None,
        user_id=b.owner_user_id,
        actor_id=actor_id,
        ignore=_decided(rows, subject_key),
        alert_context={"business_id": str(b.id), "officer_id": str(officer.id)},
        match_extra={"subject_key": subject_key},
        now=now,
    )
    if result.outcome == "match":
        if officer.screening != OfficerScreening.confirmed_match.value:
            officer.screening = OfficerScreening.possible_match.value
    elif result.outcome == "clear" and officer.screening == OfficerScreening.not_run.value:
        officer.screening = OfficerScreening.clear.value
    db.flush()
    return result


def screen_business_name(
    db: Session, b: Business, *, actor_id: UUID | None = None, now: datetime | None = None
) -> ScreeningResult:
    """Screen the registered name. Flushes, does not commit."""
    rows = results_for(db, BUSINESS_SUBJECT, [str(b.id)])
    subject_key = _subject_key(b.legal_name)
    return ScreeningService.screen_subject(
        db,
        subject_type=BUSINESS_SUBJECT,
        subject_id=str(b.id),
        context=CONTEXT,
        name=b.legal_name,
        user_id=b.owner_user_id,
        actor_id=actor_id,
        ignore=_decided(rows, subject_key),
        alert_context={"business_id": str(b.id)},
        match_extra={"subject_key": subject_key},
        now=now,
    )


def screen_all(
    db: Session, b: Business, *, actor_id: UUID | None = None, now: datetime | None = None
) -> None:
    """Every live officer and the name. Flushes, does not commit."""
    now = now or datetime.now(UTC)
    for officer in _live_officers(db, b.id):
        screen_officer(db, b, officer, actor_id=actor_id, now=now)
    screen_business_name(db, b, actor_id=actor_id, now=now)


def screen_missing(db: Session, b: Business, *, actor_id: UUID | None = None) -> None:
    """Screen whoever has never had a successful check (officers added before
    screening existed, or a check that failed). Flushes, does not commit."""
    for officer in _live_officers(db, b.id):
        if officer.screening == OfficerScreening.not_run.value:
            screen_officer(db, b, officer, actor_id=actor_id)
    if business_name_status(db, b.id) == OfficerScreening.not_run.value:
        screen_business_name(db, b, actor_id=actor_id)


def business_name_status(db: Session, business_id: UUID) -> str:
    """``not_run``, ``clear``, ``possible_match`` or ``confirmed_match`` for the
    registered name, read from its screening rows."""
    rows = results_for(db, BUSINESS_SUBJECT, [str(business_id)])
    if not rows:
        return OfficerScreening.not_run.value
    if any(r.resolution == CONFIRMED for r in rows):
        return OfficerScreening.confirmed_match.value
    if any(r.resolution == "open" for r in rows):
        return OfficerScreening.possible_match.value
    if rows[0].outcome == "error":
        return OfficerScreening.not_run.value
    return OfficerScreening.clear.value


def resolve_rows(
    db: Session,
    *,
    subject_type: str,
    subject_ids: list[str],
    resolution: str,
    admin_id: UUID,
    note: str,
    pep: bool = False,
    now: datetime | None = None,
) -> list[ScreeningResult]:
    """Close the open rows with a compliance decision; returns them. ``pep``
    marks each match as accepted as politically exposed."""
    now = now or datetime.now(UTC)
    rows = [r for r in results_for(db, subject_type, subject_ids) if r.resolution == "open"]
    for r in rows:
        r.resolution = resolution
        r.resolved_by = admin_id
        r.resolved_at = now
        r.resolution_note = note
        if pep:
            r.matches = [{**m, PEP_MARK: True} for m in r.matches or []]
    db.flush()
    return rows


def officer_subject_ids(db: Session, officer: BusinessOfficer) -> list[str]:
    return _sibling_ids(db, officer)
