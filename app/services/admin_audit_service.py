"""Tamper-evident admin audit log writer and verifier (AML plan, Task 1).

``record`` adds one hash-chained row to the CALLER'S session and never commits:
the row therefore commits or rolls back together with the admin action it
describes (if the audit insert raises, the caller's transaction rolls back and
the action did not happen). Call it as the last step before the action's own
``commit()`` so the Postgres advisory lock that keeps the chain linear is held
for as short a time as possible and never while waiting on a row lock.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models.admin_audit_log import AdminAuditLog
from app.db.models.admin_user import AdminUser

GENESIS_HASH = "0" * 64

# One lock key for the whole chain (arbitrary constant, unique to this log).
_CHAIN_LOCK_KEY = 7_201_212_001

# Field names that must never reach the log, at any nesting depth. A key is
# refused when it equals one of these OR any underscore/dash separated token of
# it does (so ``user_bvn``, ``new_password``, ``access_token`` and ``otp_code``
# are refused too), or it is an ``*_number`` / ``api_key`` style compound.
_FORBIDDEN_KEYS = frozenset({
    "bvn", "nin", "password", "passcode", "pin", "otp", "secret", "token", "cvv",
    "recovery", "totp", "mfa", "credential", "credentials", "authorization",
})
_FORBIDDEN_COMPOUNDS = ("account_number", "card_number", "api_key", "private_key")


def _is_forbidden(key: str) -> bool:
    k = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()  # camelCase -> snake_case
    if any(c in k for c in _FORBIDDEN_COMPOUNDS):
        return True
    return any(tok in _FORBIDDEN_KEYS for tok in re.split(r"[^a-z0-9]+", k))

# Field names stored masked plus a short hash, so an auditor who holds the real
# value can still verify a row without the log leaking it.
_PII_KEYS = frozenset({"email", "phone", "full_name", "address", "date_of_birth", "dob"})

_UA_MAX = 256
_VERIFY_BATCH = 1000
_RID_MAX = 64
_IP_MAX = 45


class AuditPiiError(ValueError):
    """A forbidden field (BVN, NIN, secret, ...) was passed to the audit log."""


@dataclass(frozen=True)
class ChainReport:
    ok: bool
    first_break_id: int | None
    checked: int


def _pii_key() -> bytes:
    """Server-held pepper for the PII tags, derived from SECRET_KEY, so a copy
    of the audit table alone cannot be used to confirm a guessed email or
    phone number."""
    return hmac.new(settings.SECRET_KEY.encode(), b"admin-audit-pii-v1", hashlib.sha256).digest()


def _hash6(value: str) -> str:
    return hmac.new(_pii_key(), value.strip().lower().encode(), hashlib.sha256).hexdigest()[:6]


def mask_for_audit(field: str, value: str) -> str:
    """Mask a PII value for storage: ``a***@e***.com~3f2a1b`` (email),
    ``***567~3f2a1b`` (phone), ``A** O**~3f2a1b`` (name). The 6 character
    suffix is a keyed (HMAC-SHA256, server pepper) prefix of the normalised
    value: whoever holds the value AND the server key can verify a row."""
    key = field.lower()
    if _is_forbidden(key):
        raise AuditPiiError(f"field {field!r} must never be written to the audit log")
    raw = str(value)
    if key == "email" and "@" in raw:
        local, _, domain = raw.strip().lower().rpartition("@")
        head, _, tld = domain.rpartition(".")
        masked = f"{local[:1]}***@{(head or domain)[:1]}***" + (f".{tld}" if head else "")
        norm = f"{local}@{domain}"
    elif key == "phone":
        norm = "".join(raw.split())
        masked = f"***{norm[-3:]}"
    elif key == "full_name":
        norm = " ".join(raw.split())
        masked = " ".join(f"{w[:1]}**" for w in norm.split(" "))
    else:
        norm = raw
        masked = "***"
    return f"{masked}~{_hash6(norm)}"


def _plain(value: Any) -> Any:
    """Reduce a value to JSON primitives with a stable representation, so the
    stored JSON round-trips to the same canonical bytes the hash was taken
    over (no floats, no Decimal drift, no datetime formats)."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Enum):
        return _plain(value.value)
    if isinstance(value, (Decimal, UUID, float)):
        return str(value)
    if isinstance(value, datetime):
        return _fmt_time(value)
    return str(value)


def _sanitize(obj: Any, *, field: str | None = None) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key = str(k)
            if _is_forbidden(key):
                raise AuditPiiError(f"field {key!r} must never be written to the audit log")
            out[key] = _sanitize(v, field=key)
        return out
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v, field=field) for v in obj]
    if obj is None:
        return None
    if field is not None and field.lower() in _PII_KEYS:
        return mask_for_audit(field, str(obj))
    return _plain(obj)


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_NUMBER_RE = re.compile(r"\+?\d[\d\s-]{5,}\d")


def scrub_text(value: str | None) -> str | None:
    """Free text (reason, notes) is stored verbatim by design but must not
    carry PII an admin typed in: emails and runs of 7+ digits (phone, BVN, NIN,
    account numbers) are replaced before storage."""
    if value is None:
        return None
    return _NUMBER_RE.sub("[number]", _EMAIL_RE.sub("[email]", value))


def _fmt_time(dt: datetime) -> str:
    """Fixed-format UTC timestamp (naive values, as SQLite returns them, are
    UTC), so the hash does not depend on how a driver renders datetimes."""
    dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _row_hash(prev_hash: str, row: AdminAuditLog) -> str:
    material = {
        "prev": prev_hash,
        "occurred_at": _fmt_time(row.occurred_at),
        "actor_admin_id": str(row.actor_admin_id) if row.actor_admin_id else None,
        "actor_email": row.actor_email,
        "actor_role": row.actor_role,
        "action": row.action,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "before": row.before,
        "after": row.after,
        "reason": row.reason,
        "approval_id": str(row.approval_id) if row.approval_id else None,
        "ip_address": row.ip_address,
        "user_agent": row.user_agent,
        "request_id": row.request_id,
    }
    blob = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode()).hexdigest()


class AdminAuditService:
    @staticmethod
    def record(
        db: Session,
        *,
        actor: AdminUser | None,
        action: str,
        target_type: str | None,
        target_id: str | None,
        before: dict | None = None,
        after: dict | None = None,
        reason: str | None = None,
        approval_id: UUID | None = None,
        request: Any | None = None,
    ) -> AdminAuditLog:
        """Append one chained row to ``db`` (flushed, NOT committed)."""
        # Flush the action's own pending writes BEFORE taking the chain lock: the
        # app runs with autoflush off, and a flush after the lock could wait on
        # row locks while holding it (stalling every admin write, or deadlock).
        db.flush()
        if db.get_bind().dialect.name == "postgresql":
            # Serialises chain extension across concurrent admin transactions;
            # released automatically at commit or rollback.
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _CHAIN_LOCK_KEY})
        last = (
            db.query(AdminAuditLog.row_hash).order_by(AdminAuditLog.id.desc()).limit(1).scalar()
        )
        prev_hash = last or GENESIS_HASH

        role = None
        if actor is not None:
            # Read defensively: callers may pass a minimal actor (id and email).
            raw_role = getattr(actor, "role", None)
            if raw_role is not None:
                role = raw_role.value if hasattr(raw_role, "value") else str(raw_role)
        ip = ua = rid = None
        if request is not None:
            client = getattr(request, "client", None)
            ip = getattr(client, "host", None)
            ua = (request.headers.get("user-agent") or None) if request.headers else None
            if ua:
                ua = ua[:_UA_MAX]
            rid = getattr(getattr(request, "state", None), "request_id", None)
            # X-Request-Id is a client header: bound what we store so an
            # oversized value can never make the audit insert fail.
            rid = str(rid)[:_RID_MAX] if rid else None
            ip = str(ip)[:_IP_MAX] if ip else None

        row = AdminAuditLog(
            occurred_at=datetime.now(UTC),
            actor_admin_id=actor.id if actor is not None else None,
            actor_email=actor.email if actor is not None else None,
            actor_role=role,
            action=action[:64],
            target_type=target_type[:32] if target_type else None,
            target_id=target_id[:64] if target_id else None,
            before=_sanitize(before),
            after=_sanitize(after),
            reason=scrub_text(reason),
            approval_id=approval_id,
            ip_address=ip,
            user_agent=ua,
            request_id=rid,
            prev_hash=prev_hash,
            row_hash="",
        )
        row.row_hash = _row_hash(prev_hash, row)
        db.add(row)
        db.flush()
        return row

    @staticmethod
    def verify_chain(db: Session, limit: int | None = None) -> ChainReport:
        """Recompute the chain in keyset batches (bounded memory). ``limit``
        checks only the most recent rows, linked to the row before the window.
        Reports the first broken row: an edited row, or the row after a deleted
        one."""
        window_start = 0
        if limit is not None:
            ids = [
                i for (i,) in db.query(AdminAuditLog.id)
                .order_by(AdminAuditLog.id.desc()).limit(limit).all()
            ]
            if not ids:
                return ChainReport(ok=True, first_break_id=None, checked=0)
            window_start = min(ids)
        before_window = (
            db.query(AdminAuditLog.row_hash)
            .filter(AdminAuditLog.id < window_start)
            .order_by(AdminAuditLog.id.desc())
            .limit(1)
            .scalar()
        ) if window_start else None
        expected_prev = before_window or GENESIS_HASH
        checked = 0
        last_id = window_start - 1 if window_start else 0
        while True:
            batch = (
                db.query(AdminAuditLog)
                .filter(AdminAuditLog.id > last_id)
                .order_by(AdminAuditLog.id)
                .limit(_VERIFY_BATCH)
                .all()
            )
            if not batch:
                break
            for row in batch:
                checked += 1
                if row.prev_hash != expected_prev or row.row_hash != _row_hash(row.prev_hash, row):
                    return ChainReport(ok=False, first_break_id=row.id, checked=checked)
                expected_prev = row.row_hash
            last_id = batch[-1].id
            db.expire_all()  # keep memory flat across batches
        return ChainReport(ok=True, first_break_id=None, checked=checked)
