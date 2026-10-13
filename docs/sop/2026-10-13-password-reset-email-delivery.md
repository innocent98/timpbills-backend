# SOP: password-reset code by SMS + verified email (2026-10-13)

## What shipped
`POST /auth/password/forgot` now delivers the reset code by SMS and/or the account's verified email,
isolates channel failures, and applies the per-account OTP cooldown. Branch
`fix/password-reset-email-delivery` -> `develop`. Mobile copy updated in `timpbills` (same day).
Spec: `docs/superpowers/specs/2026-10-13-password-reset-email-delivery-design.md` (D1 to D10).

## Why
Users reported the reset code never arrived. Root cause is **outside our code**: Termii's DND route
substitutes a network-facing sender ID per recipient network. The reporter's attempts went out as
`C-Alert` and were rejected carrier-side; a working one went out as `PVTAlert`. We send `N-Alert`,
one template, for every OTP. Our audit row said `sent` because we record Termii *acceptance*, not
delivery. Contributing: the app asked for "Phone or Email" and said "check your phone or email",
but reset was SMS-only. Also found: `forgot_password` never called `_check_otp_cooldown` despite its
docstring.

Staging evidence: no surviving account had ever minted a `password_reset` OTP; all 13 OTP SMS audit
rows were `sent`. Adebayo's own reset on staging delivered (`PVTAlert`).

## How
| Decision | Detail |
|---|---|
| Channel rule | Phone identifier: SMS + email if `email_verified`. Email identifier: email only if verified, else SMS. Never email an unverified address (typo'd address = takeover). |
| One code | Same code on every channel; `/password/reset` unchanged. |
| Isolation | Each send in its own try. Email-only path falls back to SMS on failure. All failed: delete the minted code, re-raise (500). |
| Cooldown | `_check_otp_cooldown(purpose=password_reset)`; blocked = silent return, earlier code stays valid. |
| Email | New template `password_reset_otp.py` (subject "Your Timpbills password reset code"), sent via `EmailProvider.send_text` so the provider protocol is unchanged. |
| Audit | `_send_password_reset_email` writes `notification_logs` (otp / email / resend), twin of `_send_otp_sms`. |
| Rejected | Masked destinations in the response (enumeration); background sending (larger change, see follow-ups). |

## What's involved
- `app/services/auth_service.py`: `forgot_password`, new `_send_password_reset_email`
- `app/integrations/email/templates/password_reset_otp.py` (new)
- Tests: `tests/services/test_auth_service_forgot_password.py` (9 new), `tests/services/test_password_reset_email_template.py`
- Capture: `scripts/capture_password_reset_delivery.py`, `docs/fe-integration-captures/password-reset-delivery/`
- FE guide: `docs/fe-integration-guide-password-reset-delivery.md`
- Mobile: `lib/features/auth/presentation/pages/forgot_password_page.dart`, `reset_password_page.dart` (copy only)

No migration, no env change, no API contract change.

## Verification
- RED then GREEN on every decision; full suite 1218 passed, 1 skipped, 1 xfailed (local Postgres 15 + Redis 7, CI env).
- ruff clean; mypy at repo baseline (556, no new errors).
- Live HTTP capture of all 7 behaviours (see guide's verification table).
- Opus security review: no critical; two findings fixed (D9, D10), three pre-existing items logged as follow-ups.

## Operate / roll back
- Check delivery per channel: `select channel, status, count(*) from notification_logs where event='otp' group by 1,2;`
- Roll back: revert the merge commit; behaviour returns to SMS-only. No data to clean up.

## Follow-ups
- Termii delivery reports: store `message_id`, consume DLR so `sent` means delivered.
- Ask Termii why the `C-Alert` route rejects (message IDs from their dashboard).
- Pre-existing: timing differs between not-found/cooldown and sent; SMS sent without `is_phone_verified`; grace-window (soft-deleted) accounts can request codes.
