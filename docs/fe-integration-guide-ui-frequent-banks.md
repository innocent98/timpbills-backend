# FE integration guide: frequently used banks (UI redesign gap 3)

Backend PR: `feature/ui-frequent-banks`. Every body below is copied from `docs/captures/ui-frequent-banks/NN-*.json`, captured from the running app (local uvicorn, scratch Postgres + Redis, FAKE Anchor client) by `scripts/capture_ui_frequent_banks.py`. The caller's bank transfers were inserted straight into the scratch DB (same columns the money service writes); every response is real. Tokens and seeded identity are placeholders. This is a local capture, not staging. Anything not exercised live is marked **NOT LIVE**.

Paths are under `/api/v1`. Envelope `{ "success", "data", "error", "request_id" }`. Auth: bearer access token. No PIN token. No build gate.

## What it is, in the app's terms
The **"Frequently used" banks** strip at the top of Select bank (Send to bank). It is **the signed-in user's own** most used banks, taken from their own bank transfers. It is not a popularity ranking across users. A user with no bank transfers gets an empty list: hide the strip (do not show a default set).

## GET /transfers/banks/frequent?limit=5
* `limit` 1 to 20, default 5. Outside that range is 422.
* **Same gate as `GET /transfers/banks`** (bank transfers switched on, account ready): when that returns 503 or 409 this does too. Call it right after the bank list, or skip it when the list failed.
* Ranking: how often the bank was used in the user's last 200 bank transfers that are pending, processing or settled (failed and refunded sends do not count), ties to the most recent. Counts are not returned.
* Each row is `{ "code", "name", "logo_url" }`, the same fields and values as a row of `GET /transfers/banks`. The `name` is the bank's **current** name from that list. A bank the list no longer has is left out, so every row can be selected on the screen.
* `logo_url` is our own hosted logo for that bank, or `null` when we have no file: show the initials avatar. It is the same URL the bank list gives for that code; see `docs/fe-integration-guide-bank-logo-url.md`. The logo folder ships empty, so in these captures (and at launch) every value is `null`.
* Transfers to a Timpbills (Providus) account are P2P sends, not bank transfers, so Providus appears here only if the user has bank-sent to it before the P2P route existed; the list never invents it.

No token (capture `01-frequent-no-token`, status 401):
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
  "request_id": "d97a1cad0bee46188573b4c702647b85"
}
```

No bank transfers yet (capture `02-frequent-no-history`, status 200): hide the strip.
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "banks": []
  },
  "error": null,
  "request_id": "872871c45e6b4f5188721185f079bac3"
}
```

With history (capture `03-frequent-with-history`, status 200). Seeded: GTBANK x3, ACCESS x2 (one still processing), UBA once but failed (not counted), and one code the bank list no longer has (dropped):
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "banks": [
      {
        "code": "000013",
        "name": "GTBANK PLC",
        "logo_url": "http://127.0.0.1:8020/static/bank-logos/000013.png?v=60fc091911"
      },
      {
        "code": "000014",
        "name": "ACCESS BANK",
        "logo_url": "http://127.0.0.1:8020/static/bank-logos/000014.png?v=8dfb27c112"
      }
    ]
  },
  "error": null,
  "request_id": "09917e118d8446bea74f9a943a232252"
}
```

`limit=1` (capture `04-frequent-limit-1`, status 200):
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "banks": [
      {
        "code": "000013",
        "name": "GTBANK PLC",
        "logo_url": "http://127.0.0.1:8020/static/bank-logos/000013.png?v=60fc091911"
      }
    ]
  },
  "error": null,
  "request_id": "8828993619a74154883bd29c053e7cc4"
}
```

`limit=0` (capture `05-frequent-limit-0`, status 422):
Status 422
Body:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Validation failed",
    "details": [
      {
        "type": "greater_than_equal",
        "loc": [
          "query",
          "limit"
        ],
        "msg": "Input should be greater than or equal to 1",
        "input": "0",
        "ctx": {
          "ge": 1
        }
      }
    ]
  },
  "request_id": "db3e0bc38b0a4fa89589e177f6d2e6e2"
}
```

The bank list the names come from (capture `06-bank-list-for-comparison`) is the existing `GET /transfers/banks`; unchanged.

Bank transfers switched off (capture `07-frequent-switch-off`, status 503, the same refusal as the bank list):
Status 503
Body:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "PAYMENTS_UNAVAILABLE",
    "message": "Payments are paused for a moment. No money left your account. Please try again shortly.",
    "details": null
  },
  "request_id": "fab399a2e6544485959791f7afc2014a"
}
```

## UX consequences
* Show the strip only when `banks` is not empty. Never pad it with guessed banks.
* Tapping a row selects the bank exactly like picking it from the full list; the code is the one the resolve endpoint takes.
* Do not label the strip "popular". It is the user's own history.
* Refresh after a successful bank send; there is nothing to poll.

## Verification table
| Behaviour | Verified |
|---|---|
| Ranking, ignoring failed sends and names from the live list, dropped unknown code, `limit`, 401, 422, 503 switch off | live (local, captures 01 to 07) and automated tests |
| Ties go to the most recent; in-flight sends count; other users' sends never count | automated tests only (`tests/api/test_frequent_banks.py`), **NOT LIVE** |
| 409 `ACCOUNT_NOT_READY` (account not open) | follows the shared gate; covered for the bank list in `tests/api/test_bank_resolve.py`, **NOT LIVE** here |
| `logo_url` on this endpoint: real URL when we have the file, `null` when not | live: captures 03 and 04 show real URLs (GTBank, Access) from the logo files merged in #120; capture 06 (bank list) shows the same URLs and a `null` for a bank without a file. Null path also in automated test `test_logo_url_from_our_files_or_null` |
| Real bank list size (292 banks on Anchor sandbox) | **NOT LIVE**: the fake list has five banks |
