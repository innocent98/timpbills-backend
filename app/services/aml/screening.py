"""Sanctions and PEP screening hook plus the internal watch list (AML plan 4.7,
Task 10).

``ScreeningProvider`` is the ONE provider interface: onboarding (after BVN
verification), the transaction gate and business officers (business B6) all
screen through ``ScreeningService.screen_subject``. Today the only provider is
``NoopScreeningProvider`` (N12: no paid provider yet); a real one registers
with ``register_provider`` and is picked by the ``aml_screening_provider``
setting. Every check also runs against the internal watch list.

A match is a stored fact:

* it raises rule R13 (high) through ``AlertService``;
* it is saved as a ``screening_results`` row with ``resolution = open``;
* while a user's own match is ``open`` or ``confirmed``, the transaction gate
  holds that user's outgoing payments (``gate_check``); compliance resolving
  it as ``false_positive`` lets payments flow again;
* a payment to a watch-listed account, user or name is held by the gate
  (``source = watchlist``, ``rule_code = R13``).

The watch list is curated by people through approval, so it is enforced
whatever the engine mode (``aml_engine_mode`` governs Task 7's rules only).
A watch list read that errors fails CLOSED in the gate (503, nothing moves);
a provider that errors at onboarding fails OPEN (the check is recorded as
``error`` and ops are alerted; KYC is never failed by screening).

Nothing here reaches the customer: no message, code or field names a
screening, a list or a match (tipping off).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy import ColumnElement, and_, or_
from sqlalchemy.orm import Session

from app.core.logger import log
from app.db.models.aml_alert import AmlAlert
from app.db.models.screening_result import ScreeningResult
from app.db.models.user import User
from app.db.models.watchlist_entry import WatchlistEntry
from app.services.aml.alert_service import R13_SCREENING_HIT, AlertCandidate, AlertService
from app.services.app_setting_service import AppSettingService
from app.services.transaction_facts_service import bank_key, phone_key

SCREENING_ENABLED_KEY = "aml_screening_enabled"
SCREENING_PROVIDER_KEY = "aml_screening_provider"


# ── the provider interface ───────────────────────────────────────────────


@dataclass(frozen=True)
class ScreeningMatch:
    """One hit. ``display`` is what an admin may see: a name, or a masked
    account or phone; never a full number."""

    source: str  # provider name, or "watchlist"
    list_type: str  # sanctions | pep | internal | law_enforcement
    kind: str  # name | account | phone | user | id
    display: str
    entry_id: str | None = None
    score: float | None = None

    def as_dict(self) -> dict:
        return asdict(self)


class ScreeningProvider(Protocol):
    """``screen(name, dob, ids)``: ``ids`` may carry ``phone``, ``account``,
    ``bvn`` or ``nin``; a provider reads the ones it supports and must never
    log or return them in full."""

    name: str

    def screen(self, name: str, dob: date | None, ids: dict[str, str]) -> list[ScreeningMatch]: ...


class NoopScreeningProvider:
    """The default (N12): no external list. The internal watch list still runs."""

    name = "noop"

    def screen(self, name: str, dob: date | None, ids: dict[str, str]) -> list[ScreeningMatch]:
        return []


_PROVIDERS: dict[str, Callable[[], ScreeningProvider]] = {"noop": NoopScreeningProvider}


def register_provider(name: str, factory: Callable[[], ScreeningProvider]) -> None:
    """Plug a real provider in; the setting's choices must list ``name`` too."""
    _PROVIDERS[name] = factory


def get_provider(db: Session) -> ScreeningProvider:
    """The provider named by ``aml_screening_provider`` (default ``noop``).
    An unknown name falls back to noop with an error log, never a crash."""
    name = AppSettingService(db=db).get_str(SCREENING_PROVIDER_KEY, default="noop") or "noop"
    factory = _PROVIDERS.get(name)
    if factory is None:
        log.error("aml_screening_provider_unknown name=%s", name[:32])
        factory = NoopScreeningProvider
    return factory()


def screening_enabled(db: Session) -> bool:
    return AppSettingService(db=db).get_bool(SCREENING_ENABLED_KEY, default=False)


# ── watch list keys ──────────────────────────────────────────────────────

# Anything that is not a letter or digit (in any script) becomes a word break.
# A letter from another script stays a letter, never a break, so an unmapped
# look-alike cannot split a listed name into harmless words.
_NON_LETTER = re.compile(r"[^\w ]+|_")
# Blank letters that are not format (Cf) or mark (M*) characters: Hangul
# fillers and the braille blank show as a space, so they count as one.
_BLANKS = {cp: " " for cp in (0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800)}
# Common Cyrillic and Greek letters that look Latin, so "Okаfor" (Cyrillic а) still
# matches "okafor". Not a full TR39 skeleton; a real provider brings fuzzy matching.
_CONFUSABLES = str.maketrans(
    {
        "а": "a",
        "в": "b",
        "е": "e",
        "ё": "e",
        "к": "k",
        "м": "m",
        "н": "h",
        "о": "o",
        "р": "p",
        "с": "c",
        "т": "t",
        "у": "y",
        "х": "x",
        "і": "i",
        "ї": "i",
        "ј": "j",
        "ѕ": "s",
        "ԁ": "d",
        "ɡ": "g",
        "α": "a",
        "β": "b",
        "ε": "e",
        "η": "n",
        "ι": "i",
        "κ": "k",
        "ν": "v",
        "ο": "o",
        "ρ": "p",
        "τ": "t",
        "υ": "u",
        "χ": "x",
    }
)


def normalize_name(name: str | None) -> str | None:
    """Lower case, accents dropped, look-alike letters mapped, invisible
    invisible characters (zero width, variation selectors, fillers) removed
    rather than split on, punctuation
    to spaces, words sorted: "OKAFOR, Jöhn" and "john okafor" give
    "john okafor". None when nothing is left."""
    if not name:
        return None
    text = unicodedata.normalize("NFKD", name)
    # Marks (accents, combining grapheme joiner, variation selectors) and
    # format characters (zero width, bidi, tags) are removed, not split on;
    # blank letters read as the space they look like.
    text = "".join(
        ch for ch in text.translate(_BLANKS) if not unicodedata.category(ch).startswith(("M", "Cf"))
    )
    text = text.lower().translate(_CONFUSABLES)
    words = _NON_LETTER.sub(" ", text).split()
    return " ".join(sorted(words))[:128] or None


def user_key(user_id: UUID | str) -> str:
    return f"user:{UUID(str(user_id))}"


def mask_tail(digits: str, keep: int = 4) -> str:
    digits = "".join(ch for ch in digits if ch.isdigit())
    return f"{'•' * max(len(digits) - keep, 3)}{digits[-keep:]}"


class WatchlistValueError(ValueError):
    pass


def entry_key(kind: str, value: str) -> tuple[str, str]:
    """``(value_key, display)`` for a value typed by an admin. Raises
    ``WatchlistValueError`` when the value is not one of that kind."""
    value = (value or "").strip()
    if kind == "name":
        key = normalize_name(value)
        if key is None or len(key.replace(" ", "")) < 3:
            raise WatchlistValueError("Enter a name of at least 3 letters.")
        return key, value[:160]
    if kind == "account":
        key = bank_key(value)
        if key is None:
            raise WatchlistValueError("Enter an account number of 6 to 20 digits.")
        return key, mask_tail(value)
    if kind == "phone":
        key = phone_key(value)
        if key is None:
            raise WatchlistValueError("Enter a phone number of at least 10 digits.")
        return key, mask_tail(value)
    if kind == "user":
        try:
            return user_key(value), user_key(value)
        except ValueError:
            raise WatchlistValueError("Enter a user id.") from None
    raise WatchlistValueError("Unknown kind.")


def _live(now: datetime) -> ColumnElement[bool]:
    return and_(
        WatchlistEntry.removed_at.is_(None),
        or_(WatchlistEntry.expires_at.is_(None), WatchlistEntry.expires_at > now),
    )


def watchlist_hits(
    db: Session, keys: list[tuple[str, str]], *, now: datetime | None = None
) -> list[WatchlistEntry]:
    """Live entries (not removed, not expired) whose ``(kind, value_key)`` is
    one of ``keys``."""
    keys = [(k, v) for k, v in keys if v]
    if not keys:
        return []
    now = now or datetime.now(UTC)
    wanted = or_(*(and_(WatchlistEntry.kind == k, WatchlistEntry.value_key == v) for k, v in keys))
    return (
        db.query(WatchlistEntry)
        .filter(wanted, _live(now))
        .order_by(WatchlistEntry.created_at)
        .all()
    )


def _user_from_key(db: Session, key: str) -> User | None:
    try:
        return db.get(User, UUID(key.split(":", 1)[1]))
    except ValueError:
        return None


def _entry_match(e: WatchlistEntry) -> ScreeningMatch:
    return ScreeningMatch(
        source="watchlist",
        list_type=e.list_type,
        kind=e.kind,
        display=e.display,
        entry_id=str(e.id),
    )


def _identity_keys(
    *, name: str | None, ids: dict[str, str] | None, subject_user: UUID | None
) -> list[tuple[str, str]]:
    ids = ids or {}
    keys: list[tuple[str, str]] = []
    if (n := normalize_name(name)) is not None:
        keys.append(("name", n))
    if (p := phone_key(ids.get("phone"))) is not None:
        keys.append(("phone", p))
    if (a := bank_key(ids.get("account"))) is not None:
        keys.append(("account", a))
    if subject_user is not None:
        keys.append(("user", user_key(subject_user)))
    return keys


def _dedupe_key(subject_type: str, subject_id: str, matches: list[ScreeningMatch]) -> str:
    ident = sorted(f"{m.source}|{m.kind}|{m.entry_id or m.display}" for m in matches)
    digest = hashlib.sha256("\n".join(ident).encode()).hexdigest()[:24]
    return f"{R13_SCREENING_HIT}:{subject_type}:{subject_id}:{digest}"


# ── the service ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class GateHit:
    """Why the gate must hold: the screening row and its R13 alert."""

    result_id: UUID
    alert_id: UUID | None


def _not_cleared(
    db: Session, subject_type: str, subject_id: str, hits: list[WatchlistEntry]
) -> list[WatchlistEntry]:
    """Drop entries compliance already marked a false positive for this same
    subject, so a customer who shares a listed name is not held on every
    payment. Another entry, or the same entry against another subject, still
    holds."""
    if not hits:
        return hits
    cleared: set[str] = set()
    rows = db.query(ScreeningResult.matches).filter(
        ScreeningResult.subject_type == subject_type,
        ScreeningResult.subject_id == subject_id[:64],
        ScreeningResult.resolution == "false_positive",
    )
    for (matches,) in rows:
        for m in matches or []:
            if isinstance(m, dict) and m.get("entry_id"):
                cleared.add(str(m["entry_id"]))
    return [e for e in hits if str(e.id) not in cleared]


class ScreeningService:
    @staticmethod
    def screen_subject(
        db: Session,
        *,
        subject_type: str,
        subject_id: str,
        context: str,
        name: str | None,
        dob: date | None = None,
        ids: dict[str, str] | None = None,
        user_id: UUID | None = None,
        actor_id: UUID | None = None,
        provider: ScreeningProvider | None = None,
        now: datetime | None = None,
        ignore: frozenset[str] = frozenset(),
        alert_context: dict | None = None,
        match_extra: dict[str, str] | None = None,
    ) -> ScreeningResult:
        """Screen one person through the provider and the watch list, record
        the result (flushed, not committed) and raise R13 on a match. A
        provider error is recorded as ``error`` (fail open); a watch list hit
        still counts as a match."""
        now = now or datetime.now(UTC)
        provider = provider or get_provider(db)
        matches: list[ScreeningMatch] = []
        provider_failed = False
        try:
            matches.extend(provider.screen(name or "", dob, dict(ids or {})))
        except Exception as exc:  # noqa: BLE001 - screening never fails the caller's flow
            provider_failed = True
            log.error(
                "aml_screening_provider_error provider=%s subject=%s err=%s",
                getattr(provider, "name", "?"),
                subject_type,
                type(exc).__name__,
            )
            _ops_alert(
                "screening_provider_error",
                f"provider={getattr(provider, 'name', '?')} subject={subject_type}",
            )
        subject_user = user_id if subject_type == "user" else None
        keys = _identity_keys(name=name, ids=ids, subject_user=subject_user)
        matches.extend(_entry_match(e) for e in watchlist_hits(db, keys, now=now))
        # Already decided by compliance for this subject (business officers).
        matches = [
            m for m in matches if f"{m.source}|{m.kind}|{m.entry_id or m.display}" not in ignore
        ]

        outcome = "match" if matches else ("error" if provider_failed else "clear")
        result = ScreeningResult(
            subject_type=subject_type,
            subject_id=str(subject_id)[:64],
            user_id=user_id,
            context=context,
            provider=getattr(provider, "name", "unknown")[:32],
            outcome=outcome,
            matches=[{**m.as_dict(), **(match_extra or {})} for m in matches],
            checked_at=now,
            checked_by=actor_id,
            resolution="open" if matches else None,
        )
        db.add(result)
        db.flush()
        if matches:
            alert = _raise_r13(db, result, matches, now)
            if alert_context and alert.context.get("screening_result_id") == str(result.id):
                alert.context = {**alert.context, **alert_context}
            result.alert_id = alert.id
            db.flush()
        log.info(
            "aml_screening result=%s subject=%s context=%s provider=%s outcome=%s",
            result.id,
            subject_type,
            context,
            result.provider,
            outcome,
        )
        return result

    @staticmethod
    def gate_check(
        db: Session,
        *,
        user_id: UUID,
        counterparty_key: str | None,
        counterparty_name: str | None,
        now: datetime,
        counterparty_phone: str | None = None,
    ) -> GateHit | None:
        """The transaction gate's watch list step (stored fact: errors
        propagate and the gate fails closed). Holds when the payer has an
        open or confirmed screening match, when the payer is now on the watch
        list, or when the recipient (account, user or name) is."""
        standing = (
            db.query(ScreeningResult)
            .filter(
                ScreeningResult.subject_type == "user",
                ScreeningResult.user_id == user_id,
                ScreeningResult.outcome == "match",
                ScreeningResult.resolution.in_(("open", "confirmed")),
            )
            .order_by(ScreeningResult.checked_at.desc())
            .first()
        )
        if standing is not None:
            return GateHit(result_id=standing.id, alert_id=standing.alert_id)

        payer = db.get(User, user_id)
        payer_keys = _identity_keys(
            name=payer.full_name if payer else None,
            ids={"phone": payer.phone} if payer and payer.phone else None,
            subject_user=user_id,
        )
        payer_hits = _not_cleared(db, "user", str(user_id), watchlist_hits(db, payer_keys, now=now))
        if payer_hits:
            return ScreeningService._gate_record(db, "user", str(user_id), user_id, payer_hits, now)

        cp_keys: list[tuple[str, str]] = []
        if counterparty_key:
            if counterparty_key.startswith("bank:"):
                cp_keys.append(("account", counterparty_key))
            elif counterparty_key.startswith("user:"):
                cp_keys.append(("user", counterparty_key))
                # A Timpbills recipient: their own phone and BVN name count too,
                # so listing a phone or name also stops P2P payments to them.
                recipient = _user_from_key(db, counterparty_key)
                if recipient is not None:
                    if (p := phone_key(recipient.phone)) is not None:
                        cp_keys.append(("phone", p))
                    if (rn := normalize_name(recipient.full_name)) is not None:
                        cp_keys.append(("name", rn))
        if (n := normalize_name(counterparty_name)) is not None:
            cp_keys.append(("name", n))
        # A bill's target phone (airtime, data): the bill key is an opaque
        # hash, so the caller passes the phone itself.
        if (bp := phone_key(counterparty_phone)) is not None:
            cp_keys.append(("phone", bp))
        subject = counterparty_key or f"name:{hashlib.sha256((n or '').encode()).hexdigest()[:24]}"
        cp_hits = _not_cleared(db, "counterparty", subject, watchlist_hits(db, cp_keys, now=now))
        if cp_hits:
            return ScreeningService._gate_record(db, "counterparty", subject, user_id, cp_hits, now)
        return None

    @staticmethod
    def _gate_record(
        db: Session,
        subject_type: str,
        subject_id: str,
        user_id: UUID,
        hits: list[WatchlistEntry],
        now: datetime,
    ) -> GateHit:
        matches = [_entry_match(e) for e in hits]
        result = ScreeningResult(
            subject_type=subject_type,
            subject_id=subject_id[:64],
            user_id=user_id,
            context="payment",
            provider="watchlist",
            outcome="match",
            matches=[m.as_dict() for m in matches],
            checked_at=now,
            resolution="open",
        )
        db.add(result)
        db.flush()
        alert = _raise_r13(db, result, matches, now)
        result.alert_id = alert.id
        db.flush()
        return GateHit(result_id=result.id, alert_id=alert.id)

    @staticmethod
    def attach_hold(db: Session, result_id: UUID, hold_id: UUID | None) -> None:
        """Link the gate's hold to the screening row that caused it."""
        if hold_id is None:
            return
        row = db.get(ScreeningResult, result_id)
        if row is not None and row.transaction_hold_id is None and row.context == "payment":
            row.transaction_hold_id = hold_id
            db.flush()

    @staticmethod
    def screen_after_bvn(db: Session, user: User) -> ScreeningResult | None:
        """Onboarding call site (``kyc_service`` after a BVN pass), behind
        ``aml_screening_enabled`` (default off). Commits its own row; any
        error is logged and swallowed so KYC is never affected."""
        try:
            if not screening_enabled(db):
                return None
            result = ScreeningService.screen_subject(
                db,
                subject_type="user",
                subject_id=str(user.id),
                context="onboarding",
                name=user.full_name,
                dob=user.date_of_birth,
                ids={"phone": user.phone} if user.phone else None,
                user_id=user.id,
            )
            db.commit()
            return result
        except Exception as exc:  # noqa: BLE001 - screening must never fail KYC
            db.rollback()
            log.error("aml_screening_onboarding_failed err=%s", type(exc).__name__)
            _ops_alert("screening_onboarding_failed", f"err={type(exc).__name__}")
            return None


def _raise_r13(
    db: Session, result: ScreeningResult, matches: list[ScreeningMatch], now: datetime
) -> AmlAlert:
    return AlertService.raise_alert(
        db,
        AlertCandidate(
            rule_code=R13_SCREENING_HIT,
            user_id=result.user_id,
            severity="high",
            # A payer retrying payments to the same listed recipient raises one
            # alert per day (each payment still gets its own hold and row).
            dedupe_key=_dedupe_key(result.subject_type, result.subject_id, matches)
            + (
                f":{result.user_id}:{now.date().isoformat()}" if result.context == "payment" else ""
            ),
            context={
                "screening_result_id": str(result.id),
                "subject_type": result.subject_type,
                "context": result.context,
                "match_count": len(matches),
                "list_types": sorted({m.list_type for m in matches}),
            },
        ),
        shadow=False,
        now=now,
    )


def _ops_alert(kind: str, detail: str) -> None:
    try:
        from app.workers.tasks.aml_tasks import ops_alert  # noqa: PLC0415

        ops_alert(kind, detail, hint="Check the screening provider and the watch list.")
    except Exception as exc:  # noqa: BLE001 - an alert never fails the caller
        log.warning("screening ops alert not sent kind=%s err=%s", kind, type(exc).__name__)
