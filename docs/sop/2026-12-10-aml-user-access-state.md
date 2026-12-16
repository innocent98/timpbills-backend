# SOP: User access states (restrict, suspend, reactivate, close) (AML plan Task 5a, 2026-12-10)

> Status: **PR open to `develop`, not merged** (branch `feature/aml-user-access-state`, stacked on #111 until it merges). Migration `202612200001` (off `202612170001`). Nothing in production was touched while building it.

## What shipped
Compliance and super admins can now stop a rogue user from the back office:
**restrict** (money out blocked, sign-in and money in kept), **suspend** (no sign-in, every session revoked now, money out blocked), **reactivate**, **close** (terminal), and **revoke sessions**. Lifting a state that was set for an AML-class reason, and closing any account, need a second admin's approval. Every change is in a history table and the audit log, and the customer gets a neutral push and email (switchable off with a written reason).

## Why
Anchor requires a real admin back-office before live access: suspend or reactivate users and stop rogue users (plan section 4.1). Before this the only lever was `is_active`, which account deletion owns: `cancel_deletion` would have silently undone a suspension (audit D2).

## How
- **A new state, separate from `is_active`.** `users.access_state` (`active | restricted | suspended | closed`), `access_reason_code`, `access_changed_at`, `access_changed_by`; history in append-only `user_access_events` (from, to, reason code, internal note, notify flag and reason, actor, approval id, case id).
- **Sign-in gate (suspended, closed): 403 `ACCOUNT_SUSPENDED`.** One helper, `ensure_can_sign_in`, is called after the credential check on every token mint: password login, refresh, PIN login, biometric login, phone OTP verify (signup and migration), the deprecated OTP verify, and the first PIN set. `get_current_user` calls it for every bearer token, so a token minted by any path we missed is still useless. A global exception handler maps `AccountSuspended` to the 403 envelope.
- **Money-out gate (restricted, suspended, closed): 423 `ACCOUNT_RESTRICTED`.** `WalletService.raise_if_spend_locked`, which bills (both rails), gift cards, betting, P2P and bank transfers already call before any money moves, now reads `users.access_state` first and raises `AccountRestricted` (a `WalletSpendLocked` subclass, so every existing handler catches it; `spend_locked_error` maps it).
- **Deviation from the plan, on purpose: no `SpendLockReason.compliance`.** The plan put the compliance lock into `wallets.spend_locked`. That column holds one reason, and `credit()` rewrites it to `over_cap` when a credit lands over the cap, after which a KYC upgrade clears it: a compliance lock could be erased by a deposit plus a KYC upgrade. Reading the state from the user row makes Review Focus 2 hold by construction: a KYC upgrade cannot clear it, and lifting it never touches an `over_cap` lock (which simply stays if still due).
- **P2P.** A suspended or closed user cannot be looked up or paid (recipient filter). A restricted user still receives.
- **Account deletion** is refused unless `active` (423 for restricted, 403 for suspended or closed). `cancel_deletion` flips `is_active` only, so it cannot undo a suspension.
- **Two-person rule (N8).** Reason codes `kyc_failure` and `customer_request` may be lifted by one admin; every other code (including `other`, fail safe) needs approval. The need is **sticky**: if any change since the user was last active used an AML-class reason, lifting needs approval even if the current reason is `customer_request` (closes a one-person lift by re-suspending with a softer reason; found by the automated security review). Closing always needs approval. Approvals are `user.reactivate` and `user.close` in the Task 4 inbox; the payload freezes the state, reason and change time, so a change in between makes approval fail with `APPROVAL_STALE`.
- **Need to know.** The reason code, notes and history are on `GET /admin/users/{id}/access` (`users.restrict`: compliance and super admin). User list and detail show only `access_state`. Approval rows of these two types are shown with `summary`, `reason` and `decision_reason` set to null and `redacted: true` to an admin without `users.restrict` (finance has `approvals.view`).
- **Notifications after commit only.** Direct actions notify after their commit; approved actions queue the notice through a new `ExecContext.after_commit` hook that `approve()` runs after its commit. Closing reuses the "on hold" copy (plan 4.9 has no close text).
- **No break-glass on a lift or a close.** `ActionSpec.allow_break_glass=False` for `user.reactivate` and `user.close`: a super admin cannot approve their own request (403 `BREAK_GLASS_NOT_ALLOWED`), so two people always decide. Super admin still has `users.reactivate.request` so they can raise one.
- **Close says why.** `POST /close` needs a `reason_code` from the list; it is stored in the approval payload as `close_reason`, shown in the approval summary, and recorded on the close event and audit row (not the old held reason, and not a `customer_request` default).
- **Evidence is kept.** The 30-day deletion anonymiser (`app/workers/tasks/account_tasks.py`) skips any user who is not `active`, so a hold placed during the grace window keeps the KYC and contact records.
- **No PIN setup while held.** Email and phone verify refuse to hand out a PIN setup token, and `set_pin_first_time` refuses before writing anything, for a suspended or closed user.
- **Step-up** (fresh TOTP within 5 minutes) on restrict, suspend, reactivate, close and revoke-sessions.
- Rejected: reusing `is_active` (deletion owns it); a deferred "unsuspend at" timer (lifting is a human decision); notifying inside the approval transaction (a rollback would have told the user they were active again).

## What's involved
| Area | Path |
|---|---|
| State enum, model columns | `app/db/models/_enums.py` (`UserAccessState`), `app/db/models/user.py` |
| History model | `app/db/models/user_access_event.py` |
| Service | `app/services/user_access_service.py` |
| Customer refusals | `app/services/user_access_errors.py`, `app/middleware/error_handler.py` |
| Sign-in gates | `app/api/deps.py` (`get_current_user`), `app/services/auth_service.py`, `pin_service.py`, `biometric_service.py` |
| Money-out gate | `app/services/wallet_service.py` (`AccountRestricted`, `raise_if_spend_locked`), `app/services/anchor_money_errors.py` |
| P2P, deletion | `app/services/p2p_recipient_service.py`, `app/services/account_deletion_service.py`, `app/api/v1/endpoints/account.py`, `users.py` |
| Approvals | `app/services/admin_approval_service.py` (`after_commit`, redaction), `admin_approval_actions.py`, `admin_permissions.py` |
| Admin endpoints | `app/api/v1/endpoints/admin_user_access.py`; list filter and fields in `admin.py`, `admin_service.py` |
| Customer `/auth/me` | `access_state` field (`app/schemas/user_update.py`, `auth.py`) |
| Notifications | `notification_service.py` (`account_restricted`, `account_suspended`, `account_reactivated`), templates `app/integrations/email/templates/files/account_*.{txt,html}` |
| Migration | `alembic/versions/202612200001_user_access_state.py` |
| Deletion anonymiser | `app/workers/tasks/account_tasks.py` |
| Tests | `tests/services/test_user_access_service.py`, `tests/api/test_admin_user_controls.py`, `tests/workers/test_anonymize_deleted_accounts.py`, `tests/services/test_biometric_revocation.py`, `tests/api/test_email_verify_pin_setup_token.py`, plus one restricted test per money path in `test_bills_spend_lock.py`, `test_gift_cards_purchase.py`, `test_p2p_send.py`, `test_bank_send.py`, and suspended tests in `test_pin_login.py`, `test_biometric_login_endpoints.py`; route tables in `test_admin_permissions.py`, `test_admin_audit_log.py` |

## Verification
- Plan tests: restricted user refused on bill, gift card, P2P and bank; still receives (wallet credit and P2P inbound); suspended refused on password, PIN and biometric sign-in, refresh and any token; tokens revoked at once (Redis refresh keys, `tokens_revoked_at`, biometric key); over-cap lock survives a lift; KYC upgrade does not clear a restriction; `cancel_deletion` does not reactivate; deletion refused unless active; AML reactivation needs approval (self-approval refused, stale request refused, sticky across a softer re-suspend); `notify=false` needs a reason; audit failure rolls the change back; customer copy has no AML words or dashes.
- Local, bounded: the touched test files (all green), ruff on touched files, Semgrep ERROR scan clean, migration upgrade, downgrade, upgrade on a fresh scratch Postgres, and the downgrade refusing while any user is not active.
- Live captures against the running app (scratch Postgres and Redis): `docs/fe-integration-captures/aml-admin-local/user-access/`, documented in `docs/fe-integration-guide-admin-security.md` section 11.
- Opus adversarial review (fresh context) of the first commit: 8 findings. Fixed: reason laundering (sticky approval), revoke-sessions step-up, anonymiser skipping held users, no break-glass on lift or close, close reason recorded, PIN setup gate. Accepted: no Anchor freeze yet (Task 5b), gate-to-debit race (below).

## Operate / roll back
- Deploy: additive migration (enum, four columns with default `active`, one table, a partial index). No env var, no setting.
- Stop a user now: `POST /admin/users/{id}/suspend` (or `restrict`) with a reason code. The Anchor freeze follows automatically (Task 5b, `docs/sop/2026-12-10-aml-anchor-freeze.md`).
- Roll back: revert the PR. The downgrade refuses while any user is not `active` (dropping it would put a suspended person back in business); reactivate them first.

## Follow-ups
| Item | Note |
|---|---|
| Anchor freeze on suspend, unfreeze on reactivate, frozen-state reconcile | Done in Task 5b (`feature/aml-anchor-freeze`, `docs/sop/2026-12-10-aml-anchor-freeze.md`) |
| Mobile handling of `ACCOUNT_SUSPENDED`, `ACCOUNT_RESTRICTED`, `access_state` banner | Task 12 (mobile) |
| Admin console screens | FE-2 in the marketing repo |
| Paying out a closed account's balance | Needs the finance request plus approval flow (plan 4.1), later task |
| Race window | Accepted: `raise_if_spend_locked` reads `access_state` without a lock, and the Paystack bill debit locks only the wallet, so a restriction landing in that gap lets one in-flight payment through. On Anchor the gate runs inside the per-user lock. The transaction gate (Task 6b) re-checks inside the money path |
| Redis refresh keys after an approved close | Approved closes set `tokens_revoked_at` and the state gate refuses every token, but the Redis refresh keys are not deleted (the after-commit hooks are sync). Harmless today; tidy when the hooks gain async support |
| Held users and deletion | A held user past the 30-day grace stays un-anonymised until lifted; ops should look at the `anonymize: skipped ... held` log line |
