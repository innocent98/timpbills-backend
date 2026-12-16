"""Reasons a business review gives, in two lists that never mix (Task B5).

* ``CHANGE_REASONS``: shown to the customer when compliance (or Anchor's
  "re-enter information") asks for changes. Neutral on purpose: tipping off is
  forbidden, so no text here mentions screening, sanctions, PEP, AML, alerts,
  cases or investigations, and none uses a dash (user facing copy).
* ``REJECT_REASONS``: internal only, stored on the verification event and the
  admin audit row. The customer of a rejected business sees one fixed neutral
  sentence (``REJECTED_MESSAGE``), whatever the internal reason was.

``tests/business/test_business_admin.py`` pins both rules.
"""

from __future__ import annotations

from typing import Any

CHANGE_REASONS: dict[str, str] = {
    "DOCUMENT_NOT_ACCEPTED": "A document could not be accepted. Please upload a clear and complete copy.",
    "DETAILS_DO_NOT_MATCH": "Some details do not match our records. Please check them and submit again.",
    "REGISTRATION_DETAILS": "We could not confirm the registration details. Please check the registration number and date.",
    "OFFICER_DETAILS": "Some details for a director or owner are missing or incorrect.",
    "OWNERSHIP_DETAILS": "Please check the ownership shares of the business.",
    "ADDRESS_DETAILS": "We could not confirm the business address. Please check it or upload a recent proof of address.",
    "OTHER_DETAILS": "Please review your business details and submit again.",
}
# Anchor's ``reenter_information`` (Task B4): its own text stays internal.
PARTNER_CHANGE_REASON = "OTHER_DETAILS"

REJECT_REASONS: frozenset[str] = frozenset(
    {
        "not_eligible",
        "registration_not_confirmed",
        "documents_not_genuine",
        "identity_not_confirmed",
        "screening_match",
        "fraud_suspected",
        "other",
    }
)
REJECTED_CODE = "BUSINESS_NOT_APPROVED"
REJECTED_MESSAGE = "We are unable to approve this business profile."


def customer_reasons(status: str, codes: list[str] | None) -> list[dict[str, Any]]:
    """What ``GET /businesses/me`` shows under ``review_reasons``."""
    if status == "rejected":
        return [{"code": REJECTED_CODE, "message": REJECTED_MESSAGE}]
    if status != "changes_requested":
        return []
    return [{"code": c, "message": CHANGE_REASONS[c]} for c in codes or [] if c in CHANGE_REASONS]
