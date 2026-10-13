# Password-reset OTP: email delivery + SMS resilience (design)

**Date:** 2026-10-13 · **Status:** approved by Adebayo 2026-10-13 · **Repos:** timpbills-backend, timpbills (copy only)

## Problem

Users report that the password-reset OTP never arrives. Investigation (staging + Termii dashboard):

- Our request is identical for every OTP: one template, sender `N-Alert`, channel `dnd`.
- Termii substitutes a network-facing sender ID on its DND route. The reporter's two attempts went out
  as `C-Alert` and were **rejected** at the carrier; a working attempt went out as `PVTAlert` and was delivered.
- Our `notification_logs` row said `sent` for the rejected ones: we record Termii *acceptance*, not delivery.
- Reset is SMS-only, yet the app asks for "Phone or Email" and says "check your phone or email". A user
  who types an email waits for an email that never comes.
- `_check_otp_cooldown`'s docstring lists `forgot_password`, but it was never called there: the only
  throttle was 3/min per IP.

A carrier-side rejection cannot be fixed in our code, so the fix is a second, independent channel.

## Decisions

| # | Decision | Why |
|---|---|---|
| D1 | Identifier is a **phone** → SMS to account phone **and** email to account email (if verified). | Survives a carrier/route rejection. |
| D2 | Identifier is an **email** → email only (if verified). Unverified email → SMS fallback. | Matches what the user typed; never sends a reset code to an address the owner never proved (typo'd address = takeover). Fallback avoids a silent no-op. |
| D3 | **One code**, sent on every channel. | Reset screen and `/password/reset` unchanged. |
| D4 | Channels are **isolated**: one failing is logged and the other still sends. Only if **every** attempted channel fails does the request error (500, as today). | No silent "ok" when nothing went out; no 500 when the user did get a code. |
| D5 | Reset-specific email: subject "Your Timpbills password reset code", body says "reset your password" + "ignore if you didn't request this". | The signup "Verify your email" template is wrong and a phishing-awareness gap. |
| D6 | Response stays generic `{ok:true}`; app copy stays generic ("If an account matches... check your SMS and email"). No masked destinations. | No account enumeration. |
| D7 | Per-account cooldown + daily cap via `_check_otp_cooldown(purpose=password_reset)`. Blocked → silent `{ok:true}`, no new code (previous code stays valid). | Two messages per request makes abuse cheaper; closes the docstring/code drift. |
| D8 | Each channel writes its own `notification_logs` row (event `otp`; sms/termii, email/resend). | Ops can see per-channel outcome. |
| D9 | Email-only path: if the email send fails, fall back to SMS. | Added after Opus review: keeps the old SMS route as a safety net. |
| D10 | If every channel fails, the minted code is deleted before the 500. | Added after Opus review: an undelivered code must not start the cooldown or eat the daily cap, or the retry is silently suppressed. |

## Out of scope (follow-ups)

- Termii delivery reports (store `message_id`, consume DLR webhook) so `sent` means *delivered*.
- Ask Termii why the `C-Alert` route rejects (message IDs from the dashboard).
- Pre-existing, raised in review: timing still differs between not-found/cooldown (instant) and sent (hash + network), and all-failed is 500 vs 200; SMS is sent without checking `is_phone_verified`; soft-deleted (grace window) accounts can still request codes.

## Contract

No request/response change. `POST /auth/password/forgot {identifier}` → `200 {ok:true}` (500 only if every channel failed).
