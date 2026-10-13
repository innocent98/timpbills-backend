# FE Integration Guide: password-reset code delivery (2026-10-13)

`POST /auth/password/forgot`: **request and response are unchanged.** What changed is *where the
code goes*: SMS and/or the account's verified email, depending on what the user typed. The reset
step (`POST /auth/password/reset`) is unchanged and accepts the code from either channel.

> Every body and status below was CAPTURED LIVE: uvicorn + Postgres 15 + Redis 7 (fake SMS/email
> providers) via `scripts/capture_password_reset_delivery.py` on 2026-10-13. Raw captures:
> `docs/fe-integration-captures/password-reset-delivery/`. Phone/email in requests are placeholders.
> Because the endpoint always answers `{ok:true}`, each capture also records `server_side_effects`
> read back from the DB (codes minted, per-channel audit rows). That block is NOT in the HTTP response.

## What the user experiences

| User types | Code arrives by | Capture |
|---|---|---|
| Phone (`080...`, `234...`, `+234...`) | SMS **and** email (if their email is verified) | 01 |
| Email (any case) | Email only | 05 |
| Email that was never verified | SMS to the account phone | 06 |
| Unknown phone/email | Nothing (same `200` response) | 03 |
| Same account again within 60 s | Nothing new; the code already sent stays valid | 02 |

One code per request, the same code in SMS and email. The reset screen takes either.

## Request

```json
{"identifier": "08000000000"}
```

## Responses (verbatim)

**200** (every non-error case above: sent, unknown account, cooldown), capture 01:

```json
{"success": true, "data": {"ok": true}, "error": null, "request_id": "6c987d8e0c214e52a9cbcd44ee5cda04"}
```

**429** per-IP limit (3 per minute), capture 04. Header `retry-after: 59`:

```json
{
  "success": false, "data": null,
  "error": {"code": "RATE_LIMITED", "message": "Too many requests. Please wait a moment and try again.",
            "details": {"retry_after_seconds": 59}},
  "request_id": "44cf06b8fc6e488587d188c1d91054d9"
}
```

**422** missing `identifier`, capture 07:

```json
{
  "success": false, "data": null,
  "error": {"code": "VALIDATION_ERROR", "message": "Validation failed",
            "details": [{"type": "missing", "loc": ["body", "identifier"], "msg": "Field required", "input": {}}]},
  "request_id": "c42cb7ffd107463dbaefa9413bfc1f8d"
}
```

**500** when every channel failed (SMS provider and email provider both down). **NOT captured live:**
the fake providers cannot fail over HTTP. Shape comes from the unit test
`test_every_channel_failing_raises` and the app's generic 500 handler. Treat any 5xx as "couldn't
send, try again"; nothing was left behind, so an immediate retry sends a fresh code.

## UX the app must surface

1. **Never tell the user which channel was used or whether the account exists.** The `200` is
   identical for "sent" and "no such account". Use: "If an account matches, we sent a reset code.
   Check your SMS and email."
2. **Say "SMS or email" on the reset screen**, not "phone": an email-only user gets no SMS.
3. **A second tap within 60 s sends nothing new** (still `200`). Don't promise a new code; the first
   one is still valid for 30 minutes.
4. **429** → show the message and wait `retry_after_seconds`.

## Verification table

| Behaviour | Status |
|---|---|
| Phone identifier → SMS + email, one code | Verified live (01) |
| Repeat within cooldown → nothing sent, 200 | Verified live (02) |
| Unknown identifier → 200, nothing sent | Verified live (03) |
| 429 shape + `retry-after` | Verified live (04) |
| Email identifier (mixed case) → email only | Verified live (05) |
| Unverified email → SMS fallback | Verified live (06) |
| 422 shape | Verified live (07) |
| SMS rejected → email still sent | Unit test only (`test_sms_rejection_still_delivers_email_and_logs_both`) |
| Email fails on email-only path → SMS fallback | Unit test only |
| All channels fail → 500, no cooldown left behind | Unit test only |
| Real carrier delivery (Termii DND route) | Not verifiable here: Termii dashboard only |
