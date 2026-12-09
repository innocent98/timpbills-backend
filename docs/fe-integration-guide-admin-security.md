# FE integration guide: admin security (audit log first; roles, 2FA and approvals added by later PRs)

Every body below is copied from a real response captured on 2026-12-09 against the **running app on a scratch local Postgres**, as a throwaway test admin (`capture.admin@example.com`, placeholder). Files: `docs/fe-integration-captures/aml-admin-local/audit-log/NN-*.json`, produced by `docs/fe-integration-captures/aml-admin-local/capture_audit_log.py` (re-run it to re-derive any claim). Edits to the captures: the CSRF token value is replaced by `<csrf-token>`; session cookies are never stored. All names, emails and ids are placeholders. **Nothing here was captured on staging** (needs Adebayo's typed permission and a staging test admin); see the verification table.

Base path: `/api/v1`. Envelope on every response: `{success, data, error, request_id}`; errors are `error: {code, message, details}`.

## 1. What this is (in the console's terms)
Every admin action is now written to a tamper-evident log. The console gets a read-only **Audit log** screen with filters and a "verify chain" button. Nothing the console does changes: existing requests behave as before, with the additions in section 4.

## 2. Endpoints

### `GET /admin/audit-log` (session cookie; read only)
Query (all optional): `actor` (admin id), `action`, `target_type`, `target_id`, `from`, `to` (ISO datetimes, inclusive), `limit` (1 to 200, default 50), `offset`. Newest first.

Capture `08-audit-log-filter-target.json` (`?target_type=user&target_id=<uuid>`, first item shown, list trimmed):
```json
{
  "success": true,
  "data": {
    "items": [
      {
        "id": 185,
        "occurred_at": "2026-12-09T17:04:46.631231+00:00",
        "actor": {
          "id": "37002c27-e112-462f-8249-d2ba3dbc2dd2",
          "email": "capture.admin@example.com",
          "role": "superadmin"
        },
        "action": "user.update",
        "target_type": "user",
        "target_id": "fd1ddad9-73ef-4eb4-a7a8-27f99e6ebb72",
        "before": { "full_name": "C** U**~dc6e02" },
        "after": { "full_name": "C** R**~195ead" },
        "reason": "customer asked via support ticket",
        "approval_id": null,
        "ip_address": "127.0.0.1",
        "user_agent": "python-httpx/0.27.2",
        "request_id": "5986b27b4c9549a099c4b4e0fbf2831f",
        "prev_hash": "f308aa4f4d8e22c5bcdae7e78783cbccce9e9474dd118648261a853776851d27",
        "row_hash": "d774ff3779da4e48a8bf58bd019c2675a00273107ef450669e32cf2aa154086d"
      }
    ],
    "total": 2,
    "limit": 50,
    "offset": 0
  },
  "error": null,
  "request_id": "f06a6e749bc248f285abc17a1887ae36"
}
```
Failed login rows (`11-audit-log-failed-logins.json`, `?action=admin.login_failed&limit=2`), two rows: the first for a known admin email, the second for an unknown email:
```json
{ "id": 182, "actor": null, "action": "admin.login_failed", "target_type": "admin",
  "target_id": "37002c27-e112-462f-8249-d2ba3dbc2dd2", "before": null,
  "after": { "email": "c***@e***.com~bc2c99" }, "reason": "invalid_credentials", "approval_id": null, "...": "..." }
{ "id": 181, "actor": null, "action": "admin.login_failed", "target_type": "admin",
  "target_id": null, "before": null,
  "after": { "email": "n***@e***.com~3d8fe4" }, "reason": "invalid_credentials", "approval_id": null, "...": "..." }
```
(`...` marks fields trimmed here for length: `occurred_at`, `ip_address`, `user_agent`, `request_id`, `prev_hash`, `row_hash`, present in the capture.)

Bad filter, `?actor=not-a-uuid` (`09-audit-log-bad-actor.json`), HTTP 400:
```json
{ "success": false, "data": null,
  "error": { "code": "INVALID_FILTER", "message": "actor must be an admin id", "details": null },
  "request_id": "..." }
```
No session, HTTP 401 (`15-audit-log-without-session.json`): `error: {"code": "ADMIN_AUTH_REQUIRED", "message": "Admin auth required", "details": null}`.

### `GET /admin/audit-log/verify` (session cookie; 6 calls per minute)
Query: `limit` (1 to 1,000,000; default 10,000 = the most recent rows). Intact chain, HTTP 200 (`10-audit-log-verify.json`):
```json
{ "success": true, "data": { "ok": true, "first_break_id": null, "checked": 185 }, "error": null, "request_id": "3661f59e157b47aca179b1f1d39b2d2f" }
```
Broken chain (`12-audit-log-verify-after-tamper.json`; produced by switching the guard trigger off in the scratch database and editing the newest `user.update` row, then restored, see `13-...`): HTTP 200 as well, **a break is a normal 200 response, not an error**:
```json
{ "success": true, "data": { "ok": false, "first_break_id": 185, "checked": 185 }, "error": null, "request_id": "a32b0867859e4e7e978b503850ba6dae" }
```
`checked` is the number of rows examined up to and including the first break. `first_break_id` is the edited row, or the row after a deleted one.

## 3. Field notes and traps
| Trap | Detail |
|---|---|
| `actor` is `null` for failed logins | The actor is unauthenticated. Show "Not signed in" and use `target_id` (the admin whose email was tried; `null` when the email does not exist) |
| Names, emails, phones are masked in `before` / `after` | Format `a***@e***.com~3f2a1b`, `***567~3f2a1b`, `A** O**~3f2a1b`. Show as is. The `~xxxxxx` tag is a keyed fingerprint; the console must not try to decode it |
| `before` / `after` are `null` for some actions | `admin.login`, `admin.logout`, `user.view` carry no before/after. Present-but-null, not absent |
| `ip_address`, `user_agent`, `request_id` can be `null` | Not for requests that came through the API, but treat as nullable |
| `id` is a number, not a UUID | Sort by `id` desc (same as the default order); `occurred_at` is ISO with timezone |
| Free-text `reason` has emails and 7+ digit numbers replaced by `[email]` / `[number]` | The server scrubs them; show as returned |
| Filters are exact match | `action` needs the full string, e.g. `user.update` |

Actions you will see: `admin.login`, `admin.login_failed`, `admin.login_blocked`, `admin.logout`, `user.view`, `user.update`, `user.resend_verification`, `refund.trigger`, `transaction.requery`, `transaction.requery_result`, `anchor.book_transfer_retry`, `anchor.drift_acknowledge`, `transfer_report.resolve`. (Verified live in this capture: `admin.login`, `admin.login_failed`, `admin.logout`, `user.view`, `user.update`. The others are verified by automated tests only: see the table below.)

## 4. Changes to existing admin requests
- **`PATCH /admin/users/{id}`** accepts a new **optional** `reason` (string, 3 to 500 chars). Send it from the edit form; it is stored in the audit log. Existing requests without it still work. A too-short `reason` is the usual 422 `VALIDATION_ERROR`. Capture `05-user-update-with-reason.json` (200, same user-detail payload as before).
- **`GET /admin/users/{id}`** now records a `user.view` row on every successful open (200 shape unchanged, `04-user-detail-view.json`). Opening the list does not.
- **Everything that writes now fails together with its audit row.** If the audit write fails the action does not happen and the request returns a 500 (generic server error). Show the standard "something went wrong, nothing was changed" message, not a partial success.
- Login, logout and error codes are unchanged (`02-login-wrong-password.json`: 401 `ADMIN_INVALID_CREDENTIALS`; `14-logout.json`: 200 `{"logged_out": true}`).

## 5. UX instructions for the console
1. Audit log screen: table of `occurred_at`, actor (or "Not signed in"), action, target, reason; row click opens a before/after diff. Filters for actor, action, target, date range. Page with `limit`/`offset` and show `total`.
2. A "Verify chain" button calling `/audit-log/verify`. On `ok: false` show a red banner naming `first_break_id` and tell the user to contact the engineering lead; do not retry in a loop (6 per minute limit; a 429 means wait).
3. Never display masked tags as if they were identifiers; they are for matching by engineers only.

## 6. Verification table
| Behaviour | Status |
|---|---|
| List, filters, bad filter, 401, verify ok, verify broken then restored, login ok/failed, logout, `user.view`, `user.update` with reason | **verified live** (local app, scratch Postgres, 2026-12-09) |
| Database refuses UPDATE, DELETE, TRUNCATE (`16-db-guard-trigger.txt`) | **verified live** with psql on the scratch Postgres |
| `admin.login_blocked`, `user.resend_verification`, `refund.trigger`, `transaction.requery` and `_result`, `anchor.book_transfer_retry`, `anchor.drift_acknowledge`, `transfer_report.resolve` rows | **not exercised live** (needs Anchor, providers and seeded money rows); verified by `tests/api/test_admin_audit_log.py` only. Row shapes for these are not captured |
| 500 when the audit write fails | **not exercised live**; verified by tests that force the failure. The exact 500 body is the app's generic server-error envelope, not captured |
| 429 on `/audit-log/verify` | **not exercised live**; limit declared in code (6 per minute) |
| Anything on staging | **not run** (needs Adebayo's typed permission and a staging test admin) |
| Roles, 2FA, approvals | not part of this PR |
