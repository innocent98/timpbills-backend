# SOP: Admin audit log, hash-chained and append-only (AML plan Task 1, 2026-12-10)

> Status: **PR open to `develop`, not merged** (PR #104, branch `feature/aml-admin-audit-log`, which replaces the closed #96). Migration `202612140001`. Staging and production change only when this is merged and deployed; nothing in production was touched while building it.

## What shipped
Every admin write, admin login, logout and failed login, and every view of a user's detail page now leaves a row in a tamper-evident table, `admin_audit_log`, written in the same database transaction as the action. Nobody (including the app's own database role, see Follow-ups) can edit or delete a row through normal paths, and `GET /api/v1/admin/audit-log/verify` proves the chain is intact.

## Why
Anchor and the CBN Baseline Standards (5.9) ask for a tamper-proof audit trail of user and system activity. Before this, only manual refunds and requeries left a row (on the transaction); user edits, retries, drift acknowledgements, report resolutions and every login left a log line or nothing (audit A1 in `docs/research/2026-12-10-aml-admin-audit.md`).

## How
- **Hash chain.** Each row stores `prev_hash` and `row_hash` = sha256 over the previous hash plus a canonical JSON of every other column. Editing a row changes its hash; deleting a row breaks the next row's `prev_hash`. `verify_chain` walks the table in batches of 1,000 and reports the first break.
- **Append-only.** A Postgres trigger raises `admin_audit_log is append-only` on UPDATE, DELETE and TRUNCATE. It is created by the migration and, for test schemas, by the model's DDL listeners (same SQL; the migration carries its own copy because migrations stay frozen).
- **Linear under concurrency.** `AdminAuditService.record` flushes the caller's pending writes, takes `pg_advisory_xact_lock`, reads the last hash, inserts, and never commits. The caller commits, so the row lives or dies with the action. Handlers call `record` as the last step before their own `commit()` so the lock is held only for the commit.
- **Atomic with the action.** If `record` raises, the handler rolls back and re-raises: the user edit, refund, retry, acknowledgement or resolution did not happen. Exceptions, each deliberate:
  | Case | Behaviour | Why |
  |---|---|---|
  | Resend verification email | audit row committed first, then the email is sent | an email cannot be rolled back |
  | Requery | audit row (`transaction.requery`) committed before the provider call, outcome row (`transaction.requery_result`) in the final commit | the shared reconcile path commits money internally; an audit-first row means a requery can never run unrecorded. If the process dies mid-requery there is a start row and no result row |
  | Login | audit row committed before the session is minted | a session must not exist for an unrecorded login |
  | Logout | session deleted first, audit row best effort (logged on failure) | revoking must never be blocked by an audit failure |
  | User detail view | audit row committed after the read | the read has no side effect to roll back |
- **PII.** Before and after JSON goes through `_sanitize`: email, phone, full name, address and date of birth are stored masked (`a***@e***.com~3f2a1b`, `***567~3f2a1b`, `A** O**~3f2a1b`). The 6 character tag is an HMAC under a server pepper derived from `SECRET_KEY`, so a copy of the table alone cannot confirm a guessed value. BVN, NIN, passwords, PINs, OTPs, tokens, secrets and account or card numbers are refused outright (`AuditPiiError`, matched on any token of the key, so `user_bvn` and `new_password` are refused too). Free-text reasons are scrubbed of emails and runs of 7 or more digits. Client-supplied values (request id, IP, user agent) are truncated to their column sizes so an oversized header can never make the audit insert fail.
- **Failed logins.** Actor is `null` (nobody authenticated); the targeted admin, when the email exists, is the target; the typed email is stored masked; the password is never stored. `admin.login_blocked` is the same for a disabled admin with a correct password.
- **Actions recorded:** `admin.login`, `admin.login_failed`, `admin.login_blocked`, `admin.logout`, `user.view`, `user.update` (optional new `reason` field on `PATCH /admin/users/{id}`), `user.resend_verification`, `refund.trigger`, `transaction.requery`, `transaction.requery_result`, `anchor.book_transfer_retry`, `anchor.drift_acknowledge`, `transfer_report.resolve`.
- **Alternatives rejected.** A DB-wide audit trigger on every table (cannot know the admin actor, and loses the reason); an event queue written after commit (an audit failure would no longer stop the action); holding the chain lock for the whole request (long provider calls would serialise all admin writes and invite deadlocks).

## What's involved
| Area | Path |
|---|---|
| Model and trigger SQL | `app/db/models/admin_audit_log.py` |
| Service (record, verify, masking) | `app/services/admin_audit_service.py` |
| Read endpoints | `app/api/v1/endpoints/admin_audit.py` (`GET /admin/audit-log`, `GET /admin/audit-log/verify`, 6 per minute) |
| Wired routes | `app/api/v1/endpoints/admin.py`, `admin_auth.py`, `app/services/admin_service.py` |
| Schema | `app/schemas/admin_user_update.py` (optional `reason`) |
| Migration | `alembic/versions/202612140001_admin_audit_log.py` |
| Tests | `tests/services/test_admin_audit_service.py`, `tests/api/test_admin_audit_log.py`, `tests/pg/test_admin_audit_trigger.py` (and `tests/pg/conftest.py`: the audit table is never truncated) |

## Verification
- Unit and API tests on SQLite: the fixture table walks every admin write route (a new write route without an audit case fails `test_fixture_table_covers_every_admin_write_route`); one rollback test per write route when `record` raises; login and logout rows; tamper and deleted-row detection; PII masking and refusal; batching.
- Postgres (`tests/pg/`): the trigger blocks UPDATE, DELETE and TRUNCATE; 30 concurrent inserts from 3 sessions keep one linear chain with no fork; a JSONB and timestamptz round trip keeps the chain valid.
- Migration round trip (upgrade, downgrade, upgrade) on a scratch Postgres 16, plus the downgrade refusing when the table holds rows.
- Live captures from the running app on a scratch Postgres: `docs/fe-integration-captures/aml-admin-local/audit-log/` (see the FE guide). Not run on staging: that needs Adebayo's explicit yes and a staging test admin.
- Opus whole-diff review: findings and how each was handled are in the PR description and the ledger.

## Operate / roll back
- Deploy: the migration is additive (new table, function, two triggers). No setting, no env var.
- Verify after deploy: `GET /api/v1/admin/audit-log/verify` returns `ok: true`.
- Roll back the code: revert the PR; the table stays (harmless, and it holds history). Downgrade refuses to drop a non-empty table by design; archive the rows and drop it by hand if ever required.
- An authorised, deliberate edit cannot be done through the app. A break found by `verify` means someone with database owner rights changed data: treat it as an incident.

## Follow-ups
| Item | Why it is not in this PR |
|---|---|
| **Separate database owner for the audit table** | The trigger stops the app and any normal session, but the table's owner can `DISABLE TRIGGER`, replace the guard function or drop the table. Fix: create the table and function under a separate role, grant the app role only SELECT and INSERT. Needs Adebayo's call on database roles in production (infra, not code). |
| **Off-database anchor for the chain head** | Deleting the newest rows, or rewriting rows and recomputing every later hash, is invisible to `verify` alone. Plan follow-up: copy the head (id and hash) off the server nightly and compare it in `verify`. |
| Role check on the audit endpoints | Added with RBAC (Task 2); today any signed-in admin can read the log. |
| Reason required on user edits | The optional `reason` field is in; making it mandatory changes the front-end contract, so it waits for the console work. |
| Views of alert and case details | Those screens do not exist yet (Tasks 7 and 8). |
