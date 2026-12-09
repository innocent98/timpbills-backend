# FE integration guide: bank account intro fields (UI redesign gaps 11 and 12)

Backend PR: `feature/ui-account-bank-fields`. Every body below is copied from `docs/captures/ui-account-bank-fields/NN-*.json`, captured from the running app (local uvicorn, scratch Postgres + Redis, FAKE providers) by `scripts/capture_ui_account_bank_fields.py`. The Anchor account row was set directly in the scratch DB between calls; every response is real. Tokens and seeded identity are placeholders (`9000000001` and the masked phone ending `0999` are fake test values). This is a local capture, not staging. Anything not exercised live is marked **NOT LIVE**.

Paths are under `/api/v1`. Envelope `{ "success", "data", "error", "request_id" }`. Auth: bearer access token. These routes already existed; two fields changed. Nothing else about them moved.

## 1. `bank_name` before the account exists (gap 11)
`GET /account/bank` can now name the partner bank in `bank_name` **while the account has no bank name of its own**: for a user with no account row, and for rows the bank has not named yet. The "not started" state in your ledger is `status: "awaiting_bvn"` in this API (there is no `not_started` value).

* **The value is set per environment** (`ANCHOR_PARTNER_BANK_NAME`), never in code: Anchor's sandbox (staging) issues Providus accounts, live Anchor issues 9PSB. **When the environment does not set it, `bank_name` is `null` before the account exists**, exactly as before this change. Values set from env (PR #116): **staging returns `"Providus Bank"`, production returns `"9PSB"`** (Adebayo, 2026-12-09). Any other environment without the setting returns `null`. So handle both: show the name when it is a string, hide the line when it is `null`. Never hard code a bank name in the app.
* **`bank_name` is not a signal that the account exists.** Use `status` and `account_number` for that. `account_number` stays `null` until the account is opened.
* Once the bank returns a name for the account, that name is returned instead, in the bank's own casing (capture 07: `"PROVIDUS BANK"`). The intro ticket and the account card can therefore differ in casing; never show both.
* When the feature is switched off for the user, the body is still `{"enabled": false}` with no `bank_name`.

No token (capture `01-bank-no-token`, status 401):
Status 401
Body:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "UNAUTHORIZED",
    "message": "Missing credentials",
    "details": null
  },
  "request_id": "1784dd9dbc6948e38710076ef3ad4c94"
}
```

New user, no account row, **setting unset** (capture `02-bank-no-account-yet-unset`, status 200). This is what production returns until its value is set:
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "awaiting_bvn",
    "account_number": null,
    "account_name": null,
    "bank_name": null,
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": true,
    "activation_available": false,
    "receiving_enabled": false
  },
  "error": null,
  "request_id": "28ac3e9f19324926805b8d13f789266d"
}
```

New user, no account row, server started with `ANCHOR_PARTNER_BANK_NAME=Providus Bank` (the staging value) (capture `03-bank-no-account-yet-set`, status 200):
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "awaiting_bvn",
    "account_number": null,
    "account_name": null,
    "bank_name": "Providus Bank",
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": true,
    "activation_available": false,
    "receiving_enabled": false
  },
  "error": null,
  "request_id": "5fa5839fa1fe4e47aeaf37bed4ef3046"
}
```

A row exists but the bank has not returned a name, same server (capture `04-bank-phone-reverify`, status 200):
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "phone_reverify",
    "account_number": null,
    "account_name": null,
    "bank_name": "Providus Bank",
    "bvn_phone_masked": "\u2022\u2022\u2022\u2022\u2022\u2022\u20220999",
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": true,
    "activation_available": false,
    "receiving_enabled": false
  },
  "error": null,
  "request_id": "9512058b29b74d9b8586605a677df73c"
}
```

Account opened (capture `07-bank-active`, status 200), the bank's own name wins:
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "active",
    "account_number": "9000000001",
    "account_name": "TEST USER",
    "bank_name": "PROVIDUS BANK",
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": true,
    "activation_available": false,
    "receiving_enabled": true
  },
  "error": null,
  "request_id": "b1e1a5685ed149e9a41f10c6ac05d56a"
}
```

## 2. `resend_available_in` on the phone code (gap 12)
`POST /account/bank/phone/start` now returns the resend cooldown in seconds. It is the server's real cooldown (`OTP_RESEND_COOLDOWN_SECONDS`), so start the timer from it instead of a local 60.

Success (capture `05-phone-start`, status 200). The SMS went to the fake provider, so no code is in the capture:
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "sent": true,
    "resend_available_in": 60
  },
  "error": null,
  "request_id": "3ec62fdfac1f4107ae0009b357c1d4e3"
}
```

Asking again straight away (capture `06-phone-start-again-cooldown`, status 429). The timer exists so the user does not reach this; if they do, show the message:
Status 429
Body:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "OTP_COOLDOWN_ACTIVE",
    "message": "Please wait a minute before asking for another code.",
    "details": null
  },
  "request_id": "f4b73cec92e54a1cade73ae2176419a5"
}
```

* The cooldown applies to every code resend for the same user and purpose; `resend_available_in` counts from the code just sent.
* Other errors on this route are unchanged (see `docs/fe-integration-guide-anchor-accounts.md`).
* `POST /account/bank/phone/confirm` is unchanged.

## UX consequences
* The partner bank line is optional: `null` means hide it. Its text can differ from the account card's later `bank_name` (casing, or a different bank between staging and production). Show one at a time.
* Do not enable the Resend button before the `resend_available_in` seconds have passed, and restart the timer on every successful start. A 429 `OTP_COOLDOWN_ACTIVE` means the local timer drifted: restart a fresh one.

## Verification table
| Behaviour | Verified |
|---|---|
| `bank_name` null before the account when the setting is unset | live (capture 02) and automated tests |
| Partner fallback for no row and for a row without a name when set | live (captures 03, 04) and automated tests |
| Bank's own name wins once present | live (capture 07) and automated tests |
| Flag off body is still `{"enabled": false}` | automated test only, **NOT LIVE** |
| `resend_available_in` equals the configured cooldown | live (capture 05: 60) and automated test with the setting |
| 429 inside the cooldown | live (capture 06) |
| Staging `"Providus Bank"` and production `"9PSB"` | **NOT LIVE**: set in each environment's encrypted env by PR #116; the capture used a local value with the staging wording |
