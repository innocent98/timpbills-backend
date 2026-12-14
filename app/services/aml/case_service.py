"""AML case management (AML plan 4.4, Task 8).

``alert -> case -> investigate -> decision``. Every write here records a case
event (append only) and an admin audit row in the same transaction. Methods
flush and leave the commit to the caller, except ``decide`` for ``restrict``
and ``suspend``, which runs ``UserAccessService`` (it commits the case
decision together with the access change, or rolls both back).

Tipping off: nothing here is ever shown to the customer. A decision that acts
on the account uses the neutral 4.1 copy (``ACCESS_COPY``) and only when the
admin leaves ``notify`` on.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.item_keyring import ItemCryptoNotConfigured
from app.core.sealed_bytes import open_bytes, seal_bytes
from app.db.models._enums import UserAccessState
from app.db.models.admin_note import AdminNote
from app.db.models.admin_user import AdminUser
from app.db.models.aml_alert import ALERT_OPEN_STATUSES, AmlAlert
from app.db.models.aml_case import (
    ATTACHMENT_MAX_BYTES,
    CASE_DECISIONS,
    CASE_LINK_TYPES,
    CASE_OPEN_STATUSES,
    CASE_PRIORITIES,
    CASE_SOURCES,
    RETENTION_YEARS,
    AmlCase,
    AmlCaseAttachment,
    AmlCaseEvent,
    AmlCaseLink,
    attachment_seal_owner,
)
from app.db.models.screening_result import ScreeningResult
from app.db.models.transaction import Transaction
from app.db.models.transfer_report import TransferReport
from app.db.models.user import User
from app.services.admin_audit_service import AdminAuditService
from app.services.aml import risk_rating
from app.services.aml.alert_service import alert_due_at

NOTE_MAX = 4000
REASON_MIN = 10
REASON_MAX = 2000
STR_DUE_HOURS = 24
# Decisions that act on the customer raise their risk rating to high.
_RAISES_RISK = frozenset(
    {"restrict", "suspend", "close_account", "file_str", "refer_to_authorities"}
)
# Status changes a PATCH may make; ``closed`` only comes from a decision.
_PATCH_STATUSES = ("open", "investigating", "pending_decision")
_FILENAME_BAD = re.compile(r"[^A-Za-z0-9._ ()-]+")
_SNIFF = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)
_MIME_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg"}


class CaseError(Exception):
    def __init__(self, code: str, status: int, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.status, self.message, self.details = code, status, message, details or {}


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat()


def _uuid(value: Any, code: str, message: str) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        raise CaseError(code, 404, message) from None


def _clean(text: str | None, *, minimum: int, maximum: int, code: str, what: str) -> str:
    value = (text or "").strip()
    if len(value) < minimum:
        raise CaseError(code, 422, f"Write {what} of at least {minimum} characters.")
    return value[:maximum]


def sniff_mime(data: bytes) -> str | None:
    for magic, mime in _SNIFF:
        if data.startswith(magic):
            return mime
    return None


def clean_filename(name: str | None, mime: str) -> str:
    """A safe display name: no path, no control or quote characters, the
    extension of the real type."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = unicodedata.normalize("NFKC", base)
    base = _FILENAME_BAD.sub("_", base).strip(" ._") or "attachment"
    stem = base.rsplit(".", 1)[0][:120] or "attachment"
    ext = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}[mime]
    return f"{stem}.{ext}"


def _event(db: Session, case: AmlCase, kind: str, actor: AdminUser | None, **detail) -> None:
    db.add(
        AmlCaseEvent(
            case_id=case.id,
            kind=kind,
            actor_id=actor.id if actor else None,
            detail={k: v for k, v in detail.items() if v is not None},
            created_at=_now(),
        )
    )


def _audit(
    db: Session,
    actor: AdminUser,
    action: str,
    case: AmlCase,
    *,
    before: dict | None = None,
    after: dict | None = None,
    reason: str | None = None,
    approval_id: UUID | None = None,
    request: Any = None,
) -> None:
    AdminAuditService.record(
        db,
        actor=actor,
        action=action,
        target_type="aml_case",
        target_id=str(case.id),
        before=before,
        after=after,
        reason=reason,
        approval_id=approval_id,
        request=request,
    )


def _next_number(db: Session, now: datetime) -> str:
    prefix = f"AML-{now.year}-"
    # Longest number first, then highest, so "AML-2026-10000" beats "...-9999"
    # (a plain text max would stop at 9999 and every later open would clash).
    last = (
        db.query(AmlCase.case_number)
        .filter(AmlCase.case_number.like(f"{prefix}%"))
        .order_by(func.length(AmlCase.case_number).desc(), AmlCase.case_number.desc())
        .limit(1)
        .scalar()
    )
    seq = int(last.rsplit("-", 1)[1]) + 1 if last else 1
    return f"{prefix}{seq:04d}"


class CaseService:
    # ── reads ──────────────────────────────────────────────────────────────

    @staticmethod
    def get(db: Session, case_id: UUID | str, *, lock: bool = False) -> AmlCase:
        cid = _uuid(case_id, "CASE_NOT_FOUND", "Case not found")
        q = db.query(AmlCase).filter(AmlCase.id == cid)
        case = (q.with_for_update() if lock else q).first()
        if case is None:
            raise CaseError("CASE_NOT_FOUND", 404, "Case not found")
        return case

    @staticmethod
    def _open_case(db: Session, case_id: UUID | str) -> AmlCase:
        case = CaseService.get(db, case_id, lock=True)
        if case.status not in CASE_OPEN_STATUSES:
            raise CaseError("CASE_CLOSED", 409, "This case is closed.")
        return case

    # ── open ───────────────────────────────────────────────────────────────

    @staticmethod
    def open(
        db: Session,
        *,
        actor: AdminUser,
        user_id: UUID | str,
        source: str,
        alert_ids: list[UUID | str] | tuple = (),
        note: str | None = None,
        priority: str | None = None,
        request: Any = None,
    ) -> AmlCase:
        """Open a case for one customer, linking alerts (each alert belongs to
        one case only; linked alerts become ``escalated``). Flushes."""
        if source not in CASE_SOURCES:
            raise CaseError(
                "CASE_INVALID",
                422,
                "Choose a source from the list.",
                {"field": "source", "allowed": CASE_SOURCES},
            )
        if priority is not None and priority not in CASE_PRIORITIES:
            raise CaseError(
                "CASE_INVALID",
                422,
                "Choose low, medium or high.",
                {"field": "priority", "allowed": CASE_PRIORITIES},
            )
        uid = _uuid(user_id, "USER_NOT_FOUND", "User not found")
        if db.get(User, uid) is None:
            raise CaseError("USER_NOT_FOUND", 404, "User not found")
        alerts: list[AmlAlert] = []
        for aid in dict.fromkeys(str(a) for a in alert_ids):
            alert = db.get(AmlAlert, _uuid(aid, "ALERT_NOT_FOUND", "Alert not found"))
            if alert is None:
                raise CaseError("ALERT_NOT_FOUND", 404, "Alert not found", {"alert_id": aid})
            if alert.user_id is not None and alert.user_id != uid:
                raise CaseError(
                    "ALERT_OTHER_USER",
                    422,
                    "That alert is about another customer.",
                    {"alert_id": aid},
                )
            alerts.append(alert)
        clean_note = (
            _clean(note, minimum=3, maximum=NOTE_MAX, code="NOTE_EMPTY", what="a note")
            if note
            else None
        )
        if priority is None:
            sev = {a.severity for a in alerts}
            priority = "high" if "high" in sev else ("low" if sev == {"low"} else "medium")
        now = _now()
        case: AmlCase | None = None
        for _ in range(5):
            candidate = AmlCase(
                id=uuid4(),
                case_number=_next_number(db, now),
                user_id=uid,
                status="open",
                priority=priority,
                source=source,
                assigned_to=actor.id,
                opened_by=actor.id,
                sla_due_at=alert_due_at(priority, now),
                created_at=now,
                updated_at=now,
            )
            try:
                with db.begin_nested():
                    db.add(candidate)
                    db.flush()
                case = candidate
                break
            except IntegrityError:
                continue  # a concurrent open took the number: take the next one
        if case is None:
            raise CaseError("CASE_NUMBER_BUSY", 503, "Try again in a moment.")
        _event(db, case, "opened", actor, source=source, priority=priority)
        for alert in alerts:
            CaseService._link(db, actor, case, "alert", str(alert.id))
        if clean_note:
            CaseService._note(db, actor, case, clean_note)
        _audit(
            db,
            actor,
            "case.open",
            case,
            after={
                "case_number": case.case_number,
                "user_id": str(uid),
                "source": source,
                "priority": priority,
                "alert_ids": [str(a.id) for a in alerts],
            },
            request=request,
        )
        db.flush()
        return case

    @staticmethod
    def open_from_alert(
        db: Session,
        *,
        actor: AdminUser,
        alert_id: UUID | str,
        note: str | None = None,
        priority: str | None = None,
        request: Any = None,
    ) -> AmlCase:
        """``open`` for one alert still waiting for review. The alert row is
        locked so it cannot be closed while the case takes it."""
        aid = _uuid(alert_id, "ALERT_NOT_FOUND", "Alert not found")
        alert = (
            db.query(AmlAlert)
            .filter(AmlAlert.id == aid)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if alert is None:
            raise CaseError("ALERT_NOT_FOUND", 404, "Alert not found")
        if alert.status == "escalated":
            raise CaseError("ALERT_IN_OTHER_CASE", 409, "That alert is already in another case.")
        if alert.status not in ALERT_OPEN_STATUSES:
            raise CaseError("ALERT_CLOSED", 409, "This alert is already closed.")
        if alert.user_id is None:
            raise CaseError("ALERT_NO_CUSTOMER", 422, "That alert is not about a customer.")
        return CaseService.open(
            db,
            actor=actor,
            user_id=alert.user_id,
            source="alert",
            alert_ids=[aid],
            note=note,
            priority=priority,
            request=request,
        )

    # ── update ─────────────────────────────────────────────────────────────

    @staticmethod
    def update(
        db: Session,
        *,
        actor: AdminUser,
        case_id: UUID | str,
        reason: str,
        status: str | None = None,
        priority: str | None = None,
        assigned_to: UUID | str | None = None,
        request: Any = None,
    ) -> AmlCase:
        reason = _clean(
            reason, minimum=3, maximum=REASON_MAX, code="REASON_REQUIRED", what="a reason"
        )
        case = CaseService._open_case(db, case_id)
        before: dict = {}
        after: dict = {}
        if status is not None and status != case.status:
            if status not in _PATCH_STATUSES:
                raise CaseError(
                    "CASE_INVALID",
                    422,
                    "A case closes only with a decision.",
                    {"field": "status", "allowed": _PATCH_STATUSES},
                )
            before["status"], after["status"] = case.status, status
            case.status = status
        if priority is not None and priority != case.priority:
            if priority not in CASE_PRIORITIES:
                raise CaseError(
                    "CASE_INVALID",
                    422,
                    "Choose low, medium or high.",
                    {"field": "priority", "allowed": CASE_PRIORITIES},
                )
            before["priority"], after["priority"] = case.priority, priority
            case.priority = priority
        if assigned_to is not None:
            aid = _uuid(assigned_to, "ADMIN_NOT_FOUND", "Admin not found")
            assignee = db.get(AdminUser, aid)
            from app.services.admin_permissions import has_permission  # noqa: PLC0415

            if assignee is None or not getattr(assignee, "is_active", True):
                raise CaseError("ADMIN_NOT_FOUND", 404, "Admin not found")
            if not has_permission(assignee.role, "aml.work"):
                # Need to know: a case only goes to someone who may work it.
                raise CaseError(
                    "CASE_ASSIGNEE_NOT_ALLOWED", 422, "That admin cannot work AML cases."
                )
            if assignee.id != case.assigned_to:
                before["assigned_to"] = str(case.assigned_to) if case.assigned_to else None
                after["assigned_to"] = str(assignee.id)
                case.assigned_to = assignee.id
        if not after:
            raise CaseError("CASE_UNCHANGED", 409, "Nothing to change.")
        case.updated_at = _now()
        _event(db, case, "updated", actor, before=before, after=after, reason=reason)
        _audit(
            db,
            actor,
            "case.update",
            case,
            before=before,
            after=after,
            reason=reason,
            request=request,
        )
        db.flush()
        return case

    # ── notes and links ────────────────────────────────────────────────────

    @staticmethod
    def _note(db: Session, actor: AdminUser, case: AmlCase, body: str) -> AdminNote:
        note = AdminNote(
            target_type="case",
            target_id=str(case.id),
            author_id=actor.id,
            body=body,
            created_at=_now(),
        )
        db.add(note)
        db.flush()
        _event(db, case, "note", actor, note_id=str(note.id))
        return note

    @staticmethod
    def add_note(
        db: Session, *, actor: AdminUser, case_id: UUID | str, body: str, request: Any = None
    ) -> AdminNote:
        """Append a note (``admin_notes``, append only). Allowed on a closed
        case too: the record can grow, never change."""
        body = _clean(body, minimum=1, maximum=NOTE_MAX, code="NOTE_EMPTY", what="a note")
        case = CaseService.get(db, case_id, lock=True)
        note = CaseService._note(db, actor, case, body)
        case.updated_at = _now()
        _audit(db, actor, "case.note", case, after={"note_id": str(note.id)}, request=request)
        db.flush()
        return note

    @staticmethod
    def _link(
        db: Session, actor: AdminUser | None, case: AmlCase, link_type: str, target_id: str
    ) -> AmlCaseLink:
        if link_type == "alert":
            taken = (
                db.query(AmlCaseLink.case_id)
                .filter(AmlCaseLink.link_type == "alert", AmlCaseLink.target_id == target_id)
                .first()
            )
            if taken is not None and taken[0] != case.id:
                raise CaseError(
                    "ALERT_IN_OTHER_CASE",
                    409,
                    "That alert is already in another case.",
                    {"alert_id": target_id},
                )
        exists = (
            db.query(AmlCaseLink)
            .filter(
                AmlCaseLink.case_id == case.id,
                AmlCaseLink.link_type == link_type,
                AmlCaseLink.target_id == target_id,
            )
            .first()
        )
        if exists is not None:
            raise CaseError("CASE_LINK_EXISTS", 409, "That is already linked to this case.")
        link = AmlCaseLink(
            case_id=case.id,
            link_type=link_type,
            target_id=target_id,
            added_by=actor.id if actor else None,
            created_at=_now(),
        )
        try:
            with db.begin_nested():
                db.add(link)
                db.flush()
        except IntegrityError:
            raise CaseError(
                "ALERT_IN_OTHER_CASE",
                409,
                "That alert is already in another case.",
                {"alert_id": target_id},
            ) from None
        if link_type == "alert":
            alert = db.get(AmlAlert, UUID(target_id))
            if alert is not None and alert.status in ("new", "in_review"):
                alert.status = "escalated"
        _event(db, case, "linked", actor, link_type=link_type, target_id=target_id)
        return link

    @staticmethod
    def link(
        db: Session,
        *,
        actor: AdminUser,
        case_id: UUID | str,
        link_type: str,
        target_id: str,
        request: Any = None,
    ) -> AmlCaseLink:
        if link_type not in CASE_LINK_TYPES:
            raise CaseError(
                "CASE_INVALID",
                422,
                "Choose what to link from the list.",
                {"field": "link_type", "allowed": CASE_LINK_TYPES},
            )
        case = CaseService._open_case(db, case_id)
        target = CaseService._canonical_target(db, case, link_type, target_id)
        link = CaseService._link(db, actor, case, link_type, target)
        case.updated_at = _now()
        _audit(
            db,
            actor,
            "case.link",
            case,
            after={"link_type": link_type, "target_id": target},
            request=request,
        )
        db.flush()
        return link

    @staticmethod
    def _canonical_target(db: Session, case: AmlCase, link_type: str, target_id: str) -> str:
        """The target must exist and be about the case's customer."""
        missing = CaseError("TARGET_NOT_FOUND", 404, "Link target not found")
        if link_type == "transaction":
            tx = db.query(Transaction).filter(Transaction.reference == str(target_id)).first()
            if tx is None:
                raise missing
            owner = tx.user_id
            canonical = tx.reference
        else:
            tid = _uuid(target_id, "TARGET_NOT_FOUND", "Link target not found")
            model = {"alert": AmlAlert, "report": TransferReport, "screening": ScreeningResult}[
                link_type
            ]
            row = db.get(model, tid)
            if row is None:
                raise missing
            owner = getattr(row, "user_id", None)
            canonical = str(tid)
        if link_type != "report" and owner is not None and owner != case.user_id:
            raise CaseError("TARGET_OTHER_USER", 422, "That record is about another customer.")
        return canonical

    # ── attachments ────────────────────────────────────────────────────────

    @staticmethod
    def attach(
        db: Session,
        *,
        actor: AdminUser,
        case_id: UUID | str,
        filename: str | None,
        mime: str | None,
        data: bytes,
        request: Any = None,
    ) -> AmlCaseAttachment:
        """Store a PDF, PNG or JPG of at most 5 MB, sealed at rest. The type
        is decided by the file's own bytes; a declared type that disagrees is
        refused. Flushes."""
        if not data:
            raise CaseError("ATTACHMENT_EMPTY", 422, "Choose a file to upload.")
        if len(data) > ATTACHMENT_MAX_BYTES:
            raise CaseError(
                "ATTACHMENT_TOO_LARGE",
                413,
                "The file is larger than 5 MB.",
                {"max_bytes": ATTACHMENT_MAX_BYTES},
            )
        real = sniff_mime(data)
        declared = _MIME_ALIASES.get((mime or "").lower(), (mime or "").lower())
        if real is None or (declared and declared != real):
            raise CaseError(
                "ATTACHMENT_TYPE_NOT_ALLOWED",
                415,
                "Upload a PDF, PNG or JPG file.",
                {"allowed": ["application/pdf", "image/png", "image/jpeg"]},
            )
        case = CaseService.get(db, case_id, lock=True)
        att_id = uuid4()
        try:
            sealed = seal_bytes(data, owner=attachment_seal_owner(att_id))
        except ItemCryptoNotConfigured:
            raise CaseError(
                "ATTACHMENT_STORAGE_UNAVAILABLE", 503, "Files cannot be stored right now."
            ) from None
        att = AmlCaseAttachment(
            id=att_id,
            case_id=case.id,
            filename=clean_filename(filename, real),
            mime=real,
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            file_ciphertext=sealed,
            uploaded_by=actor.id,
            created_at=_now(),
        )
        db.add(att)
        db.flush()
        _event(db, case, "attachment", actor, attachment_id=str(att.id), sha256=att.sha256)
        case.updated_at = _now()
        _audit(
            db,
            actor,
            "case.attachment",
            case,
            after={
                "attachment_id": str(att.id),
                "mime": real,
                "size_bytes": att.size_bytes,
                "sha256": att.sha256,
            },
            request=request,
        )
        db.flush()
        return att

    @staticmethod
    def download(
        db: Session,
        *,
        actor: AdminUser,
        case_id: UUID | str,
        attachment_id: UUID | str,
        request: Any = None,
    ) -> tuple[AmlCaseAttachment, bytes]:
        """The decrypted file. Audited (and evented) before it is returned;
        the caller commits, then sends."""
        case = CaseService.get(db, case_id)
        aid = _uuid(attachment_id, "ATTACHMENT_NOT_FOUND", "Attachment not found")
        att = (
            db.query(AmlCaseAttachment)
            .filter(AmlCaseAttachment.id == aid, AmlCaseAttachment.case_id == case.id)
            .first()
        )
        if att is None:
            raise CaseError("ATTACHMENT_NOT_FOUND", 404, "Attachment not found")
        try:
            data = open_bytes(att.file_ciphertext, owner=attachment_seal_owner(att.id))
        except ValueError:
            raise CaseError("ATTACHMENT_UNREADABLE", 500, "The file could not be opened.") from None
        if hashlib.sha256(data).hexdigest() != att.sha256:
            raise CaseError("ATTACHMENT_UNREADABLE", 500, "The file could not be opened.")
        _event(db, case, "attachment_download", actor, attachment_id=str(att.id))
        _audit(
            db,
            actor,
            "case.attachment_download",
            case,
            after={"attachment_id": str(att.id), "sha256": att.sha256},
            request=request,
        )
        db.flush()
        return att, data

    # ── the STR clock ──────────────────────────────────────────────────────

    @staticmethod
    def mark_suspicion_formed(
        db: Session, *, actor: AdminUser, case_id: UUID | str, reason: str, request: Any = None
    ) -> AmlCase:
        """Start the 24 hour STR clock (plan 4.5). Once only."""
        reason = _clean(
            reason, minimum=REASON_MIN, maximum=REASON_MAX, code="REASON_REQUIRED", what="a reason"
        )
        case = CaseService._open_case(db, case_id)
        if case.suspicion_formed_at is not None:
            raise CaseError(
                "SUSPICION_ALREADY_FORMED",
                409,
                "The STR clock has already started.",
                {"suspicion_formed_at": _iso(case.suspicion_formed_at)},
            )
        now = _now()
        case.suspicion_formed_at = now
        case.suspicion_formed_by = actor.id
        case.updated_at = now
        _event(db, case, "suspicion_formed", actor, reason=reason)
        _audit(
            db,
            actor,
            "case.suspicion_formed",
            case,
            after={"suspicion_formed_at": now.isoformat(), "str_due_at": str_due_at(case)},
            reason=reason,
            request=request,
        )
        db.flush()
        return case

    # ── decision ───────────────────────────────────────────────────────────

    @staticmethod
    def decide(
        db: Session,
        *,
        actor: AdminUser,
        case_id: UUID | str,
        decision: str,
        reason: str,
        notify: bool = True,
        notify_off_reason: str | None = None,
        request: Any = None,
    ) -> dict:
        """Record the decision (every decision needs a written reason,
        Guidance 5.2.1: a decision NOT to file is recorded too) and close the
        case. ``restrict`` and ``suspend`` run the 4.1 action through
        ``UserAccessService`` (it commits the case and the access change
        together); ``close_account`` opens the 4.1 approval. Returns what the
        caller needs: ``{"case", "access", "approval", "revoke_sessions"}``."""
        if decision not in CASE_DECISIONS:
            raise CaseError(
                "CASE_INVALID",
                422,
                "Choose a decision from the list.",
                {"field": "decision", "allowed": CASE_DECISIONS},
            )
        reason = _clean(
            reason,
            minimum=REASON_MIN,
            maximum=REASON_MAX,
            code="DECISION_REASON_REQUIRED",
            what="a reason",
        )
        case = CaseService._open_case(db, case_id)
        # Lock the customer row now and decide the access outcome from it, so
        # a concurrent lift or change cannot slip in between read and write.
        user = (
            db.query(User)
            .filter(User.id == case.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
            .first()
        )
        now = _now()
        prior_status = case.status
        case.decision = decision
        case.decision_reason = reason
        case.decided_by = actor.id
        case.decided_at = now
        case.status = "closed"
        case.closed_at = now
        case.updated_at = now
        case.retain_until = now + timedelta(days=365 * RETENTION_YEARS + 2)
        if decision == "file_str" and case.suspicion_formed_at is None:
            case.suspicion_formed_at = now
            case.suspicion_formed_by = actor.id
        if decision in _RAISES_RISK:
            risk_rating.raise_to_high(
                db,
                user_id=case.user_id,
                source="case",
                reason=f"Case {case.case_number}: {decision}",
                actor=actor,
                case_id=case.id,
                request=request,
            )

        access = "none"
        approval = None
        state = user.access_state if user is not None else None
        if decision == "restrict":
            access = (
                "already_limited"
                if state
                in (UserAccessState.restricted, UserAccessState.suspended, UserAccessState.closed)
                else "restricted"
            )
        elif decision == "suspend":
            access = (
                "already_limited"
                if state in (UserAccessState.suspended, UserAccessState.closed)
                else "suspended"
            )
        elif decision == "close_account":
            access = "already_closed" if state == UserAccessState.closed else "close_requested"

        _event(
            db,
            case,
            "decision",
            actor,
            decision=decision,
            reason=reason,
            access=access,
            notify=notify,
        )
        _audit(
            db,
            actor,
            "case.decide",
            case,
            before={"status": prior_status},
            after={"status": "closed", "decision": decision, "access": access, "notify": notify},
            reason=reason,
            request=request,
        )
        db.flush()

        from app.services.user_access_service import UserAccessService  # noqa: PLC0415

        if access in ("restricted", "suspended"):
            action = (
                UserAccessService.restrict if access == "restricted" else UserAccessService.suspend
            )
            # Commits the case, its event and audit row with the access change,
            # or rolls all of it back if the access change is refused.
            action(
                db,
                actor=actor,
                user_id=case.user_id,
                reason_code="aml_alert",
                note=reason[:1000],
                notify=notify,
                notify_off_reason=notify_off_reason,
                case_id=case.id,
                request=request,
            )
        elif access == "already_limited" and state in (
            UserAccessState.restricted,
            UserAccessState.suspended,
        ):
            # Already limited for another reason (perhaps a one person lift
            # reason such as customer_request): record the AML reason on the
            # account as an access event in the same state, so lifting it
            # now needs a second admin (needs_approval_to_lift, N8).
            UserAccessService._apply(
                db,
                actor=actor,
                user=user,
                action=decision,
                to_state=state,
                reason_code="aml_alert",
                note=reason[:1000],
                notify=False,
                notify_off_reason="Already limited; AML reason recorded only.",
                case_id=case.id,
                request=request,
            )
            db.flush()
        elif access == "close_requested":
            # The approval service commits the case decision with the new
            # approval, or rolls both back if the request is refused.
            approval = UserAccessService.request_change(
                db,
                actor=actor,
                user_id=case.user_id,
                action="close",
                note=reason[:1000],
                notify=notify,
                notify_off_reason=notify_off_reason,
                reason=reason,
                request=request,
                close_reason="aml_alert",
            )
            case = CaseService.get(db, case.id)
            case.decision_approval_id = approval.id
            db.flush()
        return {
            "case": case,
            "access": access,
            "approval": approval,
            "revoke_sessions": access == "suspended",
        }


def str_due_at(case: AmlCase) -> str | None:
    if case.suspicion_formed_at is None:
        return None
    formed = case.suspicion_formed_at
    formed = formed if formed.tzinfo else formed.replace(tzinfo=UTC)
    return (formed + timedelta(hours=STR_DUE_HOURS)).isoformat()


# ── views ─────────────────────────────────────────────────────────────────


def case_summary(case: AmlCase) -> dict:
    return {
        "id": str(case.id),
        "case_number": case.case_number,
        "user_id": str(case.user_id),
        "status": case.status,
        "priority": case.priority,
        "source": case.source,
        "assigned_to": str(case.assigned_to) if case.assigned_to else None,
        "opened_by": str(case.opened_by) if case.opened_by else None,
        "sla_due_at": _iso(case.sla_due_at),
        "decision": case.decision,
        "decided_at": _iso(case.decided_at),
        "suspicion_formed_at": _iso(case.suspicion_formed_at),
        "str_due_at": str_due_at(case),
        "str_reference": case.str_reference,
        "str_filed_at": _iso(case.str_filed_at),
        "created_at": _iso(case.created_at),
        "updated_at": _iso(case.updated_at),
        "closed_at": _iso(case.closed_at),
    }


def attachment_dict(a: AmlCaseAttachment) -> dict:
    return {
        "id": str(a.id),
        "filename": a.filename,
        "mime": a.mime,
        "size_bytes": a.size_bytes,
        "sha256": a.sha256,
        "uploaded_by": str(a.uploaded_by),
        "created_at": _iso(a.created_at),
    }


def case_detail(db: Session, case: AmlCase) -> dict:
    user = db.get(User, case.user_id)
    links = (
        db.query(AmlCaseLink)
        .filter(AmlCaseLink.case_id == case.id)
        .order_by(AmlCaseLink.created_at)
        .all()
    )
    notes = (
        db.query(AdminNote)
        .filter(AdminNote.target_type == "case", AdminNote.target_id == str(case.id))
        .order_by(AdminNote.created_at.desc())
        .all()
    )
    atts = (
        db.query(AmlCaseAttachment)
        .filter(AmlCaseAttachment.case_id == case.id)
        .order_by(AmlCaseAttachment.created_at.desc())
        .all()
    )
    events = (
        db.query(AmlCaseEvent)
        .filter(AmlCaseEvent.case_id == case.id)
        .order_by(AmlCaseEvent.created_at)
        .all()
    )
    return {
        **case_summary(case),
        "decision_reason": case.decision_reason,
        "decided_by": str(case.decided_by) if case.decided_by else None,
        "decision_approval_id": str(case.decision_approval_id)
        if case.decision_approval_id
        else None,
        "retain_until": _iso(case.retain_until),
        "customer": {
            "id": str(case.user_id),
            "full_name": user.full_name if user else None,
            "kyc_level": getattr(getattr(user, "kyc_level", None), "value", None),
            "access_state": getattr(getattr(user, "access_state", None), "value", None),
            "aml_risk_rating": getattr(user, "aml_risk_rating", None),
        },
        "links": [
            {
                "id": str(lk.id),
                "link_type": lk.link_type,
                "target_id": lk.target_id,
                "added_by": str(lk.added_by) if lk.added_by else None,
                "created_at": _iso(lk.created_at),
            }
            for lk in links
        ],
        "notes": [
            {
                "id": str(n.id),
                "author_id": str(n.author_id),
                "body": n.body,
                "created_at": _iso(n.created_at),
            }
            for n in notes
        ],
        "attachments": [attachment_dict(a) for a in atts],
        "events": [
            {
                "kind": e.kind,
                "actor_id": str(e.actor_id) if e.actor_id else None,
                "detail": e.detail or {},
                "created_at": _iso(e.created_at),
            }
            for e in events
        ],
    }
