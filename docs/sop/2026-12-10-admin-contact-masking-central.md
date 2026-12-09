# SOP: Central masking of customer contact details in admin responses (2026-12-10)

> Status: **PR open to `develop`, not merged.** Branch `fix/admin-contact-masking-central`. No migration, no env var, no setting.

## What shipped
Every JSON response under `/api/v1/admin` now has customer emails and phones set to `null` when the caller's role lacks `users.view` (today: finance). This used to be opt-in per route. Now one middleware applies it to all routes, including ones added later.

## Why
Two automated reviews flagged six admin list endpoints (transactions, refunds, overview, anchor review, NIP transfers, migrations) as returning contact data without the per-route `_hide_contact_details`. A check of the code showed none of them actually carried an email or phone key, so nothing had leaked. The real weakness was that masking was **opt-in**: a new service field (for example `user_phone`) or a new route that forgot the wrapper would leak silently. The masker also matched only `email`, `phone` and `user_email`.

## How
- **`AdminContactMaskMiddleware`** (`app/middleware/admin_contact_mask.py`) is a pure ASGI middleware mounted in `app/main.py`. For admin paths it decides at `http.response.start` whether to rewrite the body. It buffers and rewrites only JSON, and only when the caller may not see contacts. Everything else streams through untouched. It recomputes `content-length` and encodes the same way as Starlette's `JSONResponse`.
- **Role source:** `require_admin` (`app/api/deps.py`) records `request.state.admin_role`, and the middleware reads it from the ASGI scope state. **Fail closed:** with no recorded role (sign-in routes), the response is masked.
- **Key rule:** any key whose name contains `email` or `phone`, in any case, at any depth, including inside lists, is set to `null`, unless the value is a boolean (`email_verified`, `phone_verified`). The keys stay, so the response shape never changes.
- **Admin identities exempt:** subtrees under `admin`, `actor`, `requested_by` and `decided_by` describe admins (the signed-in admin, an audit actor, an approval's requester or decider) and are left as they are.
- Removed `_hide_contact_details` and `_CONTACT_KEYS` from `endpoints/admin.py`, since the middleware now does that job.
- Rejected alternatives:
  - Wrapping `success()`: it has no access to the caller.
  - Masking in each service: still opt-in.
  - Masking by value pattern such as `@` or `+234`: fragile, and would also hit notes and references.

## What's involved
| Area | Path |
|---|---|
| Middleware | `app/middleware/admin_contact_mask.py`, mounted in `app/main.py` |
| Role recorded | `app/api/deps.py` (`require_admin`) |
| Old wrapper removed | `app/api/v1/endpoints/admin.py` |
| Tests | `tests/api/test_admin_contact_masking.py` |
| Live captures | `docs/fe-integration-captures/aml-admin-local/contact-masking/`, script `capture_contact_masking.py` |
| FE guide | `docs/fe-integration-guide-admin-security.md`, "Contact details hidden for roles without `users.view`" |

## Verification
- `tests/api/test_admin_contact_masking.py` covers three things:
  - every key variant, plus the identity exemptions;
  - the middleware on a small test app: by role, failing closed, admin paths only, JSON only, and a correct `content-length`;
  - a **walk over every admin GET route as every role**, against seeded data that carries a distinctive email and phone. Roles without `users.view` must never see them, and roles with it must still see them somewhere.
- Mutation check: with the middleware removed, the route walk fails for finance.
- All 23 `tests/api/test_admin_*.py` files pass (281 tests). ruff is clean. `scripts/security-scan.sh` reports no blocking findings.
- Live captures on a scratch Postgres and Redis:
  - finance gets `null` contacts on transaction detail and on drifts;
  - finance still sees its own email on `/me`;
  - support sees the customer's values.

## Operate / roll back
Revert the PR. The old per-route wrapper comes back with it. Nothing to migrate.

## Follow-ups
| Item | Note |
|---|---|
| CSV / file exports | The middleware masks JSON only. When the `tx.export` endpoint ships, it must mask the same columns itself (finance holds `tx.export`). |
| Free text | Notes, reasons and provider error strings are not scanned for contact details. Today that data is admin-typed or PII-scrubbed (the audit log). |
| Route walk depth | GET routes with path parameters are filled with the seeded user id or reference. A route whose seed data is missing returns 404 and is only checked for shape, not for leaks. Extend `_seed` when a new data source with contacts appears. |
