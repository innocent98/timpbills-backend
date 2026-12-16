"""The business verification state machine (business plan 4.1).

One table of allowed moves and one function that makes a move. Every move
writes an append only ``business_verification_events`` row in the caller's
transaction; an illegal move raises ``IllegalBusinessTransition`` and writes
nothing. Admin moves also write the chained admin audit row; that is the admin
service's job (Task B5), not this module's.

    draft ─submit─► submitted ─claim─► in_review ─┬─ request changes ─► changes_requested ─resubmit─► submitted
                                                  ├─ reject ─► rejected (final)
                                                  └─ approve ─► kyb_submitted ─► awaiting_documents ⇄ (upload)
                                                                     ├─► kyb_manual_review
                                                                     ├─► kyb_rejected ─► in_review
                                                                     └─► verified ─► active
    verified, active, under_review ⇄ suspended ; active ─► under_review (B18)
    any state before verified ─► rejected (confirmed sanctions) ; any ─► closed
"""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.db.models._enums import BusinessActorType
from app.db.models._enums import BusinessStatus as S
from app.db.models.business import Business
from app.db.models.business_verification_event import BusinessVerificationEvent

_KYB = (S.kyb_submitted, S.awaiting_documents, S.kyb_manual_review)

ALLOWED: dict[S, frozenset[S]] = {
    # ``rejected`` from any state before verification is the confirmed
    # sanctions path (Task B6); reviewers reject from ``in_review`` only.
    S.draft: frozenset({S.submitted, S.rejected}),
    S.submitted: frozenset({S.in_review, S.rejected}),
    S.in_review: frozenset({S.changes_requested, S.rejected, S.kyb_submitted}),
    S.changes_requested: frozenset({S.submitted, S.rejected}),
    S.rejected: frozenset(),
    # Anchor's answers. ``reenter_information`` goes back to the customer.
    S.kyb_submitted: frozenset(
        {
            S.awaiting_documents,
            S.kyb_manual_review,
            S.kyb_rejected,
            S.verified,
            S.changes_requested,
            S.rejected,
        }
    ),
    S.awaiting_documents: frozenset(
        {
            S.kyb_submitted,
            S.kyb_manual_review,
            S.kyb_rejected,
            S.verified,
            S.changes_requested,
            S.rejected,
        }
    ),
    S.kyb_manual_review: frozenset(
        {S.awaiting_documents, S.kyb_rejected, S.verified, S.changes_requested, S.rejected}
    ),
    # Compliance decides after Anchor refuses: fix it (back to review) or reject.
    S.kyb_rejected: frozenset({S.in_review, S.rejected}),
    S.verified: frozenset({S.active, S.suspended}),
    S.active: frozenset({S.suspended, S.under_review}),
    S.under_review: frozenset({S.active, S.suspended}),
    # A lift returns a business to where it was suspended from.
    S.suspended: frozenset({S.active, S.verified, S.under_review}),
    S.closed: frozenset(),
}
# Any state may close, except closed itself.
for _state in S:
    if _state is not S.closed:
        ALLOWED[_state] = ALLOWED[_state] | {S.closed}

# States in which the owner may edit the profile, officers and documents.
EDITABLE = frozenset({S.draft, S.changes_requested})
# After verification an edit is allowed but sends the business back to review (B18).
EDITABLE_AFTER_VERIFICATION = frozenset({S.active, S.under_review})
# States in which a business is receiving money (Task B8 reads this).
RECEIVING = frozenset({S.active, S.under_review})
KYB_IN_FLIGHT = frozenset(_KYB)


class IllegalBusinessTransition(Exception):
    def __init__(self, from_status: str, to_status: str) -> None:
        super().__init__(f"{from_status} -> {to_status} is not allowed")
        self.from_status, self.to_status = from_status, to_status


def can_move(from_status: str, to_status: S) -> bool:
    return to_status in ALLOWED.get(S(from_status), frozenset())


def transition(
    db: Session,
    business: Business,
    to_status: S,
    *,
    actor_type: BusinessActorType,
    actor_user_id: uuid.UUID | None = None,
    actor_admin_id: uuid.UUID | None = None,
    reason_code: str | None = None,
    note: str | None = None,
) -> BusinessVerificationEvent:
    """Move ``business`` and record it. Flushes nothing; the caller commits."""
    from_status = business.status
    if not can_move(from_status, to_status):
        raise IllegalBusinessTransition(from_status, to_status.value)
    business.status = to_status.value
    event = BusinessVerificationEvent(
        business_id=business.id,
        from_status=from_status,
        to_status=to_status.value,
        actor_type=actor_type.value,
        actor_user_id=actor_user_id,
        actor_admin_id=actor_admin_id,
        reason_code=reason_code,
        note=note,
    )
    db.add(event)
    return event


def record_creation(db: Session, business: Business, *, user_id: uuid.UUID) -> None:
    db.add(
        BusinessVerificationEvent(
            business_id=business.id,
            from_status=None,
            to_status=S.draft.value,
            actor_type=BusinessActorType.user.value,
            actor_user_id=user_id,
        )
    )
