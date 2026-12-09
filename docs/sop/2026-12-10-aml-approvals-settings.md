# SOP: Two-person approvals, settings write path and limits from settings (AML plan Task 4, 2026-12-10)

> Status: **PR open to `develop`, not merged.** Branch `feature/aml-approvals-settings`, **stacked on `feature/aml-admin-2fa` (PR #106)**, which is stacked on #105 and #104; merge in that order. Migration `202612170001` (after `202612160001`). Nothing in production or staging was touched.

## What shipped
A maker-checker for risky admin actions, an admin-writable settings registry, and customer transfer limits and the refund threshold read from settings instead of constants. A manual refund above NGN 50,000, a settings change, a role change, creating a super admin, finance or compliance admin, and a 2FA reset are now **requests** that a second admin approves. Defaults are identical to the old constants, so nothing changes for customers until someone approves a change.

## Why
Plan N2, N8 and Review Focus 3: one admin could refund any amount, change limits (there was no write path at all), make another super admin or switch off someone's 2FA alone. The limits were hard-coded in `outbound_limit_service`.

## How
- **Requests** (`admin_approvals`): the action and its payload are frozen with a SHA-256 hash; approve re-checks the hash, the 24 h expiry, the approver's permission for that action, and that the approver is not the admin the action is about. The requester cannot approve (403 `APPROVAL_SELF_APPROVE`) except by **break-glass**: super admin only, setting `maker_checker_break_glass_enabled` on, written reason of at least 20 characters; audited as `approval.break_glass`, flagged `self_approved`, listed by `?self_approved=true`. A partial unique index allows one identical pending request; the row is locked `FOR UPDATE` on approve and reject, so two approvers at once execute the action once.
- **Execution** runs with the **approver** as actor and writes its own audit row carrying `approval_id`. The row is marked `executed` before the executor runs, in the same transaction: the refund and admin executors commit internally, and that one commit carries the state, so a row can never be stranded as `approved` (Opus review M2; a test simulates a failure after the executor's commit).
- **Settings** (`AppSettingAdminService`, `EDITABLE_SETTINGS`): type, min, max, choices and ordering (per transfer not above per day) are validated when written and again when an approval executes. Readers (`setting_bounds.read_bounded_decimal`) re-check on read and fall back to the default on a garbage or out-of-range stored value, so a script-edited row cannot 500 every transfer or switch a limit off. `OutboundLimitService.limits_for` is now an instance method on a 60 s per-instance cache; a change applies to customers within about a minute.
- **Refunds**: the endpoint logic moved to `admin_manual_refund_service` (guards unchanged, including the Sogo in-flight guard merged from develop). Above `refund_approval_threshold` (strict `>`) it returns 202; the approver's approval re-runs every guard and the amount check. An already-refunded transaction stays an idempotent 200 and never opens a second request.
- **Admin changes**: role change, creating an admin whose role holds any `*.approve` permission (super admin, finance, compliance) and 2FA reset go through approval. Approving a 2FA reset ends the admin's sessions. Creating a **support** admin and deactivating still apply at once. Finance and compliance gained `approvals.view_own` so a requester can find their request in `/approvals/mine`.
- **Step-up** (`require_step_up`) guards approve, settings write, role change, admin creation and request creation.
- **Expiry**: hourly Celery task `expire_admin_approvals` marks stale pending requests expired (with an audit row, actor none); approving a stale one also expires it.
- **Alternatives rejected.** Letting the executor run after the approval commit (a crash would strand the row); per-key locks for the ordering rule (two concurrent changes can leave per-tx above per-day for a moment; harmless, the limit check uses the smaller); a keyed payload hash (it only guards a naive DB edit; a DB attacker can rewrite both).

- **Fix, 2026-12-09 (`fix/admin-create-approval-dedupe`): duplicate privileged-admin requests.**
  - **Bug:** found live on staging. Asking twice to create the same super admin, finance or compliance admin returned a second 202, not 409.
  - **Cause:** the payload hash covered `password_hash`, which the endpoint salts on every call, so no two requests ever hashed alike and the pending-duplicate index never matched.
  - **The hash:** `ActionSpec.unhashed_fields` leaves salted values out. `admin.create_privileged` sets `{"password_hash"}`, so the hash, and approve's tamper check, still cover `email`, `full_name` and `role`.
  - **One pending create per lowercased email:** `_super_validate` refuses a second one, even with a different name or role, because it could only fail at approval.
  - **Storage is unchanged:** no migration, and the payload still stores only the argon2 hash.
  - **Not covered:** two requests sent at the very same instant with different names or roles could both pass the validate check. Identical ones are still stopped by the unique index, and approving the second would fail `ADMIN_EMAIL_IN_USE`.
  - **Old rows:** pending creates made before this fix keep their old hash, which covered every field. Approve accepts either hash, the new one or the old full one (the stricter of the two), so they stay approvable after deploy. A repeat of one of them is caught by the email check.
  - **Tests:** `tests/services/test_admin_approval_service.py` (dedupe, case, other role, after reject and withdraw, payload keeps only the hash, tamper check still covers role, old-hash row approvable); `tests/api/test_admin_settings.py::test_asking_twice_to_create_the_same_privileged_admin_is_409`. Live captures in `docs/fe-integration-captures/aml-admin-local/admin-create-dedupe/`.

## What's involved
| Area | Path |
|---|---|
| Model, migration | `app/db/models/admin_approval.py`, `alembic/versions/202612170001_admin_approvals.py` |
| Services | `admin_approval_service.py`, `admin_approval_actions.py`, `app_setting_admin_service.py`, `admin_manual_refund_service.py`, `setting_bounds.py`, `admin_manage_errors.py` |
| Endpoints | `admin_approvals.py`, `admin_settings.py`; changed `admin.py` (refund), `admin_security.py` (create, role change) |
| Permissions | `admin_permissions.py` (`admins.approve`, `approvals.break_glass`, `holds_approve_permission`) |
| Limits | `outbound_limit_service.py` |
| Worker | `app/workers/tasks/admin_tasks.py`, beat entry `expire-admin-approvals-hourly` in `celery_app.py` |
| Tests | `tests/services/test_admin_approval_service.py`, `tests/services/test_outbound_limits_from_settings.py`, `tests/api/test_admin_settings.py`, `tests/pg/test_admin_approval_race.py`, route table updates in `tests/api/test_admin_permissions.py` and `test_admin_audit_log.py` |
| FE guide, captures | `docs/fe-integration-guide-admin-security.md` section 9; `docs/fe-integration-captures/aml-admin-local/approvals/` (42 files), `capture_approvals.py` |

## Verification
- Local, touched files only: ruff clean; `tests/api/test_admin_*`, `tests/services/test_admin_*`, outbound limit and settings tests, and the Postgres race tests (428 passed). The ten plan tests all exist and pass.
- Mutation checks (each made the named test fail): removing the self-approval check, the row lock, the hash check, the expiry check, the approver-permission check, the partial unique index, and the executed-before-executor ordering.
- Migration `202612170001`: one head, upgrade, downgrade, upgrade on a fresh Postgres.
- Live capture against the running app (scratch Postgres and Redis): 42 responses, see the FE guide's verification table (two are prepared by editing the scratch stores and are marked).
- Opus review (independent, read only): no High; two Medium both fixed (approver roles can be created only through approval; executed state rides the executor commit); Low fixed: bad stored settings fall back, requester re-checked at approve, per-action approve permission test widened. CI is the authority for the full suite.

## Operate / roll back
No new env. Run the migration; the beat schedule picks up the expiry task. Roll back by reverting the PR and `alembic downgrade -1` (drops `admin_approvals`; pending requests are lost, executed changes stay). Limits revert to the constants once the settings rows are removed or the code reverts (`DELETE FROM app_settings WHERE key LIKE 'outbound_limit_%' OR key = 'refund_approval_threshold'`).

## Follow-ups
- Super-admin and approver-role creation stores a password chosen by the requester; the requester can enrol its 2FA first. Replace with an invite or setup link (needs email delivery).
- Reactivating a deactivated super admin is refused (no approval path). Reject has no step-up (low risk). With break-glass off, one super admin can deactivate the only other one.
- `refund.request` for support is not wired; `aml_sla_*` settings arrive in Task 8; `aml_engine_mode` is listed but nothing reads it yet.
- 2FA review leftovers: lost step-up under parallel refresh, `revoke_all` not audited, next-step code blocking, unused `ADMIN_SESSION_TTL_SECONDS`.
