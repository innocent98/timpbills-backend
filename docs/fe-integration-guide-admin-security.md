# FE integration guide: admin security (audit log, roles, 2FA and sessions, approvals and settings)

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

## 6. Roles, permissions and admin management (added by the RBAC PR)
Captures are in `docs/fe-integration-captures/aml-admin-local/rbac/` (NN-name.json, request and response verbatim; passwords are generated per run and shown as `<generated per run>`, CSRF tokens as `<csrf-token>`; identities are `@rbac.example.com` placeholders).

**Four roles:** `superadmin`, `compliance`, `support`, `finance`. Every admin that existed before this PR stays `superadmin`. The role is read from the database on every request, so a role change or deactivation applies on the admin's very next call (no sign-out needed).

### `GET /admin/me` (any signed-in admin)
Call it right after login and on every page load; drive menus and buttons from `permissions`, never from `role`. Captures `08-me-superadmin.json`, `10-me-support.json`, `13-me-finance.json`, `18-me-compliance.json`.
```json
{"success": true, "data": {"admin": {"id": "<uuid>", "email": "boss@rbac.example.com", "full_name": "Boss Admin", "role": "superadmin"},
 "permissions": ["admins.manage", "aml.export", "..."], "mfa_enrolled": false}, "error": null, "request_id": "<id>"}
```
`permissions` is a sorted list of strings (superadmin has 26 in this PR). `mfa_enrolled` is **always `false` until the 2FA PR**: do not build a gate on it yet.

### Permission denied: 403 `ADMIN_FORBIDDEN`
Any admin route the role may not use answers (captures `11-support-refund-forbidden.json`, `12-support-admins-forbidden.json`, `14-finance-users-forbidden.json`):
```json
{"success": false, "data": null, "error": {"code": "ADMIN_FORBIDDEN", "message": "Your role does not allow this action", "details": {"permission": "refund.trigger"}}, "request_id": "<id>"}
```
Not signed in is still 401 `ADMIN_AUTH_REQUIRED` and a disabled admin 403 `ADMIN_DISABLED`; tell `ADMIN_FORBIDDEN` apart by `error.code`, not by status. Each denial is written to the audit log (`admin.permission_denied`, `target_id` = the permission); repeated denials of the same permission by the same admin are written 5 times a minute, then once as `{"throttled": true}`.

### Which role may call what (as built)
| Permission | superadmin | compliance | support | finance | Routes |
|---|---|---|---|---|---|
| `users.view` | yes | yes | yes | no | users list, user detail, notifications |
| `users.edit` | yes | no | yes | no | `PATCH /users/{id}`, resend verification |
| `tx.view` | yes | yes | yes | yes | overview, transactions list and detail, refunds list |
| `tx.requery` | yes | no | yes | yes | requery |
| `refund.trigger` | yes | no | no | yes | manual refund |
| `anchor.view` | yes | yes | yes | yes | anchor lists |
| `anchor.retry` | yes | no | no | yes | book-transfer retry, drift acknowledge |
| `reports.view` / `reports.resolve` | yes | yes | yes | no | transfer reports |
| `audit.view` | yes | yes | no | no | whole audit log, verify |
| `audit.view_own` | yes | yes | yes | yes | audit log filtered to your own actions |
| `admins.manage` | yes | no | no | no | `/admins` |

The rows are the permissions enforced by routes in this PR; `/me` lists more (AML, approvals, settings) that later PRs enforce. Hide a button when the permission is missing, but still handle 403.

### Contact details hidden for roles without `users.view`
Finance can open transactions and Anchor screens but not the user pages, so **every admin response** returns customer emails and phones as **`null`** for any role without `users.view` (today: finance). This is applied centrally to all `/admin` JSON responses, so it holds for screens added later too. Rule: any key whose name contains `email` or `phone` (`email`, `phone`, `user_email`, `user_phone`, nested, in lists) is `null`; booleans such as `email_verified` and `phone_verified` are kept. Keys are always present; render "Hidden" for `null`, never "no email on file". `full_name` is still returned.

Finance, `GET /transactions/{reference}` (`contact-masking/01-finance-tx-detail-contact-hidden.json`, `data.user`, verbatim):
```json
{"id": "384bec62-04d0-41be-9b6e-c484ce5d7e6a", "full_name": "Demo Customer", "email": null, "phone": null, "kyc_tier": 0, "wallet_balance": "0.00", "created_at": "2026-12-09T21:02:35.368713+00:00"}
```
Support sees the same object with the real values (`04-support-tx-detail-contact-shown.json`). Finance on `/anchor/drifts` gets `"user_email": null` (`02`).

**Admins are not masked.** Objects that describe an admin keep their email when they sit near the top of the response:
- the signed-in admin under `admin` (`GET /me`, `03-finance-me-own-email-shown.json`, and the login response);
- an audit `actor`;
- an approval's `requested_by` / `decided_by`;
- `actor_admin_email` in a transaction event's `context`.

Email-shaped keys deeper inside audit `before`/`after` are `null` for these roles.

**Non-JSON for these roles is refused:** a CSV or other non-JSON body is answered 403 `RESPONSE_NOT_MASKABLE` "This response cannot be shown to your role." (tests only, not captured live; no such route exists yet). An export endpoint will opt out once it masks its own columns.

### `GET /admin/audit-log` now depends on the role
Without `audit.view` (support, finance) the server returns only that admin's own rows and **ignores the `actor` filter** (capture `17-support-sees-only-own-audit-rows.json`: three rows, all the caller's). `/audit-log/verify` is 403 for them.

### `GET /admin/admins` (`admins.manage`; capture `09-admins-list.json`)
```json
{"items": [{"id": "<uuid>", "email": "a@x.com", "full_name": "A", "role": "support", "is_active": true, "last_login_at": null, "created_at": "2026-12-09T17:19:50.165713+00:00"}], "total": 6}
```
`last_login_at` is null until the first sign-in. No password hash or any secret is ever returned.

### `POST /admin/admins` (`admins.manage`, CSRF header; 201)
Body `{"email", "full_name", "role", "password"}`; password at least 12 characters; email is lower-cased. Response is the same item shape (`01-create-support-admin.json`). Errors:
| Case | Status and code | Capture |
|---|---|---|
| email already used (any letter case) | 409 `ADMIN_EMAIL_IN_USE`, message "An admin with that email already exists." | `04-create-admin-duplicate-email.json` |
| password under 12 characters | 422 `VALIDATION_ERROR` (`loc` `["body","password"]`; the submitted password is **not** echoed) | `05-create-admin-short-password.json` |
| role not one of the four | 422 `VALIDATION_ERROR`, message lists the four | `06-create-admin-bad-role.json` |
| role `superadmin`, `finance` or `compliance` (any role that can approve requests) | **changed in the approvals PR:** 202 with an approval request, see section 9 (`approvals/27-privileged-create-needs-approval.json`). The old 409 `SUPERADMIN_NEEDS_APPROVAL` now only comes from the service layer, never from this route. | `07-create-superadmin-refused.json` is the OLD behaviour (rbac captures, superseded) |

### `PATCH /admin/admins/{id}` (`admins.manage`, CSRF header)
Body: `role` and/or `is_active`, plus a required `reason` (3 to 500 characters). **Changing `role` now returns 202 with an approval request** (section 9, `approvals/25-role-change-needs-approval.json`); nothing changes until a second person approves. Deactivating (`is_active: false`) still applies at once and returns the item (`25-deactivate-admin.json`). `20-role-change.json` is the OLD 200 behaviour (superseded). Errors:
| Case | Status and code | Capture |
|---|---|---|
| unknown id | 404 `ADMIN_NOT_FOUND` | `21-role-change-unknown-admin.json` |
| your own id | 409 `CANNOT_MODIFY_SELF`, "You cannot change your own role or access." | `22-role-change-self-refused.json` |
| `reason` missing | 422 `VALIDATION_ERROR` (`loc` `["body","reason"]`, message "Field required") | `23-role-change-no-reason.json` |
| nothing to change | 400 `NO_FIELDS` | tests only |
| would remove the last active super admin | 409 `LAST_SUPERADMIN` | tests only |
| promote to `superadmin`, or switch a deactivated super admin back on | 409 `SUPERADMIN_NEEDS_APPROVAL` | `07-...` (create); the promote and reactivate cases are tests only |

### UX instructions for the console (roles)
1. Build the menu from `GET /admin/me` `permissions`. Show a clear "Your role does not allow this" message on `ADMIN_FORBIDDEN`; do not retry.
2. Creating a super admin, finance or compliance admin, and any role change, is a request: show "Sent for approval" with a link to the request (section 9), not "Created" or "Updated".
3. The role-change and deactivate forms must ask for a reason and warn "takes effect on their next request".
4. A user who is deactivated here may still hold a signed-in session until it expires; the next request is refused with 403 `ADMIN_DISABLED`. Session revocation arrives with the 2FA and sessions PR.

## 7. Two-factor sign-in, sessions and step-up (added by the 2FA PR)

Captures: `docs/fe-integration-captures/aml-admin-local/2fa/NN-*.json`, produced by `capture_2fa.py` against the running app on a scratch local Postgres, 2026-12-09. Edits to the captures: passwords, tokens, the secret, the otpauth URI, TOTP codes and recovery codes are replaced by `<...>` placeholders; ids and emails are placeholders on `example.com`. Error `code`/`message` strings are exact.

**What changes for the console.** Sign-in is now two steps for everyone. `POST /admin/login` no longer always signs you in: read `data.status`.

| `data.status` | Meaning | Console does |
|---|---|---|
| `mfa_enrol_required` + `enrol_token` | Password right, no authenticator yet (capture 01) | Show the set-up screen (below) |
| `mfa_required` + `challenge_token` | Password right, authenticator set up (capture 08) | Show a 6-digit code box, with a "use a recovery code" link |
| `ok` + `admin` + `csrf_token` | Signed in (only after step 2, or when 2FA is relaxed in a test environment) | Go to the dashboard |

No session cookie is set until the second step succeeds. The challenge token lives 5 minutes and is single use; the enrol token lives 15 minutes.

### 7.1 First sign-in: set up the authenticator
1. `POST /admin/login` returns `mfa_enrol_required` (01).
2. `POST /admin/2fa/enrol/start {"enrol_token"}` returns `{"secret", "otpauth_uri"}` once (02). Show a QR code of `otpauth_uri` and the `secret` as text. A second call to start replaces an unconfirmed secret (the old one stops working).
3. `POST /admin/2fa/enrol/confirm {"enrol_token", "code"}`. Wrong code: 401 `ADMIN_2FA_INVALID` "That code is not valid." (03). Right code: 200 signs the admin in (cookies set) and returns `data.recovery_codes`, **ten codes, shown once** (04, values redacted in the capture).
4. The same enrol token is spent after confirm: 401 `ADMIN_2FA_ENROL_EXPIRED` "Sign in again to set up two-factor." (06).

### 7.2 Every later sign-in
`POST /admin/login/2fa {"challenge_token", "code"}` or `{"challenge_token", "recovery_code"}`.
- Success 200: `{"status":"ok","admin":{...},"csrf_token"}` (10). A recovery-code sign-in also returns `recovery_codes_remaining` (17: `9`).
- Wrong code: 401 `ADMIN_2FA_INVALID` "That code is not valid." (09). The same message is used for an already-used code (16) and an already-used recovery code (18).
- Spent or unknown challenge: 401 `ADMIN_2FA_CHALLENGE_EXPIRED` "Sign in again to get a new code prompt." (14, 19). Send the user back to the password step.
- Five wrong codes lock the account: 423 `ADMIN_2FA_LOCKED` "Too many wrong codes. Try again in a few minutes." (20 is the fifth wrong code, 21 is the right code during the lock). **The lock grows:** the first lock is 15 minutes, and every further wrong code after a lock doubles it (30 min, 1 h, ... capped at 24 h) until one correct code clears the count. The message does not give the time; say "try again later or contact a super admin".
- Rate limits per IP: `/admin/login` 5 a minute, `/admin/login/2fa` 10 a minute; over the limit is a 429 (not captured live).

### 7.3 Step-up (fresh code for risky actions)
`POST /admin/2fa/step-up {"code"}` (needs the session cookie and the `X-CSRF-Token` header) returns `{"step_up_valid_seconds": 300}` (12); a wrong code is 401 `ADMIN_2FA_INVALID` (13). Wrong step-up codes count toward the same lockout as sign-in.
**No route requires step-up yet.** Routes that will need it return 403 `STEP_UP_REQUIRED` with `details: {"max_age_seconds": 300}`; when that arrives, open the code box, call step-up, and retry the original request once. This error is covered by tests only (not captured live, because no live route uses it yet).

### 7.4 Sessions
- Idle expiry 30 minutes of no requests, absolute limit 12 hours, at most 3 sessions per admin (a fourth sign-in signs the oldest out). Any of these ends with 401 `ADMIN_SESSION_EXPIRED` "Session expired" (24 shows the deactivated-admin case). On any 401 from an admin route, send the user to the sign-in screen.
- Deactivating an admin signs out all of that admin's sessions at once (22 to 24: `/me` 200, then `PATCH /admins/{id}` deactivate 200, then `/me` 401).
- The CSRF token is now **per session**: use the `csrf_token` returned by the step that signed you in; one from another session is refused (403 `CSRF_FAILED` "CSRF check failed", 07). The cookie value and the header must both equal it.
- `GET /admin/me` now returns the real `mfa_enrolled` (05: `true`).

### 7.5 Wrong passwords
Five wrong passwords on one account lock it for 15 minutes; during the lock even the right password returns the usual 401 `ADMIN_INVALID_CREDENTIALS`, so the console cannot tell a lock from a typo. **Not captured live** (covered by tests); say "Check your details or try again in 15 minutes" on every 401 at the password step.

### 7.6 UX the console must surface
1. **Show the ten recovery codes once, with a "I have saved these" tick before continuing; they cannot be shown again.** Tell the user to store them offline.
2. Show the remaining count after a recovery-code sign-in, and warn when it is 3 or fewer.
3. After first deploy every admin is signed out and must set up an authenticator; tell them before release.
4. Never store codes, secrets or tokens in local storage or logs; the tokens are one-time.
5. If `ADMIN_2FA_UNAVAILABLE` (503, "Two-factor is unavailable. Ask engineering to reset it.") appears, the stored secret cannot be read; show that message. Not captured live; tests only.

## 9. Approvals, settings and limits (added by the approvals PR)

### 9.1 What this is, in the console's terms
Some actions are too risky for one person. They become a **request** that a second admin approves or rejects. The request holds the exact action; the approver cannot change it, and an edited request is refused. A request expires after **24 hours**. Actions that become requests:

| Action | Where you start it | Who may ask | Who may approve |
|---|---|---|---|
| Manual refund above the threshold (default NGN 50,000) | `POST /admin/refunds/{reference}/trigger` | finance, super admin | finance holds `refund.large.approve` but **cannot approve a request they made**; super admin can approve |
| Change a setting (limits, refund threshold, switches) | `PUT /admin/settings/{key}` | finance, compliance, super admin | super admin |
| Change an admin's role | `PATCH /admin/admins/{id}` with `role` | super admin | a different super admin (never the admin concerned) |
| Create a super admin, finance or compliance admin | `POST /admin/admins` | super admin | a different super admin |
| Reset an admin's 2FA | `POST /admin/approvals` with `admin.reset_2fa` | super admin | a different super admin (never the admin concerned) |

Refunds at or below the threshold, creating a support admin, and deactivating an admin still happen at once.

### 9.2 Endpoints (cookie session, CSRF header on writes; writes also need a recent step-up)
| Endpoint | Permission | Notes |
|---|---|---|
| `GET /admin/approvals?status=&action_type=&requested_by=&self_approved=&limit=&offset=` | `approvals.view` (finance, compliance, super admin) | `status` is one of `pending approved rejected expired executed`; anything else is 400 `INVALID_STATUS`. `self_approved=true` lists break-glass approvals. Default `limit` 50. `37-approvals-self-approved-filter.json` |
| `GET /admin/approvals/mine` | `approvals.view_own` (support, finance, compliance, super admin) | Only requests you made. `08-finance-approvals-mine.json` |
| `GET /admin/approvals/{id}` | `approvals.view` | 404 for an unknown id |
| `POST /admin/approvals` | `approvals.view` + the action's own permission | For `setting.change`, `admin.role_change`, `admin.reset_2fa` only (`reason` 3 to 500). Refunds and admin creation start from their own routes. 201 with the request (`30-reset-2fa-request.json`); another action type is 422 `APPROVAL_UNKNOWN_ACTION` (`32-approvals-bad-action-type.json`) |
| `POST /admin/approvals/{id}/approve` body `{"reason"?: string, "break_glass"?: bool}` | the action's approve permission | Step-up required. 200 with the request, now `executed` (`13-boss-approves.json`) |
| `POST /admin/approvals/{id}/reject` body `{"reason": string}` | whoever could approve it, or the requester (withdraw) | `reason` 3 to 500, else 422 `VALIDATION_ERROR` (`16-boss-rejects-reason-too-short.json`). 200 (`17-boss-rejects.json`) |
| `GET /admin/settings` | `settings.view` | `01-finance-settings-list.json` |
| `PUT /admin/settings/{key}` body `{"value": string\|number\|bool, "reason": string}` | `settings.view` + the key's request permission | Step-up required. 202 with the request (`02-finance-sets-threshold.json`) |

**The request object** (every approvals endpoint returns this; it never contains the raw payload, only `summary`):
```json
{"id": "<uuid>", "action_type": "setting.change",
 "summary": {"setting": "refund_approval_threshold", "new_value": "60000.00"},
 "status": "pending", "reason": "Volume grew, raise the review line",
 "requested_by": {"id": "<uuid>", "email": "finance@approvals.example.com", "full_name": "Finance Capture"},
 "requested_at": "2026-12-09T18:33:26.445269+00:00", "expires_at": "2026-12-10T18:33:26.445269+00:00",
 "decided_by": null, "decided_at": null, "decision_reason": null,
 "self_approved": false, "executed_at": null,
 "you_can_approve": false, "you_can_reject": true}
```
`summary` differs per `action_type`: `setting.change` `{setting, new_value}`; `refund.large` `{reference, amount, allow_non_failed}` (`20-refund-large-needs-approval.json`); `admin.role_change` `{admin, from_role, to_role}` (`25-...`); `admin.create_privileged` `{email, full_name, role}` (`27-...`); `admin.reset_2fa` `{admin}` (`31-reset-2fa-approved.json`).

### 9.3 Field-nesting traps
- A request that needs approval returns **202** with `{"approval_required": true, "approval": {...request...}}` (settings, refunds, role change, admin creation). `POST /admin/approvals` and the approve and reject routes return the request object **directly in `data`** (no `approval` wrapper). Handle both shapes.
- A change that did not need approval (none of the registered settings today) would return 200 with `{"approval_required": false, "key", "before", "after"}`. Not exercised: every registered setting needs approval.
- The refund route returns **two shapes on 200**: the refund result `{"transaction_reference", "transaction_status", "refund_reference", "refund_amount", "was_created"}` (`19-refund-small-direct.json`) or the 202 above. Asking again after a large refund ran returns 200 with `"was_created": false` and **no new request** (`24-refund-large-after-executed.json`).
- Approving a 2FA reset also returns `"sessions_revoked": true|false` next to the request fields (`31-reset-2fa-approved.json`). If `false`, tell the approver the admin's old sessions may stay open until they expire.
- Money in settings and summaries is a **string** (`"60000.00"`), not a number.
- `you_can_approve` and `you_can_reject` are computed for the **viewer**. Use them to show or hide buttons; do not recompute from role. (Finance holds the refund approve permission yet sees `you_can_approve: false` on a request they made.)

### 9.4 Errors the console must handle (exact strings from the captures)
| Case | Status and code | Message | Capture |
|---|---|---|---|
| value not valid for the setting | 422 `SETTING_INVALID` | "Must be a number." / "Must be at least 1000." / "Cannot be above outbound_limit_per_day_tier0_2 (currently 200000.00)." (`details.key` holds the key). Captured before the 2026-12 key split: today the same message names `outbound_limit_per_day_tier0_1` or `outbound_limit_per_day_tier2` | `03`, `04`, `05` |
| unknown setting | 404 `SETTING_UNKNOWN` | "That setting does not exist." | `06` |
| role cannot do it | 403 `ADMIN_FORBIDDEN` | "Your role does not allow this action", `details.permission` names the permission | `07`, `10`, `11`, `22`, `33` |
| same request already waiting | 409 `APPROVAL_ALREADY_PENDING` | "The same request is already waiting for approval." | `12`, `21`; admin creation: `admin-create-dedupe/02`, `03`, `04` |
| request no longer pending | 409 `APPROVAL_NOT_PENDING` | "This request is already executed." (or `rejected`; `details.status`) | `14`, `18` |
| approving your own request | 403 `APPROVAL_SELF_APPROVE` | "A different admin must approve your request." | `28`, `34` |
| break-glass without a written reason | 422 `BREAK_GLASS_REASON_REQUIRED` | "Self-approval needs a written reason of at least 20 characters." | `35` |
| break-glass switched off | 403 `BREAK_GLASS_DISABLED` | "Self-approval is switched off. Ask a second approver." | `38` |
| request expired | 409 `APPROVAL_EXPIRED` | "This request has expired. Ask again." | `39` |
| step-up too old | 403 `STEP_UP_REQUIRED` | "Confirm with your authenticator code to continue" (`details.max_age_seconds`: 300) | `41` |
Also (tests only, not captured live): `APPROVER_IS_TARGET` 403 (approving a change to your own account), `APPROVAL_PAYLOAD_CHANGED` 409, `APPROVAL_STALE` 409 (the admin's role changed since the request), `APPROVAL_REQUESTER_INVALID` 409 (the requester was deactivated or lost the permission), `BREAK_GLASS_NOT_NEEDED` 409, `APPROVAL_PAYLOAD_INVALID` 422.


**Creating a privileged admin twice** (fixed in `fix/admin-create-approval-dedupe`; found live on staging, where the second ask returned another 202). `POST /admin/admins` for super admin, finance or compliance allows **one pending request per email**. While one is waiting, asking again returns 409 `APPROVAL_ALREADY_PENDING` with the message above, whether the body is identical (`admin-create-dedupe/02-same-request-again-409.json`), the email differs only in case (`03-different-case-email-409.json`), or the name or role differ (`04-same-email-other-role-409.json`). Once the request is rejected or withdrawn (`05-withdraw-request.json`, the requester's own reject), a new one is accepted with 202 (`06-new-request-after-withdraw-202.json`). Console: on this 409, link to the pending request in `/approvals/mine` instead of showing an error. The 202 response is unchanged (`01-create-finance-admin-202.json`); its `summary` never carries the password or its hash.

### 9.5 Break-glass (a super admin approving their own request)
Only a super admin, only when the setting `maker_checker_break_glass_enabled` is on, only with a written reason of at least 20 characters, sent as `{"break_glass": true, "reason": "..."}` on approve (`36-break-glass-ok.json`: `self_approved: true`). It is for the period when there is no second approver. It is recorded as a separate audit action, `approval.break_glass`, and listed by `GET /admin/approvals?self_approved=true`. Finance gets 403 `ADMIN_FORBIDDEN` on it (`33`).

### 9.6 Settings that exist
`GET /admin/settings` lists each with `key`, `description`, `type`, `value`, `default`, `is_default`, `min`, `max`, `choices`, `needs_approval`, `request_permission`, `pending_approval_id`, `updated_at`: `outbound_limit_per_tx_tier0_1`, `outbound_limit_per_day_tier0_1` (tiers 0 and 1, default 50000.00 each), `outbound_limit_per_tx_tier2`, `outbound_limit_per_day_tier2` (tier 2, default 100000.00 and 200000.00), `outbound_limit_per_tx_tier3`, `outbound_limit_per_day_tier3` (customer transfer limits, NGN). **Renamed 2026-12** (`feature/tier-limits-2026-12`): the shared `*_tier0_2` keys were split, so captures in this guide still show the old names; a stored `*_tier0_2` value moved to `*_tier2`, and a request still pending on an old key fails with `404 SETTING_UNKNOWN` when approved (reject it and ask again under the new key). `refund_approval_threshold`, `maker_checker_break_glass_enabled`, and `aml_engine_mode` (enum, default `off`, request permission `aml.rules.request`; the engine itself ships in a later PR). A limit change takes effect for customers **within about one minute** of approval (the app caches settings for 60 seconds). The per-transfer limit cannot be above the daily one for the same tier.

### 9.7 UX instructions for the console
1. Every 202 means "waiting for a second person": show a banner with the request and a link, never "saved". The old value stays in force; show it as current and the new one as "pending" (`pending_approval_id` on the settings list marks the key).
2. The approver screen shows `summary` and `reason` and the requester; hide Approve when `you_can_approve` is false and explain why (own request, or role).
3. Ask for a step-up code before the first approve or setting change; on `STEP_UP_REQUIRED` open the code prompt, then retry once (see section 7).
4. Break-glass is a separate, red, confirm-twice action with a mandatory reason field of at least 20 characters. Never offer it unless the viewer is a super admin and the request is theirs.
5. Show a refund as "sent for approval" when the response has `approval_required`; do not show a success toast.
6. An expired request shows as `expired`; the requester must ask again (a new request, not a reopen).
7. After approving a role change or a 2FA reset, tell the approver the admin's current sessions may stay open until they expire (a 2FA reset ends them at once: `sessions_revoked`).

## 11. User access: restrict, suspend, reactivate, close (added by the user access PR)

### 11.1 What this is, in the console's terms
Compliance and super admins can stop a customer:

| State | Customer can sign in | Customer can pay or send | Money in | Sessions |
|---|---|---|---|---|
| `active` | yes | yes | yes | normal |
| `restricted` | yes (the app shows a neutral banner) | **no**: 423 `ACCOUNT_RESTRICTED` | yes | kept |
| `suspended` | **no**: 403 `ACCOUNT_SUSPENDED` | no | **no**: the Anchor account is frozen, so bank transfers in bounce back to the sender (section 11.7) | all ended at once |
| `closed` | no | no | no (frozen at Anchor, section 11.7) | ended; final, cannot be lifted |

Restrict and suspend happen **at once** (stopping harm is never delayed). **Lifting** happens at once only when every change since the customer was last active used `kyc_failure` or `customer_request`; otherwise it becomes a `user.reactivate` request for a second admin. **Closing** is always a `user.close` request. Requests appear in the approvals inbox (section 9).

### 11.2 Endpoints (cookie session; CSRF header and a recent step-up on every write)
| Endpoint | Permission | Body | Result |
|---|---|---|---|
| `POST /admin/users/{id}/restrict` | `users.restrict` (compliance, super admin) | `{"reason_code", "note"?, "notify"?: true, "notify_off_reason"?, "case_id"?}` | 200 state block (`06-restrict-ok.json`) |
| `POST /admin/users/{id}/suspend` | `users.restrict` | same | 200 state block (`12-suspend-ok.json`) |
| `POST /admin/users/{id}/reactivate` | `users.restrict` (plus `users.reactivate.request` when it needs approval) | `{"note" (3 to 1000), "notify"?, "notify_off_reason"?}` | 200 state block (`26-reactivate-direct.json`) **or** 202 request (`19-reactivate-aml-needs-approval.json`) |
| `POST /admin/users/{id}/close` | `users.reactivate.request` (compliance, super admin) | `{"note" (3 to 1000), "reason_code" (required, from the list), "notify"?, "notify_off_reason"?}` | always 202 request (`30-close-needs-approval.json`) |
| `POST /admin/users/{id}/revoke-sessions` | `users.restrict` | `{"reason"}` (3 to 500) | 200 `{"user_id", "sessions_revoked": true}` (`28-revoke-sessions.json`); state unchanged |
| `GET /admin/users/{id}/access?limit=` | `users.restrict` | | state, internal reason, `lift_needs_approval`, the reason list, history newest first (`16-access-history.json`) |
| `GET /admin/users?access_state=restricted\|suspended\|closed\|active` | `users.view` | | the list, filtered; each item has `access_state` (`17-users-list-filter-suspended.json`); a bad value is 400 (`18-users-list-filter-invalid.json`) |
| `GET /admin/users/{id}` | `users.view` | | now has `access_state` and `access_changed_at` only (`10-support-user-detail-state-only.json`) |

`reason_code` is one of `fraud_suspected aml_alert mule_activity account_takeover sanctions_match law_enforcement_request anchor_request kyc_failure customer_request other` (also returned as `reason_codes` by the access endpoint, so the console does not hard-code it). `other` needs a `note`.

**State block** returned by restrict, suspend and a direct reactivate (`06-restrict-ok.json`, verbatim):
```json
{"user_id": "67951319-0f89-4b5f-a7e5-4cf4a8eae699", "access_state": "restricted",
 "access_changed_at": "2026-12-09T20:44:52.284302+00:00", "access_reason_code": "aml_alert",
 "access_changed_by": "108e4fc4-d437-4455-bb68-ee0702305c72"}
```
After a direct reactivate `access_reason_code` is `null`.

**History item** (`16-access-history.json`, verbatim, first event):
```json
{"id": "3e05c7b9-68d5-413f-89d2-5cf576aea8d4", "from_state": "restricted", "to_state": "suspended",
 "reason_code": "mule_activity", "note": "Linked to two reported accounts", "notify": true,
 "notify_off_reason": null, "actor_admin_id": "108e4fc4-d437-4455-bb68-ee0702305c72",
 "approval_id": null, "case_id": null, "created_at": "2026-12-09T20:44:52.577043+00:00"}
```

**Approval request** for a lift (`19-reactivate-aml-needs-approval.json`, `data.approval.summary`, verbatim):
```json
{"user_id": "67951319-0f89-4b5f-a7e5-4cf4a8eae699", "from_state": "suspended", "to_state": "active", "reason_code": "mule_activity"}
```
A close request (`30-close-needs-approval.json`, `data.approval.summary`, verbatim) carries the reason for closing in `close_reason`; `reason_code` is the reason the account was held, `null` for an active user:
```json
{"user_id": "ca32c9d0-9f08-4c75-b558-4950d52bab61", "from_state": "active", "to_state": "closed", "reason_code": null, "close_reason": "customer_request"}
```
Every request object now carries `"redacted": false|true` (section 11.3).

### 11.3 Field-nesting traps
- **Two different "status" fields.** `status` on user list and detail is the old `active | disabled | deleted` (account deletion); `access_state` is the admin state. A restricted user shows `"status": "active", "access_state": "restricted"` (`10`). Show `access_state` as the main badge.
- **Reason is need to know.** List and detail never carry the reason; only `GET /admin/users/{id}/access` does, and only for compliance and super admin (support: 403 `ADMIN_FORBIDDEN`, `11`). In the approvals inbox, `user.reactivate` and `user.close` requests seen by an admin without `users.restrict` (finance) come with `"redacted": true` and `summary`, `reason`, `decision_reason` all `null`. Show "Details restricted", never an empty card.
- Reactivate returns **200 with the state block or 202 with `{"approval_required": true, "approval": {...}}`**: branch on the status code. Use `lift_needs_approval` from the access endpoint to label the button ("Reactivate" or "Request reactivation").
- `access_changed_by` is an admin id, not an email.

### 11.4 Errors the console must handle (exact strings from the captures)
| Case | Status and code | Message | Capture |
|---|---|---|---|
| reason not in the list | 422 `ACCESS_REASON_INVALID` | "Pick a reason from the list." (`details.allowed` lists them) | `02` |
| `other` without a note | 422 `ACCESS_NOTE_REQUIRED` | "A note of at least 3 characters is required." | `03` |
| `notify: false` without a reason | 422 `NOTIFY_OFF_REASON_REQUIRED` | "Say why the customer is not told (at least 10 characters)." | `04` |
| role cannot do it | 403 `ADMIN_FORBIDDEN` | "Your role does not allow this action" (`details.permission`) | `05`, `11` |
| wrong state for the action | 409 `ACCESS_TRANSITION_NOT_ALLOWED` | "Cannot restrict a user who is restricted." / "Cannot reactivate a user who is active." (`details.access_state`) | `07`, `27`, `34` |
| approving your own lift | 403 `APPROVAL_SELF_APPROVE` | "A different admin must approve your request." | `21` |
| break-glass on your own lift or close (super admin too) | 403 `BREAK_GLASS_NOT_ALLOWED` | "This request always needs a different admin to approve it." | `31` |
| close without `reason_code` | 422 `VALIDATION_ERROR` | "Validation failed" (`details[0].loc`: `["body", "reason_code"]`) | `29` |
| step-up too old | 403 `STEP_UP_REQUIRED` | "Confirm with your authenticator code to continue" (`details.max_age_seconds`: 300) | `35` |
Tests only (not captured live): `INVALID_REASON_CODE` 422 "Choose a reason from the list." (a close `reason_code` not in the list), `REACTIVATION_NEEDS_APPROVAL` 409 (only reachable if the state changes between the check and the lift), `APPROVAL_STALE` 409 "The user's access changed since the request. Ask again." (the state changed after the request), `ACCESS_NOTE_TOO_LONG` 422, `USER_NOT_FOUND` 404.

### 11.5 What the customer sees (for the console's help text)
Push and email, neutral, never the reason: restricted "We have limited some actions on your account. You can still receive money. Please contact support to continue."; suspended or closed "Your account is on hold. Please contact support."; reactivated "Your account is active again. Thank you for your patience." The app gets 403 `ACCOUNT_SUSPENDED` "Your account is on hold. Please contact support." on sign-in (`15`, `33`) and on any call with an old token (`13`), and 423 `ACCOUNT_RESTRICTED` "Some actions on your account are limited. You can still receive money. Please contact support." on any payment (`09`). `/auth/me` carries `"access_state": "restricted"` (`08`). A suspended customer's refresh gets 401 `INVALID_TOKEN` because the refresh token was already revoked (`14`).

### 11.6 UX instructions for the console
1. Restrict and suspend: a dialog with the reason list, a note box (required for `other`), and a "Tell the customer" switch on by default; switching it off reveals a required "Why not" box (10 characters minimum). Say plainly that suspend signs the customer out everywhere now.
2. Never show reason codes, notes or history to support or finance; never put them in anything the customer could see.
3. After a 202, show "Sent for a second approval", not "Reactivated". The customer stays limited until someone else approves.
4. Closed is final: hide every action except viewing history. The close dialog needs the reason list too; show `close_reason` on the approval card.
7. Lifting and closing always need a second admin, even for a super admin: hide the break-glass option on `user.reactivate` and `user.close` requests.
5. Ask for the step-up code before the first write; on `STEP_UP_REQUIRED` prompt and retry once.
6. Say in the suspend dialog that money sent to the customer's account number will bounce back to the sender while they are suspended (section 11.7).

### 11.7 Anchor freeze while suspended or closed (added by the Anchor freeze PR, Task 5b)
**What it is.** When a customer is suspended or closed, the backend also freezes their bank account at Anchor (the partner bank). A frozen account cannot send money, and money sent **to** it is bounced back to the sender. When the customer is reactivated, the backend lifts the freeze, but only a freeze it placed itself. Restricting does **not** freeze (a restricted customer still receives money). The freeze runs in the background a second or two after the state change commits. It never delays or blocks the suspension: if Anchor is down, the customer is still suspended, the failure is stored and ops gets an alert, and a daily check (03:17) retries it.

**One new field, on `GET /admin/users/{id}/access` only** (compliance and super admin). Captured live (`docs/fe-integration-captures/aml-admin-local/anchor-freeze/04-access-after-suspend-frozen.json`):
```json
"anchor_freeze": {
  "frozen_by_us_at": "2026-12-09T21:49:24.953857+00:00",
  "last_error": null,
  "closed_by_deletion": false
}
```
After the approved reactivation (`08-access-after-reactivate-unfrozen.json`):
```json
"anchor_freeze": {
  "frozen_by_us_at": null,
  "last_error": null,
  "closed_by_deletion": false
}
```
And before any action (`02-access-before.json`) it has the same shape with `frozen_by_us_at: null`.

**Field traps.**
- `anchor_freeze` is **`null`** (not an object) when the customer has no Anchor bank account yet. Don't read its fields without checking.
- `frozen_by_us_at` is set **a moment after** the suspend response, not in it: the suspend response (`03-suspend-mule-activity.json`) has no `anchor_freeze` field at all. Re-read `/access` to see it.
- `last_error` is an internal code such as `"AnchorUnavailable:503"` (error type and status, never a message). Not captured live: no failure was forced against the sandbox; the value format is from `tests/services/test_anchor_frozen_reconcile.py::test_freeze_failure_still_suspends_and_alerts`.
- `closed_by_deletion: true` means the account was frozen by the account deletion flow; the freeze logic never touches those.
- No new error codes and no new endpoints: suspend, reactivate and the approval calls are unchanged (`03`, `06` 202, `07` 200).

**What Anchor shows** (read straight from the sandbox, `05-anchor-B-frozen.json`, trimmed): `"frozen": true, "freezeReason": "FRAUD", "freezeDescription": "aml_mule_activity"`. We send `FRAUD` for `fraud_suspected` and `mule_activity`, `OTHER` for every other reason, and the description is `aml_<reason_code>`: never the admin's note.

**UX instructions.**
1. On the access page, show "Bank account frozen at partner bank" with the time when `frozen_by_us_at` is set, and nothing when it is null.
2. If the customer is suspended or closed and `frozen_by_us_at` is still null **after about a minute**, or `last_error` is set, show a warning: "The bank account freeze has not taken effect yet. Ops has been alerted; the system retries daily." Don't offer a retry button (there is no endpoint for it).
3. Right after a suspend, re-fetch `/access` once after 2 to 3 seconds to show the freeze; don't poll in a loop.
4. If the account was frozen by someone else (for example in Anchor's dashboard), `frozen_by_us_at` stays null and ops gets an alert; reactivating will not lift that freeze. Nothing to show beyond the warning in point 2.

## 13. Transaction search, monitoring facts and CSV export (added by the transaction facts PR, Task 6a)

### 13.1 What this is, in the console's terms
Every transaction now has a small **facts** record: which way the money went (`in`, `out` or `internal`), **who was on the other side** (another Timpbills user, or a bank account), and, when the customer did it from the app, **which phone install, ip address and app build** it came from. The transactions screen can search by those, and staff with `tx.export` can download the current search as a CSV file. Facts are written with the transaction itself, so they are there for every new transaction. Older transactions get them from a one-off backfill (device, ip and build stay empty for those).

A bank account is never shown in full. The console sees the last four digits (`counterparty_mask`) and an opaque `counterparty_key` (`bank:<32 hex>`). The same bank account has the same key on every transaction, in or out and for any customer, so "show me everything with this account" is one filter. Staff can also type the full account number into the counterparty search: the backend turns it into the key and does not store what was typed.

Captures: `docs/fe-integration-captures/aml-admin-local/transaction-facts/NN-*.json` (local app, scratch Postgres and Redis, 2026-12-10, script `capture_transaction_facts.py` in the folder above). In that capture the customer's card top up (`01`) and every admin call are **live**. The bank transfer, P2P pair and inbound credit were **seeded server side** through `TransactionService`, which is the same call the money services make with the same counterparty arguments. Real P2P and bank transfers need the Anchor sandbox. The admin responses do not depend on how the row was made.

### 13.2 Endpoints (cookie session, as before)
| Call | Permission | Notes |
|---|---|---|
| `GET /api/v1/admin/transactions` | `tx.view` | existing list, new filters and three new item fields |
| `GET /api/v1/admin/transactions/{reference}` | `tx.view` | existing detail, new `facts` object |
| `GET /api/v1/admin/transactions/export` | `tx.export` (super admin, finance) | **new**: CSV of the same search, every page, newest first |

**New list filters** (all optional, combine with the existing `type`, `exclude_type`, `status`, `date_from`, `date_to`, `user_id`, `q`):

| Query param | Meaning |
|---|---|
| `amount_min`, `amount_max` | naira, inclusive, plain decimal string (`"1000"`, `"45000.50"`) |
| `direction` | `in`, `out` or `internal` (`internal` = moving a balance between our providers) |
| `counterparty` | a Timpbills user id, a full bank account number, or a `counterparty_key` copied from a detail |
| `device_id` | the app install id (roles with `users.view` only) |
| `ip` | an IPv4 or IPv6 address (roles with `users.view` only) |
| `references` | comma separated list, at most 50 |

**List item, new fields** (`03`, trimmed to one item):
```json
{
  "reference": "202612100912TMPBa89d49PBET61TKSA",
  "type": "bank_transfer",
  "status": "pending",
  "amount": "25000.00",
  "customer_name": "Ada Demo",
  "created_at": "2026-12-10T08:12:00.963707+00:00",
  "direction": "out",
  "counterparty_name": "CHI DEMO",
  "counterparty_mask": "******6789"
}
```
That item came from `GET /api/v1/admin/transactions?counterparty=<the full placeholder account number>` (`03`).

**Detail, new `facts` object.** A bank transfer (`08`):
```json
"facts": {
  "direction": "out",
  "counterparty_key": "bank:bbb80ded3a7f7cba3c42102ff8acd99c",
  "counterparty_name": "CHI DEMO",
  "counterparty_mask": "******6789",
  "device_id": null,
  "ip_address": null,
  "app_build": null,
  "app_platform": null,
  "source": "live"
}
```
A card top up the customer made from the app (`09`; the customer request is `01`):
```json
"facts": {
  "direction": "in",
  "counterparty_key": null,
  "counterparty_name": null,
  "counterparty_mask": null,
  "device_id": "0f8fad5b-d9cb-469f-a165-70867728950e",
  "ip_address": "127.0.0.1",
  "app_build": 11,
  "app_platform": "ios",
  "source": "live"
}
```
The same detail read by **finance** (no `users.view`, `18`): `device_id` and `ip_address` are `null`, everything else is the same.

Copying `counterparty_key` from an inbound credit's detail (`10`) into `?counterparty=` (`11`) lists every transaction with that bank account.

**CSV export** (`16`, `17`): status 200, headers `content-type: text/csv; charset=utf-8`, `content-disposition: attachment; filename="transactions-20261210-081201.csv"`, `cache-control: no-store`. First lines of `16-export-csv-superadmin.csv` (`?direction=out`):
```
reference,created_at,type,status,amount,fee,direction,customer_id,customer_name,counterparty_name,counterparty_mask,counterparty_key
202612100912TMPTa89d49RQRK181VJ5,2026-12-10T08:12:00.981056+00:00,p2p_sent,pending,1500.00,0.00,out,a89d493d-7019-4877-8cb1-8c9481cec252,Ada Demo,Bola Demo,,user:3a4a288f-1a39-4ec4-b3c0-aad9e9c1f52c
```
The file has no email, phone, device id, ip or full account number, for every role. A cell that would start with `=`, `+`, `-`, `@`, tab or carriage return gets a leading `'`, so a spreadsheet does not run it as a formula. Each download writes an audit row `tx.export` with the filters and the row count.

### 13.3 Field-nesting traps
- `direction`, `counterparty_name` and `counterparty_mask` sit **on the list item**. On the detail they are **inside `facts`**, together with `counterparty_key`, device, ip and build. The list has no `counterparty_key`.
- `facts` is **`null`** (not an object with nulls) for a transaction the backfill has not reached yet. On the list, the same case shows `direction: null`.
- `counterparty_key` is `null` for bills, gift cards, fees, rewards, card top ups and for old inbound credits (only the masked number was ever kept for those). Don't show a "find similar" link when it is null.
- `counterparty_mask` has one star per hidden digit (`******6789`). The customer-facing transaction meta for inbound credits uses `****6789`. Don't compare the two strings.
- `device_id`, `ip_address`, `app_build` and `app_platform` are filled only on rows **the customer themself started** in the app: money out (bills, transfers, gift cards, fees) and card top ups. The recipient's row of a P2P transfer, inbound bank credits, refunds and anything a background job creates have them `null`. `ip_address` is stored in canonical form (an IPv4-mapped IPv6 address becomes plain IPv4), the same form the `ip` filter uses.
- `source` is `live` (written with the transaction) or `backfill` (written later; device fields always null).
- `amount_min` and `amount_max` are **strings in the query**, compared inclusively.

### 13.4 Errors the console must handle (exact strings from the captures)
| When | Status | `error.code` | `error.message` |
|---|---|---|---|
| bad amount (`NaN`, negative, not a number, too large, more than 2 decimal places) (`12`) | 400 | `INVALID_FILTER` | `Invalid value for amount_min` (or `amount_max`) |
| bad direction (`13`) | 400 | `INVALID_FILTER` | `Invalid value for direction` |
| counterparty that is not a user id, account number or key (`14`) | 400 | `INVALID_FILTER` | `Invalid value for counterparty` |
| bad ip (`15`) | 400 | `INVALID_FILTER` | `Invalid value for ip` |
| more than 50 references, or one longer than 64 characters | 400 | `INVALID_FILTER` | `Invalid value for references` (**not captured live**: `tests/api/test_admin_transactions_search.py::test_filter_reference_list`) |
| finance searching by device or ip (`19`) | 403 | `FILTER_NOT_ALLOWED` | `Your role cannot search by device or ip address.` |
| export by a role without `tx.export` (support, compliance) (`20`) | 403 | `ADMIN_FORBIDDEN` | `Your role does not allow this action` (with `details.permission: "tx.export"`) |
| export of more than 10,000 rows | 422 | `EXPORT_TOO_LARGE` | `<n> transactions match. Narrow the filters to 10000 or fewer.` with `details: {"total": n, "max_rows": 10000}` (**not captured live**: needs 10,001 rows; `test_export_too_large_is_refused` lowers the cap) |

### 13.5 UX instructions for the console
1. Show the counterparty column as `counterparty_name` plus `counterparty_mask` when present ("CHI DEMO ******6789"). Never ask the backend for the full number; it will not give it.
2. On the transaction detail, when `facts.counterparty_key` is set, add a link "All transactions with this counterparty" that opens the list with `?counterparty=<counterparty_key>`.
3. The counterparty search box accepts a full account number, a user id, or a pasted key. Explain this in the placeholder text. A 400 `Invalid value for counterparty` means the text is none of those.
4. Hide the device and ip filters and columns for roles without `users.view` (finance). Calling them anyway gets 403 `FILTER_NOT_ALLOWED`.
5. Show the export button only for roles with `tx.export` (from `/me` permissions). On 422 `EXPORT_TOO_LARGE`, show the message and the total and ask the user to narrow the date range. The download is audited; say so next to the button ("Downloads are logged").
6. When `facts` is `null` or `source` is `backfill`, show "No device data for this transaction" rather than empty cells.

### 13.6 For the mobile app: send `X-Device-Id` (plan N14)
Send `X-Device-Id: <random UUID generated once per install, kept in secure storage>` on **every** request, next to the existing `X-App-Version` and `X-App-Platform`. It carries no personal data and is never used to sign in. The backend accepts 8 to 64 letters, digits, hyphens and underscores and silently drops anything else (underscores accepted since 2026-12-10, so the app's URL-safe ids pass unchanged; covered by a unit test, not by a new live capture). No new error codes, and nothing changes for an app that does not send it (its facts just have `device_id: null`). Captured live, request `01` (headers as sent, secrets as placeholders):
```json
{
  "Authorization": "Bearer <access-token>",
  "X-Device-Id": "0f8fad5b-d9cb-469f-a165-70867728950e",
  "X-App-Version": "1.2.8+11",
  "X-App-Platform": "ios",
  "X-Pin-Token": "<pin-token>",
  "Idempotency-Key": "<uuid>"
}
```
The response to `POST /api/v1/wallet/fund` is unchanged (200). The resulting transaction's facts are `09` above.

## 14. Holds, flags, notes and the user timeline (added by the transaction holds PR, Task 6b)

### 14.1 What this is, in the console's terms
Staff can now **stop money before it leaves**, in two ways:

- **Payment hold (hold a payment for review).** Compliance places a **payment review** on a customer, optionally only above an amount. From then on, every transfer or purchase that customer starts at or above that amount is **stopped before anything happens**: no transaction is created, nothing is debited, the provider is not called. A **hold** row appears in the holds queue with the customer, the rail (`p2p`, `bank`, or the purchase type such as `airtime`), the amount and the recipient. Staff then **release** it (the customer may send that exact payment once, within 24 hours) or **block** it (the same payment is refused for 24 hours). Ending the review stops new holds.
- **Wallet hold (hold an amount of money).** Staff put a fixed amount of a customer's balance on hold, for example while a wrongly sent transfer is recalled. That amount cannot be spent on any rail until the hold is released. The balance itself does not change.

Staff can also **flag** a transaction (`suspicious`, `review`, `customer_dispute`, `other`) and filter the transactions list by flag, add **notes** to a user, transaction, report or case (append only), and open a **timeline** for a user that merges their transactions, access changes, holds, notes, reports, KYC attempts and new devices, newest first.

The customer is never told why. They see "paused" or "on hold" in neutral words (section 14.7).

Captures: `docs/fe-integration-captures/aml-admin-local/transaction-holds/NN-*.json` (local app, scratch Postgres and Redis, 2026-12-10, script `capture_transaction_holds.py` in the folder above). **Everything in that capture is live**: real admin sign-ins (password and TOTP) as compliance, support and finance, and the customer's airtime purchases on a card-funded wallet with a fake bill provider. Purchases go through the same check as P2P and bank transfers. Only the users, the starting balance and the admin accounts were seeded. The **bank transfer** 423 body comes from `tests/api/test_bank_send.py::test_held_send_423_same_reference_on_resend_then_release` (printed as `HELD_423_JSON`), because a local bank send needs the Anchor sandbox.

### 14.2 Endpoints (cookie session; CSRF header and a recent step-up on every write)
| Call | Permission | Notes |
|---|---|---|
| `GET /api/v1/admin/holds` | `payments.hold` | the queue. `kind=payment\|wallet\|all` (default all), `status`, `user_id`, `limit`. Wallet items appear only for roles with `funds.hold`. Returns `pending_payment_holds` (count for a badge) |
| `GET /api/v1/admin/holds/{hold_ref}` | `payments.hold` | one payment hold, by `HLD...` reference or id |
| `POST /api/v1/admin/holds/{hold_ref}/release` | `payments.hold` | `{"reason": "...", "notify": true}` |
| `POST /api/v1/admin/holds/{hold_ref}/block` | `payments.hold` | `{"reason": "...", "notify": true}` |
| `POST /api/v1/admin/holds` | `payments.hold` | **places a payment review** (201): `{"user_id", "min_amount"?, "reason_code", "note"?, "case_id"?, "ends_at"?}` |
| `GET /api/v1/admin/payment-reviews` | `payments.hold` | `user_id`, `status=active\|ended` |
| `POST /api/v1/admin/payment-reviews/{review_id}/end` | `payments.hold` | `{"reason": "..."}` |
| `GET /api/v1/admin/wallet-holds` | `funds.hold` | `user_id`, `status`; returns `active_total` and the allowed `reason_codes` |
| `POST /api/v1/admin/wallet-holds` | `funds.hold` | 201. `{"user_id", "amount", "reason_code", "note"?, "case_id"?, "expires_at"?, "notify"?: true, "notify_off_reason"?}` |
| `DELETE /api/v1/admin/wallet-holds/{hold_id}` | `funds.hold` | JSON body `{"reason": "..."}` |
| `POST /api/v1/admin/transactions/{reference}/flag` | `payments.hold` | `{"flag_type", "reason", "clear"?: false}`; returns the transaction's flags |
| `GET /api/v1/admin/transactions?flagged=true\|false` | `tx.view` | existing list, new filter; every item gains `flagged` |
| `GET /api/v1/admin/transactions/{reference}` | `tx.view` | existing detail, new `flags` array |
| `POST /api/v1/admin/notes` / `GET /api/v1/admin/notes` | `tx.view` **plus** the target's own permission (user → `users.view`, transaction → `tx.view`, report → `reports.view`, case → `aml.work`) | `{"target_type", "target_id", "body"}`; list by `target_type` + `target_id` |
| `GET /api/v1/admin/users/{user_id}/timeline` | `users.view` | `limit` (default 100, at most 200). Hold items only for `payments.hold`, wallet holds only for `funds.hold`, reports only for `reports.view` |

Who has what today: `payments.hold` and `funds.hold` are super admin and compliance. Support and finance get 403 (`36`).

A review places a hold and the payment stops (`01`, then the customer's `02`). The queue (`05`), trimmed to one item:
```json
{"success":true,"data":{"items":[{"id":"6765d937-da3d-4900-bfde-34930f1da3c7","kind":"payment","reference":"HLDBD8E934E46BA5354","user_id":"97c274f1-435f-411b-a09e-a32e04b06988","rail":"airtime","amount":"2000.00","counterparty_key":"bill:7f187a5d460486d8b068234b0c6d2999","counterparty_name":null,"source":"payment_review","rule_code":null,"payment_review_id":"07b3078f-8880-4d55-a693-48db10d5f798","status":"pending","release_state":null,"created_at":"2026-12-10T08:48:40.952329+00:00","decided_at":null,"decided_by":null,"decision_reason":null,"notify":null,"release_expires_at":null,"release_used_at":null}],"pending_payment_holds":1},"error":null}
```
Release (`07`):
```json
{"success":true,"data":{"id":"6765d937-da3d-4900-bfde-34930f1da3c7","kind":"payment","reference":"HLDBD8E934E46BA5354","user_id":"97c274f1-435f-411b-a09e-a32e04b06988","rail":"airtime","amount":"2000.00","counterparty_key":"bill:7f187a5d460486d8b068234b0c6d2999","counterparty_name":null,"source":"payment_review","rule_code":null,"payment_review_id":"07b3078f-8880-4d55-a693-48db10d5f798","status":"released","release_state":"open","created_at":"2026-12-10T08:48:40.952329+00:00","decided_at":"2026-12-10T08:48:41.662147+00:00","decided_by":"2888b88b-badb-40fa-a411-702105bb345b","decision_reason":"Customer confirmed on a call","notify":true,"release_expires_at":"2026-12-11T08:48:41.662147+00:00","release_used_at":null},"error":null}
```
Place a wallet hold (`18`):
```json
{"success":true,"data":{"id":"a6f548ab-5307-493c-bf9e-eca7c076142a","kind":"wallet","user_id":"97c274f1-435f-411b-a09e-a32e04b06988","amount":"5000.00","reason_code":"transfer_recall","note":"Disputed incoming transfer","case_id":null,"notify":true,"status":"active","placed_by":"2888b88b-badb-40fa-a411-702105bb345b","created_at":"2026-12-10T08:48:42.311574+00:00","expires_at":null,"released_at":null,"released_by":null,"release_reason":null},"error":null}
```
Flag (`25`):
```json
{"success":true,"data":{"reference":"202612100948TMP97c274C0W5Q49FCQ","flags":[{"id":"061a1902-ef37-4549-8a90-bba19a59efd8","flag_type":"suspicious","reason":"Bought right after the review ended","set_by":"2888b88b-badb-40fa-a411-702105bb345b","created_at":"2026-12-10T08:48:42.566826+00:00","cleared_at":null,"cleared_by":null,"clear_reason":null}]},"error":null}
```
Timeline items (`34`, three of them):
```json
{"at":"2026-12-10T08:48:42.815648+00:00","kind":"note","id":"722868da-6d66-4b0d-aef5-44c08c1f3d15","author_id":"2888b88b-badb-40fa-a411-702105bb345b","body":"Called the customer"}
{"at":"2026-12-10T08:48:42.311574+00:00","kind":"wallet_hold","id":"a6f548ab-5307-493c-bf9e-eca7c076142a","amount":"5000.00","status":"released","reason_code":"transfer_recall"}
{"at":"2026-12-10T08:48:42.043272+00:00","kind":"payment_hold","reference":"HLD0564ACB9EF26A738","rail":"airtime","amount":"2000.00","status":"blocked","source":"payment_review"}
```

### 14.3 Field-nesting traps
- **Two kinds share the queue.** `kind: "payment"` items have `reference`, `rail`, `counterparty_*`, `source` and `release_*`; `kind: "wallet"` items have `reason_code`, `note`, `expires_at` and `released_*` and **no** `reference`. Switch on `kind` before reading fields. Wallet holds are addressed by `id`, payment holds by `reference`.
- **Status words differ by kind.** Payment holds: `pending`, `released`, `blocked`. Wallet holds: `active`, `released`, `expired`. Reviews: `active`, `ended`.
- `release_state` is `null` until a hold is released, then `open` (usable), `used` (the customer's retry went through) or `expired` (24 h passed unused). `notify` is `null` until a decision is made.
- For **bank** holds `counterparty_key` is the same opaque `bank:<32 hex>` as in section 13 (use it for the "all transactions with this counterparty" link); the full account number is never shown. For **purchases** it is `bill:<32 hex>`, a hash of the recipient (phone, meter, smartcard, betting account) and the product, and `counterparty_name` is `null`. A `bill:` key only tells two holds apart; the transactions search does not accept it, so show no link for it.
- The amount on a **bank** hold is the amount sent, **without** fee and stamp duty.
- A review's `min_amount` is `"0.00"` when none was given (every payment is held).
- On the transaction list `flagged` is a boolean on every item; the **detail** has the full `flags` array, including cleared ones (`cleared_at` set). A cleared flag does not count for `flagged=true`.
- The timeline mixes kinds too; every item has `at` and `kind`, the rest depends on `kind` (`transaction`, `access_change`, `payment_hold`, `payment_review`, `wallet_hold`, `note`, `transfer_report`, `kyc_attempt`, `new_device`). Items the role may not see are **left out**, not masked: support's timeline (`35`) simply has no holds.
- All times carry `+00:00`.

### 14.4 Errors the console must handle (exact strings from the captures)
| When | Status | `error.code` | `error.message` |
|---|---|---|---|
| deciding a hold already decided (`12`) | 409 | `HOLD_NOT_PENDING` | `This hold has already been decided.` with `details.status` |
| a second review on the same user (`13`) | 409 | `REVIEW_ALREADY_ACTIVE` | `This user's payments are already held for review. End that first.` with `details.review_id` |
| wallet hold above what can be held (`17`) | 409 | `HOLD_EXCEEDS_BALANCE` | `The hold is more than the money left to hold in this wallet.` with `details.holdable` |
| wallet hold with `notify: false` and no reason (`19`) | 422 | `NOTIFY_OFF_REASON_REQUIRED` | `Say why the customer is not told (at least 10 characters).` |
| flag already set (`26`) | 409 | `FLAG_ALREADY_ACTIVE` | `This flag is already set.` with `details.flag_id` |
| note on a target the role cannot see (`32`) | 403 | `ADMIN_FORBIDDEN` | `Your role does not allow this action` with `details.permission` (here `users.view`) |
| support or finance opening the queue (`36`) | 403 | `ADMIN_FORBIDDEN` | `Your role does not allow this action` with `details.permission: "payments.hold"` |
| wallet hold while one of the customer's payments is in flight | 409 | `PAYMENT_IN_PROGRESS` | **not captured live** (needs a payment mid-flight; `tests/api/test_admin_holds.py::test_wallet_hold_refused_while_a_payment_is_in_flight`). Retry after a few seconds |
| bad reason code, unknown hold, bad filter, clearing a flag that is not set, unknown note target | 422 `HOLD_REASON_INVALID`, 404 `HOLD_NOT_FOUND`, 400 `INVALID_FILTER`, 409 `FLAG_NOT_ACTIVE`, 404 `TARGET_NOT_FOUND` | **not captured live**; codes from `tests/api/test_admin_holds.py`, messages not captured |

### 14.5 UX instructions for the console
1. Put the queue on the dashboard with `pending_payment_holds` as a badge. **A held customer is waiting**: they were told their payment is paused. Show the age of each hold (`created_at`) and sort oldest first.
2. Release and block both need a reason. Make `notify` a visible checkbox, on by default. When it is off, the customer hears nothing and simply cannot send.
3. Explain release on the button: "The customer can send this exact payment once in the next 24 hours." Show `release_state` and `release_expires_at` on released holds. A different amount or recipient is not covered.
4. Explain block: "This payment is refused for 24 hours." It does not restrict the account; use user access (section 11) for that.
5. On a wallet hold with `notify` off, require `notify_off_reason` (10 characters or more) and say it is saved in the note. The hold still lowers what the customer can spend; they just see no hold amount.
6. Show `holdable` from `HOLD_EXCEEDS_BALANCE` as the maximum. On `PAYMENT_IN_PROGRESS`, say "A payment is going through; try again in a few seconds."
7. Hide hold, flag and wallet-hold controls for roles without the permission (from `/me`), and hide the matching timeline filters.
8. Notes cannot be edited or deleted. Say so before saving.

### 14.6 For the mobile app: what the customer gets back
A held payment is refused **before anything happens**, on P2P, bank transfers and every purchase. Nothing is debited and **no transaction is created**, so there is nothing to show in history. 423, bank transfer (from the test, `HELD_423_JSON`):
```json
{"success": false, "data": null, "error": {"code": "TRANSFER_UNDER_REVIEW", "message": "This transfer is paused for a moment. Nothing has left your wallet. We will tell you when you can try again.", "details": {"reference": "HLDF92F503EF8B6C586", "status": "under_review", "amount": "1000.00", "created_at": "2026-12-10T08:38:38.359900+00:00"}}, "request_id": "f439543d0ae54eaca39e154276ef9805"}
```
The same for an airtime purchase, live (`02`):
```json
{"success":false,"data":null,"error":{"code":"TRANSFER_UNDER_REVIEW","message":"This transfer is paused for a moment. Nothing has left your wallet. We will tell you when you can try again.","details":{"reference":"HLDBD8E934E46BA5354","status":"under_review","amount":"2000.00","created_at":"2026-12-10T08:48:40.952329+00:00"}},"request_id":"78fe531f0c6240efbbd3d3c468b5104d"}
```
- **Resending under a new `Idempotency-Key` returns the same `reference`** (`03`) and makes no second hold. The app may release its idempotency key and keep "Nothing has left your wallet" (backend-gaps 20.1).
- After staff release it, the **same** payment (same amount, same recipient, same rail) goes through once (`08`); a later one is held again (`09`).
- Blocked (`11`): 422 `TRANSFER_NOT_ALLOWED`, `This transfer cannot be completed. Please contact support.`, `details: null`.
- A payment under the review's minimum is not held (`04`).
- **503 `PAYMENTS_UNAVAILABLE`** (`Payments are paused for a moment. No money left your account. Please try again shortly.`, the same code and copy as the Anchor rail being off) when the backend cannot read its holds. Nothing moved; let the user retry. **Not captured live** (needs a database fault; `test_stored_facts_error_refuses_the_payment`).
- **428 `STEP_UP_REQUIRED`** (`details: {methods, step_up_token, expires_at}`) is wired but **no policy asks for it yet**. It arrives with the customer step-up PR (N18) and will be documented there; not captured.

`GET /api/v1/wallet` gains two fields (`20`, a 5,000 wallet hold on a 17,500 balance):
```json
{"success":true,"data":{"balance":"17500.00","balance_cap":"500000.00","currency":"NGN","provider":"paystack","card_funding_enabled":true,"frozen_until_bvn":false,"bank_transfers_enabled":false,"spend_locked":false,"spend_locked_reason":null,"available_balance":"12500.00","amount_on_hold":"5000.00"},"error":null,"request_id":"541473fa909540fba35c54c4fddcd960"}
```
- `available_balance` = `balance` minus `amount_on_hold`. **Check amounts against it, not `balance`.** Spending above it gets the existing 402 `INSUFFICIENT_BALANCE` (`21`).
- Both fields count **only holds the customer was told about**. A hold placed silently (staff turned notify off) is in neither field, so it cannot be worked out from the response, but it is still enforced: a payment into it gets the same plain 402 `INSUFFICIENT_BALANCE`. Show the usual "not enough balance" message and never try to explain or compute the difference.
- When `amount_on_hold` is above zero, show a neutral line such as "₦5,000.00 on hold. Contact support." Do not suggest a reason.
- On a card-funded (Paystack) wallet, a purchase above `available_balance` still leaves a `failed` row in history (`21`, visible in `34`). That is how that rail always handled a short balance. Anchor wallets refuse before any row.

### 14.7 What the customer is told (push and email, neutral copy)
| Event | Title | Body |
|---|---|---|
| payment held (`transfer_under_review`) | Your transfer is paused | This transfer is paused for a moment. Nothing has left your wallet. We will tell you when you can try again. |
| released (`transfer_released`) | You can send your transfer now | You can try the transfer again within 24 hours. |
| blocked (`transfer_blocked`) | Your transfer could not be completed | This transfer cannot be completed. Nothing has left your wallet. Please contact support. |
| wallet hold (`funds_on_hold`) | Part of your balance is on hold | Part of your balance is on hold. Please contact support. |
| wallet hold released (`funds_hold_released`) | Your full balance is available | Your full balance is available again. |

Copy from `app/services/notification_service.py`. Delivery was **not exercised live** (fake providers).

## 10. Verification table
| Behaviour | Status |
|---|---|
| List, filters, bad filter, 401, verify ok, verify broken then restored, login ok/failed, logout, `user.view`, `user.update` with reason | **verified live** (local app, scratch Postgres, 2026-12-09) |
| Database refuses UPDATE, DELETE, TRUNCATE (`16-db-guard-trigger.txt`) | **verified live** with psql on the scratch Postgres |
| `admin.login_blocked`, `user.resend_verification`, `refund.trigger`, `transaction.requery` and `_result`, `anchor.book_transfer_retry`, `anchor.drift_acknowledge`, `transfer_report.resolve` rows | **not exercised live** (needs Anchor, providers and seeded money rows); verified by `tests/api/test_admin_audit_log.py` only. Row shapes for these are not captured |
| 500 when the audit write fails | **not exercised live**; verified by tests that force the failure. The exact 500 body is the app's generic server-error envelope, not captured |
| 429 on `/audit-log/verify` | **not exercised live**; limit declared in code (6 per minute) |
| Staging | **verified on staging** for the rows above that section 12 lists; the rest are local only |
| `/me` for all four roles, 403 `ADMIN_FORBIDDEN` (support, finance), admin create (201), duplicate email, short password, bad role, superadmin refused, list, role change, unknown admin, self change, missing reason, deactivate, support sees only own audit rows, compliance verify, finance contact details hidden, support sees them | **verified live** (local app, scratch Postgres, 2026-12-09; `rbac/` captures) |
| Central masking: finance gets `null` customer email and phone on transaction detail and drifts, keeps own email on `/me`; support sees the values | **verified live** (local app, scratch Postgres and Redis, 2026-12-09; `contact-masking/` captures; script `capture_contact_masking.py`). Every admin GET route walked as every role in `tests/api/test_admin_contact_masking.py` |
| `NO_FIELDS`, `LAST_SUPERADMIN`, promote or reactivate to super admin refused, denial audit throttling, case-insensitive email clash, `ADMIN_DISABLED` after deactivation | **not captured live**; verified by `tests/api/test_admin_permissions.py` and `tests/pg/test_admin_management_race.py` only |
| Which routes need which permission | verified by the pinned route table in `tests/api/test_admin_permissions.py` (every route in the app is walked) |
| Enrol required, enrol start, wrong code, enrol confirm, enrol token spent, `/me` `mfa_enrolled: true`, CSRF refused, `mfa_required`, wrong code, sign-in ok, step-up ok and wrong, spent challenge, replayed code refused, recovery code ok and reused, unknown challenge, lock at fifth wrong code and during lock, deactivation ends sessions | **verified live** (local app, scratch Postgres, 2026-12-09; `2fa/` captures) |
| Escalating lock durations (30 min, 1 h, ...), idle 30 min and absolute 12 h expiry, 3-session cap, wrong-password lock, parallel guess cap, `STEP_UP_REQUIRED`, `ADMIN_2FA_UNAVAILABLE`, 429 on the sign-in steps | **not captured live** (long timers or no live route yet); verified by `tests/api/test_admin_login_2fa.py`, `tests/services/test_admin_totp_service.py`, `tests/services/test_admin_session_store.py` |
| Staging | **verified on staging** for the rows above that section 12 lists; the rest are local only |

| Setting change request (202), bad value, below minimum, ordering, unknown key, support denied, inbox and mine, finance cannot approve, same request twice, approve (200), approve again, reject (short reason, ok), approve after reject, small refund direct, large refund request, repeat refund no-op, support refund denied, refund approve, role change request, support admin created directly, privileged admin request, requester cannot approve, role change approved, 2FA reset request and approval (`sessions_revoked`), unknown action type, finance break-glass refused, self-approve refused, break-glass reason, break-glass ok, `self_approved` filter, break-glass switched off, expired request, `STEP_UP_REQUIRED` | **verified live** (local app, scratch Postgres and Redis, 2026-12-09; `approvals/` captures; script `capture_approvals.py`) |
| The expired-request capture (`39`) | live, but **prepared** by moving that request's `expires_at` into the past in the scratch database (a real expiry takes 24 h) |
| The `STEP_UP_REQUIRED` capture (`41`) | live, but **prepared** by ageing the session's `mfa_at` in the scratch Redis (the window is 5 minutes) |
| Limits and threshold actually applied to customer transfers and refunds, cache within 60 s, fallback to defaults on a bad stored value, per-action approve permissions, executor failure rollback, requester deactivated, race of two approvers, identical requests at once | **not captured live**; verified by `tests/services/test_admin_approval_service.py`, `tests/services/test_outbound_limits_from_settings.py`, `tests/api/test_admin_settings.py` and the Postgres race tests in `tests/pg/test_admin_approval_race.py` |
| `GET /approvals/{id}` unknown id (404), `INVALID_STATUS`, reject by the requester (withdraw) | **not captured live**; tests only |
| `aml_engine_mode` | listed live (default `off`); nothing reads it yet |
| Staging | admin creation requests (202), self-approve refused, compliance refused, withdraw: **verified on staging** (section 12). Settings, refunds, role change, 2FA reset and break-glass: **local only** |
| Staging | **not run on staging** (user access); local only |
| Restrict (ok, bad reason, `other` without note, notify off without reason, support denied, again refused), customer `/auth/me` `access_state`, customer airtime 423 `ACCOUNT_RESTRICTED`, support detail state only, support access history denied, suspend, customer old token 403, refresh 401, sign-in 403 `ACCOUNT_SUSPENDED`, access history, list filter and bad filter, AML lift as 202 request, finance sees it redacted, own approval refused, second admin approves, customer signs in again, non-AML restrict and direct lift, lift of an active user refused, revoke sessions, close without a reason refused, close request with `close_reason`, own break-glass on a close refused, second admin approves the close, closed customer sign-in 403, lift of closed refused, `STEP_UP_REQUIRED` | **verified live** (local app, scratch Postgres and Redis, 2026-12-09; `user-access/` captures; script `capture_user_access.py`) |
| The `STEP_UP_REQUIRED` capture (`33`) | live, but **prepared** by ageing the session's `mfa_at` in the scratch Redis |
| Push and email delivered | **not exercised live** (fake providers); copy verified by `test_customer_response_has_no_aml_words`; queued after commit, verified by tests |
| PIN and biometric sign-in refused, P2P, bank and gift card refused, suspended recipient unreachable, restricted recipient still receives, deletion refused, `APPROVAL_STALE`, sticky approval after a softer re-suspend, break-glass refused on a lift, held users skipped by the deletion anonymiser, PIN setup refused for a held user, audit failure rolls back | **not captured live** (need Anchor or device keys); verified by `tests/services/test_user_access_service.py`, `tests/api/test_admin_user_controls.py` and the per-path endpoint tests |
| Staging | **not run on staging** (Anchor freeze); local and Anchor sandbox only |
| Suspend (`mule_activity`) freezes the real Anchor sandbox account within seconds through a Celery worker (`FRAUD`, `aml_mule_activity`), `anchor_freeze` on `/access`, AML lift as 202, second admin approves, account unfrozen at Anchor | **verified live** (local app, local Celery worker, **real Anchor sandbox**, scratch Postgres and Redis, 2026-12-09; `anchor-freeze/` captures; script `capture_anchor_freeze.py`) |
| Freeze failure stored as `last_error` with an ops alert, daily reconcile repairing drift (dashboard unfreeze, missed sync, stored failure), never lifting a freeze we did not place, `account.frozen`, `account.unfrozen` and `account.closed` webhooks (compare and alert only) | **not captured live** (would need Anchor to fail on demand, or a dashboard action, or webhooks whose payload is not documented); verified by `tests/services/test_anchor_frozen_reconcile.py` and `tests/integrations/test_anchor_unfreeze.py` with a fake built from the sandbox captures in `docs/research/anchor-sandbox-freeze-unfreeze.md` |
| The customer's push during the capture | failed in the capture worker only (no push keys with fake providers off); not part of this feature |
| Privileged admin creation: 202, identical repeat 409, different-case email 409, same email with another role 409, withdraw, new request 202 | **verified live** (local app, scratch Postgres 17 and Redis, 2026-12-09; `admin-create-dedupe/` captures; script `capture_admin_create_dedupe.py`) |
| Transaction search: list with `direction` / `counterparty_name` / `counterparty_mask`, filter by typed account number, by user id, by direction and amount range, by device, by reference list, by a key copied from a detail; detail `facts` for a bank transfer, an inbound credit and an app top up with device, ip and build; finance detail with device and ip `null`; finance device filter 403 `FILTER_NOT_ALLOWED`; bad amount, direction, counterparty and ip 400; CSV export as super admin and as finance (no contact columns), support 403 | **verified live** (local app, scratch Postgres and Redis, 2026-12-10; `transaction-facts/` captures; script `capture_transaction_facts.py`). The bank transfer, P2P pair and inbound credit were **seeded** through `TransactionService` (same call and arguments as the money services); the top up and every admin call are live |
| `user_devices` row written by the top up request; `tx.export` audit rows with filters and row count | **verified live** with psql on the scratch database (same run) |
| Backfill script dry run, `--apply`, no-op rerun | **verified live** on the scratch database (same run; `transaction-facts/backfill-run.txt`) |
| Facts written by the real P2P, bank transfer, NIP inbound and inbound payment services; facts and transaction roll back together; device fields never on another user's row; hourly device write; daily missing-facts alert; `EXPORT_TOO_LARGE`; formula cells neutralised; reference list limit | **not captured live**; verified by `tests/services/test_transaction_facts_service.py`, `tests/services/test_anchor_money_service_{p2p,bank}.py`, `tests/services/test_anchor_inbound*_service.py`, `tests/services/test_user_device_service.py`, `tests/workers/test_aml_tasks.py`, `tests/api/test_admin_transactions_search.py` |
| Staging | **not run on staging** (transaction facts); local only |
| Payment review (place, again 409, end, list), held purchase 423 with reference, resend under a new key returns the same hold, purchase under the minimum passes, queue with `pending_payment_holds`, detail, release, the released purchase passes once, the next one is held again, block, blocked purchase 422, decide again 409, wallet `available_balance` and `amount_on_hold`, wallet hold too big 409, place, silent hold without reason 422, purchase above available 402, wallet-hold list, queue `kind=all`, wallet-hold release, flag, flag again 409, `flagged=true` list, detail `flags`, clear, notes by support (transaction) and compliance (user), finance note on a user 403, notes list, timeline as compliance and as support (no holds), support queue 403 | **verified live** (local app, scratch Postgres and Redis, 2026-12-10; `transaction-holds/` captures; script `capture_transaction_holds.py`) |
| A release covers only the same phone, meter or account and product (`bill:` key) and, for bank transfers, the same bank code; holds and reviews that cannot be read refuse the payment (503); a broken rule or step-up policy is skipped with an alert | **not captured live**; verified by `tests/services/test_transaction_gate.py` and `tests/services/test_bill_service_anchor.py::test_released_purchase_covers_only_that_phone` |
| Bank transfer 423 `TRANSFER_UNDER_REVIEW`, same reference on resend, release lets it through | verified over HTTP in `tests/api/test_bank_send.py` with the fake Anchor (`HELD_423_JSON`); **not run against the Anchor sandbox** |
| P2P hold, the gate on every purchase rail, hold rules and step-up order, blocked fingerprint, release used once, gate failing open with an alert, `PAYMENT_IN_PROGRESS`, `HOLD_REASON_INVALID`, `HOLD_NOT_FOUND`, `INVALID_FILTER`, permissions for every new route, audit rows | **not captured live**; verified by `tests/services/test_transaction_gate.py`, `tests/services/test_wallet_holds.py`, `tests/services/test_bill_service_anchor.py`, `tests/services/test_anchor_money_service_bank.py`, `tests/api/test_admin_holds.py`, `tests/api/test_admin_permissions.py` |
| A spend and a hold at the same moment never overdraw; two resends at once make one hold; a release used once under a race; a release comes back when the payment fails before commit | verified on real Postgres by `tests/pg/test_wallet_hold_concurrency.py` (scratch container; CI runs it too) |
| 428 `STEP_UP_REQUIRED` | **not exercised**: no policy registered until N18 |
| Push and email for the five events | **not exercised live** (fake providers) |
| Staging | **not run on staging** (holds); local only |

## 12. Confirmed on staging (2026-12-09)

On 2026-12-09 between 22:06 and 22:11 WAT, the audit log, roles, two-factor and sessions behaviour above was run again on **staging** (`https://staging-api.timpbills.com`, develop at `19933a6`), with four staging test admins, one per role. Adebayo allowed the test admins and the staging sign-in on 2026-12-09 at 22:04 WAT. Captures: `docs/fe-integration-captures/aml-admin-staging/01..35-*.json`, made by `capture_staging.py` in the same folder. Re-run that script to re-derive any claim; it needs the private credentials file and refuses any host other than staging.

**Result: staging returns the same status codes, the same response field nesting and the same `error.code` and `error.message` text as the local captures above.** The only differences are `request_id` values and audit row contents, which depend on the action. Nothing in sections 1 to 9 needs a correction, except the one gap marked below (duplicate admin creation requests).

**Redactions** in the staging captures: CSRF, enrol and challenge tokens, the 2FA secret, the otpauth URI, recovery codes, passwords, codes and IP addresses. A real (non-test) admin's email and name appear as `<real-admin-email>` and `<real-admin-name>`. Every `@example.com` address is a staging test account (placeholder data).

| Behaviour | Staging capture | Status |
|---|---|---|
| First sign-in: `mfa_enrol_required`, enrol start, enrol confirm with 10 recovery codes, `/me` with `mfa_enrolled: true` | 01 to 04 (super admin), 10 to 12, 15 to 17, 21 to 23 (other roles) | **verified on staging** |
| `POST /admins` creates support, compliance and finance (201), `superadmin` refused 409 `SUPERADMIN_NEEDS_APPROVAL`, write without CSRF 403 `CSRF_FAILED` | 05 to 09 | **verified on staging before #111; superseded.** After #111, compliance, finance and super admin creation returns 202 (rows below). Creating support is still 201 (not re-run on staging, to avoid a fifth test admin) |
| `/me` per role with its permission list | 04, 13, 18, 24 | **verified on staging** |
| 403 `ADMIN_FORBIDDEN`: support on refunds and admins, finance on users | 19, 20, 25 | **verified on staging** |
| Compliance runs the audit chain check (`ok: true`) | 14, 32 | **verified on staging** |
| Wrong password 401 `ADMIN_INVALID_CREDENTIALS`; `mfa_required`; wrong code 401 `ADMIN_2FA_INVALID`; code accepted; step-up accepted | 26 to 30 | **verified on staging** |
| Audit log filtered to one admin, admins list, logout, then 401 `ADMIN_AUTH_REQUIRED` | 31, 33 to 35 | **verified on staging** |
| Lockout, replayed code, recovery code sign-in, deactivation ending sessions, tamper detection | not run on staging (they lock or change the test accounts, or need a database write); verified locally, captures in sections 2 to 7 | **local only** |

### 12.1 Admin creation with approvals, on staging (after #111)
Run on 2026-12-09 at 22:35 WAT against develop `914009c` with the same test admins, by `capture_staging_approvals.py`. Captures: `docs/fe-integration-captures/aml-admin-staging/approvals/01..12-*.json`. Every request the run made was withdrawn, so no admin account was created.

| Behaviour | Staging capture | Status |
|---|---|---|
| Super admin creates a compliance admin: 202 `{"approval_required": true, "approval": {...}}`, `action_type` `admin.create_privileged`, `summary` `{email, full_name, role}`, no password or hash in the body | 01 | **verified on staging**, same shape as local `approvals/27` |
| Super admin creates a super admin: 202, same shape | 03 | **verified on staging** |
| `GET /approvals/mine` lists both | 04 | **verified on staging** |
| Approving your own request: 403 `APPROVAL_SELF_APPROVE` "A different admin must approve your request." | 05 | **verified on staging** |
| Compliance sees the pending request with `you_can_approve: false` and `you_can_reject: false`; approving is 403 `ADMIN_FORBIDDEN`, `details.permission` `admins.approve` | 06, 07 | **verified on staging** |
| Requester withdraws: `POST /approvals/{id}/reject` 200, the request comes back **directly in `data`** with `status: "rejected"` | 08, 09, 12 | **verified on staging** |
| Same admin requested twice: a second 202, not 409 `APPROVAL_ALREADY_PENDING` | 02 | **verified on staging before the fix; superseded.** Fixed by `fix/admin-create-approval-dedupe` (section 9.4): a repeat now returns 409 `APPROVAL_ALREADY_PENDING`. Verified locally (`admin-create-dedupe/` captures); not yet re-run on staging |

**Traps the console must handle (from these captures):**
- **A withdrawn request is `rejected`.** There is no `withdrawn` status. Show "Withdrawn" when `decided_by.id` equals `requested_by.id`, otherwise "Rejected" (`08`).
- **Admin creation is now de-duplicated** (fix in `fix/admin-create-approval-dedupe`). Capture `02` shows the old behaviour (a second 202). Now a second request for the same email while one is pending returns 409 `APPROVAL_ALREADY_PENDING`; see section 9.4.
