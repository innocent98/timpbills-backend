# FE integration guide: bank account intro fields (UI redesign gaps 11 and 12)

Backend PR: `feature/ui-account-bank-fields`. Every body below is copied from `docs/captures/ui-account-bank-fields/NN-*.json`, captured from the running app (local uvicorn, scratch Postgres + Redis, FAKE providers) by `scripts/capture_ui_account_bank_fields.py`. The Anchor account row was set directly in the scratch DB between calls; every response is real. Tokens and seeded identity are placeholders (`9000000001` and the masked phone ending `0999` are fake test values). This is a local capture, not staging. Anything not exercised live is marked **NOT LIVE**.

Paths are under `/api/v1`. Envelope `{ "success", "data", "error", "request_id" }`. Auth: bearer access token. These routes already existed; two fields changed. Nothing else about them moved.

## 1. `bank_name` before the account exists (gap 11)
`GET /account/bank` now returns the partner bank's name in `bank_name` **whenever the account has no bank name of its own yet**: for a user with no account row, and for rows that have not been given one. The "not started" state in your ledger is `status: "awaiting_bvn"` in this API (there is no `not_started` value).

* The name comes from server config (`ANCHOR_PARTNER_BANK_NAME`, default `"Providus Bank"`), so it can change without an app release. **Show it as is; do not hard code it.**
* **`bank_name` is no longer a signal that the account exists.** Use `status` and `account_number` for that. `account_number` stays `null` until the account is opened.
* Once the bank returns a name for the account, that name is returned instead, in the bank's own casing (capture 06: `"PROVIDUS BANK"`). The intro ticket (partner name) and the account card (bank's name) can therefore differ in casing; compare case-insensitively if you ever need to match them, and never show both.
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
  "request_id": "3a29dcc3da4742ed948bca6798532522"
}
```

New user, no account row (capture `02-bank-no-account-yet`, status 200):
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
  "request_id": "b54d1614523f4f368a98c21ff7f0ee0b"
}
```

A row exists but the bank has not returned a name (capture `03-bank-phone-reverify`, status 200):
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
  "request_id": "9ce6240580454f12a31728ce09439662"
}
```

Account opened (capture `06-bank-active`, status 200), the bank's own name wins:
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
  "request_id": "7d694e23fa6041b0a64c52ab1d0b7804"
}
```

## 2. `resend_available_in` on the phone code (gap 12)
`POST /account/bank/phone/start` now returns the resend cooldown in seconds. It is the server's real cooldown (`OTP_RESEND_COOLDOWN_SECONDS`), so start the timer from it instead of a local 60.

Success (capture `04-phone-start`, status 200). The SMS went to the fake provider, so no code is in the capture:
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
  "request_id": "95de4b1ca67544dd99a2ad44618772fe"
}
```

Asking again straight away (capture `05-phone-start-again-cooldown`, status 429). The timer exists so the user does not reach this; if they do, show the message:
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
  "request_id": "8249119f5ba84facaf96c995be075976"
}
```

* The cooldown applies to every code resend for the same user and purpose; `resend_available_in` counts from the code just sent.
* Other errors on this route are unchanged (see `docs/fe-integration-guide-anchor-accounts.md`).
* `POST /account/bank/phone/confirm` is unchanged.

## UX consequences
* Partner bank on the intro ticket can say "Providus Bank" while the account card later says "PROVIDUS BANK". Show one at a time.
* Do not enable the Resend button before the `resend_available_in` seconds have passed, and restart the timer on every successful start. A 429 `OTP_COOLDOWN_ACTIVE` means the local timer drifted: restart a fresh one.

## Verification table
| Behaviour | Verified |
|---|---|
| `bank_name` partner fallback for no row and for a row without a name | live (captures 02, 03) and automated tests |
| Bank's own name wins once present | live (capture 06) and automated tests |
| Flag off body is still `{"enabled": false}` | automated test only, **NOT LIVE** |
| `resend_available_in` equals the configured cooldown | live (capture 04: 60) and automated test with the setting |
| 429 inside the cooldown | live (capture 05) |
| Partner name value on staging and production | **NOT LIVE**: default `Providus Bank` is from the codebase's Anchor setup (Providus `000023` accounts); confirm the wording with Adebayo and set `ANCHOR_PARTNER_BANK_NAME` per environment if different |
