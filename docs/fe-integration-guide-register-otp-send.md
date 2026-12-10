# FE integration guide: signup when a verification code fails to send

**Scope:** `POST /api/v1/auth/register`, `POST /api/v1/auth/email/resend`,
`POST /api/v1/auth/email/verify` (its inline phone SMS) and
`POST /api/v1/auth/phone/resend`. Branch `fix/register-otp-send-failure`.

**Evidence:** every body below was captured on 2026-12-10 from a local uvicorn
(fake providers, real Postgres + Redis, rate limit ON) by
`scripts/capture_register_otp_send.py`. The raw request/response pairs are in
`docs/fe-integration-captures/register-otp-send/NN-*.json`. Provider failures
were simulated by wrapping the fake email/SMS clients in that script (see its
docstring). Emails, phones and `user_id`s are placeholders from a scratch DB;
passwords and codes are redacted in the saved request bodies.

## What changed, in app terms

Before: if our email provider failed while sending the signup code, register
answered **500**, but the account had already been created. Tapping "Create
account" again answered **409 USER_ALREADY_EXISTS**, so the user was stuck.

Now:

1. A failed send answers **503 `OTP_SEND_FAILED`**. It is retryable.
2. Tapping "Create account" again with the **same email, phone and password**
   resumes the half registered account: **201**, same body shape as a fresh
   signup, and a new code is emailed. No app change is needed for this to
   work; the existing retry by the user is enough.
3. Everything else that collides still answers **409 USER_ALREADY_EXISTS**
   exactly as before (different password, different email, or an account that
   already verified its email).
4. A failed **SMS** after email verification no longer turns into a 500; the
   email verify succeeds with `phone_otp_sent: false`. An explicit phone
   resend that fails answers **503 `OTP_SEND_FAILED`**.

## `POST /auth/register`

### 503: the code could not be sent (capture 01)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "OTP_SEND_FAILED",
    "message": "We could not send your verification code. Please try again.",
    "details": null
  },
  "request_id": "dacb89d6b68e4d848522a36c57e88137"
}
```

**FE:** stay on the signup form with the fields still filled, show
`error.message`, keep the "Create account" button enabled. Do **not** navigate
to the OTP screen: no code exists. Do not treat 503 as "server down, try later"
in a generic way; the very next tap is expected to work.

### 201: retry resumes the signup (capture 02)

```json
{
  "success": true,
  "data": {
    "user_id": "989105c1-dc28-46fb-ade1-0bbdaf8b1a63",
    "email": "sendfail.user@example.com",
    "phone": "+2348000000777",
    "referred_by": false,
    "next_action": "verify_email_and_phone",
    "email_otp_sent": true
  },
  "error": null,
  "request_id": "8cf879cb702b45078972f955a4dc06cf"
}
```

Identical to a fresh signup response (capture 04 shows one). The `user_id` is
the account created by the failed attempt.

### 201 with `email_otp_sent: false`: retry inside the 60 s cooldown (capture 03)

```json
{
  "success": true,
  "data": {
    "user_id": "989105c1-dc28-46fb-ade1-0bbdaf8b1a63",
    "email": "sendfail.user@example.com",
    "phone": "+2348000000777",
    "referred_by": false,
    "next_action": "verify_email_and_phone",
    "email_otp_sent": false
  },
  "error": null,
  "request_id": "0d5917e2362b4fb4b2727f855908e174"
}
```

A code went out less than 60 s ago and is still valid, so none was sent now.
**FE:** go to the verify email screen as normal, but show the resend countdown
instead of a "we just sent a code" toast (same handling as
`email_otp_sent: false` on `/auth/login`).

### New field: `email_otp_sent` (boolean, always present on 201)

`true` on every fresh signup and on a resume that sent a code. `false` only in
the cooldown case above. A failed send is **never** reported as `false`; it is
the 503 above. Older app builds ignore the field safely.

### 409: unchanged (captures 05, 06)

Same email and phone with a different password, or the same phone with another
email:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "USER_ALREADY_EXISTS",
    "message": "User already exists",
    "details": null
  },
  "request_id": "a6d8e3c699e046d6b0947821cf15b8f5"
}
```

Keep the existing handling ("an account already exists, sign in instead").
A user who forgot the password they typed first can sign in with
`/auth/login` (an email unverified account gets `next_action:
email_verification_required` and a fresh code there) or reset the password.

### 429: rate limit unchanged (capture 07)

Register is still limited to 3 calls a minute per IP:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RATE_LIMITED",
    "message": "Too many requests. Please wait a moment and try again.",
    "details": {
      "retry_after_seconds": 60
    }
  },
  "request_id": "a7fece2fe59f4d24ad763f29ab972e91"
}
```

A user who hits 503 and retries several times quickly can reach this. Show
`error.message`; `details.retry_after_seconds` gives the wait.

### 422: `.test` and other reserved email domains (capture 11)

This is **intended and not new**: the request schema's email validator
rejects special-use domains (`.test`, `.localhost`, `.invalid`, and similar)
before any account logic runs. They cannot receive email, so a real user can
never use one. Staging testers need a real, deliverable domain.

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Validation failed",
    "details": [
      {
        "type": "value_error",
        "loc": ["body", "email"],
        "msg": "value is not a valid email address: The part after the @-sign is a special-use or reserved name that cannot be used with email.",
        "input": "placeholder@example.test",
        "ctx": {
          "reason": "The part after the @-sign is a special-use or reserved name that cannot be used with email."
        }
      }
    ]
  },
  "request_id": "51a0b45a35044541b3fd3a7bba38fb4e"
}
```

## `POST /auth/email/resend`: 503 on a failed send (capture 08)

Body: `{"email": "<address>"}`. When the provider fails, the response is the
same `OTP_SEND_FAILED` 503 as register (body identical apart from
`request_id`). Before this change it was a 500. **FE:** show `error.message`
and leave the resend button enabled; the failed attempt does not start the
60 s cooldown.

## `POST /auth/email/verify`: SMS failure is reported, not a 500 (capture 09)

When the email code is right but the phone SMS that follows fails:

```json
{
  "success": true,
  "data": {
    "email_verified": true,
    "phone_verified": false,
    "pin_set": false,
    "next_action": "phone_verification_required",
    "pin_setup_token": null,
    "tokens": null,
    "phone_otp_sent": false
  },
  "error": null,
  "request_id": "ccc671e55bf74a2cbab64d6980a48693"
}
```

Before, this answered 500 even though the email was already verified, and the
code could not be reused. **FE:** route on `next_action` as today. On the phone
screen, `phone_otp_sent: false` should not claim "a code is on its way"; show
the resend control.

Field-nesting note: `phone_otp_sent: false` means "no new code was sent now"
for two different reasons (cooldown, or a failed send). The phone screen
handles both the same way: offer resend.

## `POST /auth/phone/resend`: 503 on a failed send (capture 10)

Body: `{"phone": "<number>"}`. A failed SMS answers the same
`OTP_SEND_FAILED` 503 body. Before, it was a 500. A cooldown block still
answers 200 `{"phone_otp_sent": false}` as before. **FE:** show
`error.message`, keep the resend control enabled.

## Error codes to handle

| Code | Status | Endpoints | FE action |
|---|---|---|---|
| `OTP_SEND_FAILED` | 503 | register, email/resend, phone/resend | Show message; let the user tap again. Register retry resumes the account. |
| `USER_ALREADY_EXISTS` | 409 | register | Unchanged. |
| `RATE_LIMITED` | 429 | register (3/min/IP) | Unchanged. |
| `VALIDATION_ERROR` | 422 | register | Unchanged; `.test` domains land here. |

## Verification table

| Behaviour | Status |
|---|---|
| Register send failure answers 503 `OTP_SEND_FAILED` | verified live (01) |
| Retry with same email, phone, password resumes, 201, code sent | verified live (02) |
| Retry inside cooldown answers 201 with `email_otp_sent: false` | verified live (03) |
| Fresh signup carries `email_otp_sent: true` | verified live (04) |
| Different password still 409 | verified live (05) |
| Same phone, other email still 409 | verified live (06) |
| Register rate limit still 3/min | verified live (07) |
| Email resend send failure answers 503 | verified live (08) |
| Resumed signup's code verifies the email; SMS failure gives `phone_otp_sent: false` | verified live (09) |
| Phone resend send failure answers 503 | verified live (10) |
| `.test` domain rejected with 422 | verified live (11) |
| Real Resend / Termii provider errors take the same path | **not live**: providers were simulated by wrapping the fakes. The code catches any exception from `send_otp`, so a real provider error follows the same path; covered by unit tests, not by a real provider call. |
| Already verified email account cannot be resumed | unit test only (`test_retry_after_email_verified_is_still_user_already_exists`) |
