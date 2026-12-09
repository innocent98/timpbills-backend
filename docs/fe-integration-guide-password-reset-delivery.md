# FE Integration Guide: password-reset code delivery (2026-10-13, updated 2026-12-09)

`POST /auth/password/forgot`: **request and response are unchanged.** What changed is *where the
code goes*: SMS and/or the account's verified email, depending on what the user typed. The reset
step (`POST /auth/password/reset`) is unchanged and accepts the code from either channel.

> Every body and status below was CAPTURED LIVE: uvicorn + Postgres + Redis (fake SMS/email
> providers) via `scripts/capture_password_reset_delivery.py`, re-run on 2026-12-09 (captures 01 to 10). Raw captures:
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
| Phone the user never verified | Email only (if their email is verified); never an SMS | 08 |
| Neither phone nor email verified | Nothing (same `200`): finish sign-up first | 09 |
| Account in the 30-day deletion grace window | Nothing (same `200`) | 10 |
| Same account again within 60 s | Nothing new; the code already sent stays valid | 02 |

One code per request, the same code in SMS and email. The reset screen takes either.

## Request

```json
{"identifier": "08000000000"}
```

## Responses (verbatim)

**200** (every non-error case above: sent, unknown account, cooldown), capture 01:

```json
{"success": true, "data": {"ok": true}, "error": null, "request_id": "3106859e77b04d52a93fc72014ac8371"}
```

**429** per-IP limit (3 per minute), capture 04. Header `retry-after: 59`:

```json
{
  "success": false, "data": null,
  "error": {"code": "RATE_LIMITED", "message": "Too many requests. Please wait a moment and try again.",
            "details": {"retry_after_seconds": 59}},
  "request_id": "72126a7f21f64b6e9a881a55ff345b39"
}
```

**422** missing `identifier`, capture 07:

```json
{
  "success": false, "data": null,
  "error": {"code": "VALIDATION_ERROR", "message": "Validation failed",
            "details": [{"type": "missing", "loc": ["body", "identifier"], "msg": "Field required", "input": {}}]},
  "request_id": "2a1daf91d1dc4f97b4e176b02ebd3841"
}
```

**No 5xx for a delivery failure any more (changed 2026-12-09).** The handler now answers `200` immediately and sends in the
background, so when every channel fails (SMS provider and email provider both down) the app still sees the same `200`.
The failure is logged server-side and the failed code is dropped, so tapping again sends a fresh one. **NOT captured
live:** the fake providers cannot fail; the handler's background-failure behaviour is pinned by
`tests/api/test_forgot_password_background.py`. Treat "no code arrived" as the only signal: offer "Resend" after the 60 s cooldown.

## UX the app must surface

1. **Never tell the user which channel was used or whether the account exists.** The `200` is
   identical for "sent" and "no such account". Use: "If an account matches, we sent a reset code.
   Check your SMS and email."
2. **Say "SMS or email" on the reset screen**, not "phone": an email-only user gets no SMS.
3. **A second tap within 60 s sends nothing new** (still `200`). Don't promise a new code; the first
   one is still valid for 30 minutes.
4. **429** → show the message and wait `retry_after_seconds`.
5. **Users who never verified their phone or email get no code** (captures 08, 09), and an account that is in the deletion grace window gets none (10). The `200` is identical, so say nothing different; if support is contacted, the cause is the unverified phone or the deletion.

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
| All channels fail → still `200`, failed code dropped (no cooldown left behind) | Unit tests only (`test_every_channel_failing_raises` for the service, `test_forgot_password_background.py` for the handler) |
| Unverified phone → email only, no SMS | Verified live (08) |
| Nothing verified → nothing sent, 200 | Verified live (09) |
| Deletion grace window → nothing sent, 200 | Verified live (10) |
| Real carrier delivery (Termii DND route) | Not verifiable here: Termii dashboard only |
