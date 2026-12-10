# Staging captures: admin security (audit log, roles, 2FA, sessions)

Made on 2026-12-09 by `capture_staging.py` against `https://staging-api.timpbills.com` (develop `19933a6`), with four staging test admins (`aml.capture.<role>@example.com`). Adebayo allowed the test admins and the staging sign-in on 2026-12-09 at 22:04 WAT. Staging only, never production.

- The credentials are in `~/.config/timpbills/staging-test-admins.json` (mode 600, outside every repo). The script reads that file and writes each admin's 2FA secret and recovery codes back into it, but never prints them.
- The super admin was created with `scripts/create_admin.py` inside the `timpbills-staging_api` container. The other three admins were created through `POST /api/v1/admin/admins` (captures 05 to 07).
- Redactions are listed in section 12 of `docs/fe-integration-guide-admin-security.md`. No other field was edited.
- The script runs again only once the four admins exist and have 2FA set up. Their first sign-in is captured here. A later run would need the enrolment steps replaced by a code sign-in.
- `approvals/` (12 captures, 2026-12-09 22:35 WAT, develop `914009c`) re-captures admin creation after the approvals PR (#111), made by `capture_staging_approvals.py`. That script only signs in with a code (no enrolment), makes the 202 requests and withdraws every one, so no admin is created. Capture `12` is a manual withdrawal of the duplicate request from capture `02`, which the script did not track when it ran (it does now). Guide section 12.1.
