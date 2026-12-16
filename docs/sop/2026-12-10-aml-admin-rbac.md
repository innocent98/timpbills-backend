# SOP: Admin roles and permissions, default deny (AML plan Task 2, 2026-12-10)

> Status: **PR open to `develop`, not merged.** Branch `feature/aml-admin-rbac`, **stacked on `feature/aml-audit-log`** (PR for Task 1) because it audits through that service; merge Task 1 first. Migration `202612150001` (head after Task 1's `202612140001`). Nothing in production or staging was touched.

## What shipped
Admins now have one of four roles (`superadmin`, `compliance`, `support`, `finance`) and every admin route checks a named permission. Before this, any admin could do everything. A route without a permission is denied by a test, so the next router cannot be left open by accident. Super admins can create admins, change roles and deactivate admins through `/admin/admins`.

## Why
Audit A2 (`docs/research/2026-12-10-aml-admin-audit.md`): one flat admin role means support staff can trigger refunds and a future AML console would show suspicious-activity data to everyone (tipping off). Roles are the base that 2FA, approvals and the AML screens build on.

## How
- **Permissions as data.** `app/services/admin_permissions.py` holds `ALL_PERMISSIONS` and a role to permission map; `has_permission(role, name)`. Names ending `.request` and `.approve` are for the maker-checker flow in the approvals PR.
- **Enforcement.** `require_permission("x")` (in `app/api/deps.py`) depends on `require_admin`, validates the name when the app starts (a typo cannot ship), reads the role from the database row on every call (role changes apply on the next request), and on denial answers 403 `ADMIN_FORBIDDEN` naming the permission. Denials are audited (`admin.permission_denied`) **per admin and permission, 5 a minute, then one `throttled` row**, because each audit row takes the global chain lock; the call is denied either way, and an audit failure never turns a denial into an allow.
- **Default deny test.** `tests/api/test_admin_permissions.py` walks every `APIRoute` in the app (any prefix), requires a permission wherever `require_admin` is in the dependency tree, fails if any `Mount` exists, and pins a route-to-permission table so a route moved to a weaker permission fails review. A role matrix test calls one representative route per permission as every role. Mutation-checked: removing a permission from a route fails the walk.
- **Contact details.** `tx.view` and `anchor.view` are wider than `users.view` (finance has the first two only), so those responses null `email`, `phone`, `user_email` for roles without `users.view` Keys stay, value `null`. **Superseded:** the per-route `_hide_contact_details` was replaced by central masking of every admin response (`docs/sop/2026-12-10-admin-contact-masking-central.md`).
- **Audit log scope.** Roles without `audit.view` see only their own rows (the `actor` filter is ignored for them); verify needs `audit.view`.
- **Admin management** (`AdminManagementService`): create (email lower-cased, unique ignoring case, 409 on a race via the unique index), change role / active with a required reason. Guards: nobody changes themselves (`CANNOT_MODIFY_SELF`); the last active super admin cannot be demoted or deactivated (`LAST_SUPERADMIN`), enforced by locking **every active super admin row in id order, then the target**, so two super admins demoting each other at once queue instead of both passing (`tests/pg/test_admin_management_race.py`, mutation-checked); nobody can create, promote or reactivate a super admin alone (`SUPERADMIN_NEEDS_APPROVAL`, opens up when approvals land). Each change writes `admin.create`, `admin.role_change`, `admin.activate` or `admin.deactivate` in the same commit.
- **Alternatives rejected.** Roles in a database table editable at runtime (permissions are code reviewed in Git; a runtime editor is a privilege-escalation path); a `*` wildcard for super admin (would silently grant every future permission, including approvals the maker cannot also approve).

## What's involved
| Area | Path |
|---|---|
| Role enum | `app/db/models/admin_user.py` (adds `compliance`, `finance`) |
| Migration | `alembic/versions/202612150001_admin_roles_compliance_finance.py` |
| Permission map | `app/services/admin_permissions.py` |
| Dependency | `app/api/deps.py` (`require_permission`, denial throttle) |
| Routes mapped | `app/api/v1/endpoints/admin.py`, `admin_audit.py` |
| New routes | `app/api/v1/endpoints/admin_security.py` (`/me`, `/admins`) |
| Service | `app/services/admin_management_service.py` |
| 422 scrubbing | `app/middleware/error_handler.py` (`password` added) |
| Tests | `tests/api/test_admin_permissions.py`, `tests/services/test_admin_permissions.py`, `tests/pg/test_admin_management_race.py`, `tests/api/conftest.py` |
| FE contract | `docs/fe-integration-guide-admin-security.md` section 6; captures in `docs/fe-integration-captures/aml-admin-local/rbac/` (script `capture_rbac.py`) |

## Verification
Local, bounded: ruff on `app` and the touched tests; 243 passed on `tests/api/test_admin_*.py`; 98 passed on the permission, race and audit tests (race test on a scratch Postgres); migration upgrade, downgrade, upgrade on a scratch Postgres. Live: the app ran locally against the scratch Postgres and Redis and every FE capture came from it. CI runs everything else.

## Operate / roll back
- **Who gets which role.** Existing admins stay `superadmin`. To give someone else a lesser role, a super admin signs in and calls `POST /admin/admins` (support, compliance or finance only) or `PATCH /admin/admins/{id}`. The compliance officer role (plan N1) is set this way once named.
- **Deploying.** The migration only adds two enum values; safe on a live table. Deploy the code and migration together: the old code does not know the new roles.
- **Rolling back.** Older code treats every admin row as a full admin. The downgrade therefore moves `compliance` and `finance` admins to `support` **and switches off every non-super admin** (`is_active = false`), so nobody gains access. An image-only rollback without the downgrade leaves existing `support` admins as full admins: run the downgrade or deactivate them first. Reactivate them after re-deploying.
- Reverse the permission map by editing `admin_permissions.py`; no data change.

## Follow-ups
- **Approvals PR (Task 4):** put role changes, super admin creation and 2FA reset under two-person approval; finance holds both `refund.large.request` and `.approve`, so approval must refuse the requester; super admin currently has no `*.request` permissions (add them if the flow needs a request first).
- **2FA and sessions PR (Task 3):** deactivating an admin does not yet delete their Redis sessions (a reactivated admin's old cookie would work until it expires); `revoke_all` and `mfa_enrolled` land there.
- Unique index on `lower(admin_users.email)` (the service checks case-insensitively; the DB index is on the exact value). Needs a data check for existing duplicates first.
- Contact details hidden for `tx.view` and `anchor.view` only; `customer_name` is still visible there, deliberately (finance needs the name to investigate).
- No rate limit on admin routes in general (the denial audit is throttled, the 403s are not).
