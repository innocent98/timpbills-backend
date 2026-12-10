# SOP: signup survives a failed verification code send (2026-12-10)

## What shipped
A failed OTP send during signup no longer strands the user. Register answers a retryable
503 `OTP_SEND_FAILED`, and retrying register with the same email, phone and password resumes
the half registered account. Note the scope: a fresh register **still commits the user row
before the send**, so a failed send still leaves a half registered row. The fix makes that row
resumable; it does not prevent it. Branch `fix/register-otp-send-failure` -> `develop` (PR linked from
the branch). FE guide: `docs/fe-integration-guide-register-otp-send.md`.

## Why
Staging, 2026-12-10 (request_id `cf9ab1afc12c48f4a80ce8925cd3fcb6`): `POST /auth/register`
answered 500 INTERNAL_ERROR. Root cause: `register` committed the user row (and its OTP row),
then called the email provider; the send raised, nothing caught it, so the client got a 500 with
the account already created. Every retry then hit the uniqueness check and answered 409
USER_ALREADY_EXISTS. The same shape existed for the phone SMS sent from `verify_email_otp` (500
after `email_verified` was committed) and for the two resend endpoints.

The reported `.test` email refusal is **not** part of the bug: it is the 422 VALIDATION_ERROR
from pydantic `EmailStr` (email-validator rejects special-use domains). Intended; already noted in
`fe-integration-guide-admin-edit-user.md`. Staging testers must use a deliverable domain.

## How
| Decision | Detail |
|---|---|
| Send failure | `_mint_and_send_signup_email_otp` commits the OTP row, sends, and on any exception deletes the unsent row and raises `ValueError("OTP_SEND_FAILED")`, mapped to 503 with the message "We could not send your verification code. Please try again." |
| Resume | On a phone collision, `_can_resume_signup` allows resume only when the account is live, email unverified, phone unverified, no PIN, the email matches, and the **password verifies**. `_resume_signup` then sends a fresh email code. Name and password are kept; a referral code is attributed only if none was. |
| Cooldown | Resume honours `_check_otp_cooldown`: a block answers 201 with the new `email_otp_sent: false` (a code sent moments ago is still valid). Dropping unsent rows means a failed send never holds the cooldown or counts toward the daily cap. |
| Anti-enumeration | Unchanged: every other collision is the same 409. Resume reveals nothing a caller does not already know (it needs the password). |
| Timing | Every `USER_ALREADY_EXISTS` path runs exactly one argon2 verify: the real one on the resumable branch, a dummy one (`_equalize_password_timing`, lazily built throwaway hash, same pattern as `admin_auth.py`) on the others, including the email only collision. Without it, the slower resumable 409 showed which email is linked to a pending signup's phone (Opus review Low 1). |
| SMS | `_mint_and_send_phone_otp` catches a send failure, drops the row, and returns `False` for the inline callers (`verify_email_otp`, `login`), which have already committed state. `/phone/resend` passes `raise_on_send_failure=True` and gets 503 `OTP_SEND_FAILED`. |
| Login email gate | `_mint_and_send_email_otp` reuses the new helper, so an unsent row is dropped there too (it still never 500s). |
| Rate limit | Untouched: register stays 3/min per IP (captured live). |
| Rejected | (a) Delete the user row on send failure: also needs referral and log cleanup, and does not rescue rows already stuck on staging. (b) Commit nothing until the send: a code emailed without a stored row cannot be verified, and a crash between send and commit leaves the same mess. (c) Resume without the password check: anyone who knows someone's email and phone could take over their pending signup. |

## What's involved
| Path | Change |
|---|---|
| `app/services/auth_service.py` | `register` resume branch; new `_can_resume_signup`, `_resume_signup`, `_mint_and_send_signup_email_otp`, `_drop_unsent_otp`; `send_email_otp` uses the helper; `_mint_and_send_phone_otp(raise_on_send_failure=)`; `_mint_and_send_email_otp` reuses the helper |
| `app/schemas/auth.py` | `RegisterResponse.email_otp_sent: bool = True` (additive) |
| `app/api/v1/endpoints/auth.py` | `_ERROR_MAP["OTP_SEND_FAILED"] = (503, ...)` |
| `tests/services/test_auth_service_register_otp_send.py` | 11 new tests plus a 5 case timing test (written failing first) |
| `tests/api/test_register_otp_send_failure.py` | 2 route tests (503 envelope, resume, resend) |
| `tests/services/test_otp_send_logs.py` | SMS failure on email verify now `phone_otp_sent=False` (log row still `failed`); was "propagates" |
| `scripts/capture_register_otp_send.py`, `docs/fe-integration-captures/register-otp-send/` | Live captures |

No migration, no config, no new env var.

## Verification
- RED first: 9 of the 12 new tests failed on `develop` (the 3 passing ones are 409 guards).
  The timing test (5 cases, one per 409 branch) failed on 4 cases before the dummy verify.
- GREEN: new tests plus the related auth files (register, email/phone verification, login,
  OTP, cooldown, referral, signup resend/verify, auth flow, OTP send logs, forgot password).
  CI runs the full suite.
- Live: 11 captures against uvicorn + Postgres + Redis with the rate limit on (see the FE guide's
  verification table). Real provider errors were simulated by wrapping the fakes.

## Operate / roll back
Revert the PR. Rows created while it was live are ordinary users; nothing to migrate back.
To unstick a user on an environment without this fix: they can sign in with phone and password
(`/auth/login` sends a fresh email code for an email unverified account).

## Follow-ups
- Mobile: on 503 `OTP_SEND_FAILED`, keep the form filled and the button enabled; on
  `email_otp_sent: false` show the countdown. Works today without changes (retry resumes), but the
  copy is better with them.
- Signup email sends write no `notification_logs` row (the password reset email does). Adding one
  would have made the staging incident visible without the request log.
- The staging send failure's provider error itself (Resend response) was not inspected here.
- Opus review Low 2: the OTP row is deleted on **any** send exception, including an ambiguous one
  (a timeout where the provider may still have delivered). Then the cooldown and daily cap no longer
  count it, so a slow provider lets a caller trigger more sends than the cap. Delete only on a clear
  rejection (4xx style provider error) and keep the row on timeouts.
- The recently deleted 409s (`PHONE_RECENTLY_DELETED`, `EMAIL_RECENTLY_DELETED`) are distinct codes
  by design, so they were not timing equalised.
