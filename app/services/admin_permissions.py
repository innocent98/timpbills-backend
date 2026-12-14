"""Admin roles and permissions (AML plan 4.8). Default deny.

Permissions are strings enforced by ``require_permission`` (``app/api/deps.py``)
on every admin route. A permission that ends in ``.request`` lets a role ask for
an action that needs a second person's approval (``.approve`` is the other half);
approvals land in the approvals PR, the strings are defined here so the matrix
reads as one table.
"""
from __future__ import annotations

from app.db.models.admin_user import AdminRole

# Every permission that exists, with the plan's matrix row it comes from.
ALL_PERMISSIONS: frozenset[str] = frozenset({
    "users.view",                 # view users (masked PII) and full PII (never BVN)
    "users.edit",                 # edit name, email, phone; resend verification
    "users.restrict",             # restrict, suspend
    "users.reactivate.request",   # ask to reactivate or close (needs a second approver)
    "users.reactivate.approve",
    "tx.view",                    # transactions, refunds list, overview, notes, flags
    "tx.requery",
    "tx.export",
    "payments.hold",              # hold, release, block a payment
    "funds.hold",                 # hold funds in a wallet; ask for and approve a card unfund
    "cards.read",                 # a user's virtual cards and card payment reports (C8)
    "cards.freeze",               # hold or lift a card for compliance; see why a card is held
    "refund.trigger",             # manual refund up to the threshold
    "refund.request",             # ask for a refund (support)
    "refund.large.request",       # refund above the threshold (needs approval)
    "refund.large.approve",
    "aml.work",                   # alerts, cases, attachments
    "aml.export",                 # STR / CTR data
    "aml.rules.request",
    "aml.rules.approve",
    "reports.view",               # transfer reports, notes, contact
    "reports.resolve",
    "recall.decide",              # hold funds or decide a recall
    "settings.view",
    "settings.limits.request",
    "settings.limits.approve",
    "anchor.view",
    "anchor.retry",               # retry transfer, acknowledge drift
    "admins.manage",              # create, role, deactivate, reset 2FA (ask for it)
    "admins.approve",             # approve a role change, super-admin creation, 2FA reset
    "audit.view",                 # whole audit log
    "audit.view_own",             # only your own actions
    "approvals.view",
    "approvals.view_own",
    "approvals.break_glass",      # approve your own request with a written reason (N2)
    # Business customers (business plan 4.4, Task B5)
    "business.view",              # queue and profile; screening details need business.review
    "business.review",            # claim, request changes, reject, screening decisions, documents
    "business.approve",           # approve a business with no PEP officer (sends it to Anchor)
    "business.suspend",           # suspend and reactivate a business
    "business.approve_pep",       # approve a business with a PEP officer directly
    "business.approve_pep.request",  # ask a second person to approve a PEP business
    "business.approve_pep.approve",
    # Broadcast notifications (spec 2026-12-14): super admins only.
    "broadcasts.manage",          # compose, test, submit, cancel
    "broadcasts.approve",
})

_S, _C, _U, _F = AdminRole.superadmin, AdminRole.compliance, AdminRole.support, AdminRole.finance

PERMISSIONS: dict[AdminRole, frozenset[str]] = {
    _S: frozenset({
        "users.view", "users.edit", "users.restrict", "users.reactivate.request",
        "users.reactivate.approve",
        "tx.view", "tx.requery", "tx.export", "payments.hold", "funds.hold",
        "cards.read", "cards.freeze",
        "refund.trigger", "refund.large.request", "refund.large.approve",
        "aml.work", "aml.export", "aml.rules.request", "aml.rules.approve",
        "reports.view", "reports.resolve", "recall.decide",
        "settings.view", "settings.limits.request", "settings.limits.approve",
        "anchor.view", "anchor.retry", "admins.manage", "admins.approve",
        "audit.view", "audit.view_own", "approvals.view", "approvals.view_own",
        "approvals.break_glass",
        "business.view", "business.review", "business.approve", "business.approve_pep",
        "business.approve_pep.approve",
        "business.suspend",
        "broadcasts.manage", "broadcasts.approve",
    }),
    _C: frozenset({
        "users.view", "users.restrict", "users.reactivate.request", "users.reactivate.approve",
        "tx.view", "payments.hold", "funds.hold", "cards.read", "cards.freeze",
        "aml.work", "aml.export", "aml.rules.request",
        "reports.view", "reports.resolve", "recall.decide",
        "settings.view", "settings.limits.request",
        "anchor.view", "audit.view", "audit.view_own", "approvals.view", "approvals.view_own",
        "business.view", "business.review", "business.approve",
        "business.suspend",
        "business.approve_pep.request", "business.approve_pep.approve",
    }),
    _U: frozenset({
        "users.view", "users.edit",
        "tx.view", "tx.requery", "refund.request", "cards.read",
        "reports.view", "reports.resolve",
        "anchor.view", "audit.view_own", "approvals.view_own",
        "business.view",
    }),
    _F: frozenset({
        "tx.view", "tx.requery", "tx.export",
        "refund.trigger", "refund.large.request", "refund.large.approve",
        "settings.view", "settings.limits.request",
        "anchor.view", "anchor.retry", "audit.view_own", "approvals.view", "approvals.view_own",
    }),
}


def holds_approve_permission(role: AdminRole) -> bool:
    """True for a role that can approve other people's requests. Creating such an
    account is itself approval-gated: otherwise one admin could mint a second
    identity and approve their own requests with it."""
    return any(p.endswith(".approve") for p in PERMISSIONS.get(role, frozenset()))


def has_permission(role: AdminRole, permission: str) -> bool:
    return permission in PERMISSIONS.get(role, frozenset())
