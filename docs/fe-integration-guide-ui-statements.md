# FE integration guide: account statements (UI redesign gap 7)

Backend PR: `feature/ui-statements`. Every body, header and status below is copied from `docs/captures/ui-statements/NN-*.json`, captured from the running app (local uvicorn, scratch Postgres + Redis, FAKE Anchor client) by `scripts/capture_ui_statements.py`. The caller's transactions were inserted straight into the scratch DB; every response is real. Tokens, ids and seeded identity are placeholders (the name in the PDF is the seeded test user, not a real person). This is a local capture, not staging. Anything not exercised live is marked **NOT LIVE**.

Paths are under `/api/v1`. JSON responses use the envelope `{ "success", "data", "error", "request_id" }`. **The two download formats are not JSON**: success is the raw file (`text/csv` or `application/pdf`), errors are JSON. Auth: bearer access token. No PIN token. No build gate (`426`) on these routes.

## What it is, in the app's terms
The **Statements** screen: a list of months the user can download, and a download as **CSV** or **PDF**. The file is the signed-in user's own transactions for the range, generated on request and never stored: there is no "preparing" state and nothing to poll. A month is a ready-made range, but any range of 1 to 366 days works (Lagos calendar days, both ends inclusive).

## 1. GET /statements: the month list
* Newest first, at most 12 months, from the month of the user's first transaction. A user with no transactions gets `"statements": []`.
* `ready: false` is the **running month**: the file would be partial. Show it as "so far" or disable it, your call; the download still works for it.
* Use `from` and `to` from the row as the query for the download. `id` and `period` are the same `YYYY-MM` string.

No token (capture `01-list-no-token`, status 401):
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
  "request_id": "72e9a9d6e6b4450088a773220f3fe8b2"
}
```

Signed in (capture `02-list`, status 200):
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "statements": [
      {
        "id": "2026-12",
        "period": "2026-12",
        "from": "2026-12-01",
        "to": "2026-12-31",
        "ready": false
      },
      {
        "id": "2026-11",
        "period": "2026-11",
        "from": "2026-11-01",
        "to": "2026-11-30",
        "ready": true
      },
      {
        "id": "2026-10",
        "period": "2026-10",
        "from": "2026-10-01",
        "to": "2026-10-31",
        "ready": true
      },
      {
        "id": "2026-09",
        "period": "2026-09",
        "from": "2026-09-01",
        "to": "2026-09-30",
        "ready": true
      },
      {
        "id": "2026-08",
        "period": "2026-08",
        "from": "2026-08-01",
        "to": "2026-08-31",
        "ready": true
      },
      {
        "id": "2026-07",
        "period": "2026-07",
        "from": "2026-07-01",
        "to": "2026-07-31",
        "ready": true
      },
      {
        "id": "2026-06",
        "period": "2026-06",
        "from": "2026-06-01",
        "to": "2026-06-30",
        "ready": true
      },
      {
        "id": "2026-05",
        "period": "2026-05",
        "from": "2026-05-01",
        "to": "2026-05-31",
        "ready": true
      },
      {
        "id": "2026-04",
        "period": "2026-04",
        "from": "2026-04-01",
        "to": "2026-04-30",
        "ready": true
      },
      {
        "id": "2026-03",
        "period": "2026-03",
        "from": "2026-03-01",
        "to": "2026-03-31",
        "ready": true
      },
      {
        "id": "2026-02",
        "period": "2026-02",
        "from": "2026-02-01",
        "to": "2026-02-28",
        "ready": true
      },
      {
        "id": "2026-01",
        "period": "2026-01",
        "from": "2026-01-01",
        "to": "2026-01-31",
        "ready": true
      }
    ]
  },
  "error": null,
  "request_id": "9dd67c856083471e8fb7263cc9ecdece"
}
```

## 2. GET /statements/download?from=YYYY-MM-DD&to=YYYY-MM-DD&format=csv|pdf
* `from`, `to`: Africa/Lagos calendar days, inclusive, **send local dates not UTC instants**. `format` is required and is exactly `csv` or `pdf` (lowercase).
* Range 1 to **366 days**, and at most **5000 transactions**; otherwise 422 (below).
* **Rate limit: 10 requests per hour per user** across both formats (requests that pass auth and validation count, including the two 422s that come from the range or size checks). The 11th gets 429.
* The response is a file download: `Content-Disposition: attachment; filename="timpbills-statement-<from>-to-<to>.<ext>"`, `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`. **Do not run it through the JSON decoder or the Dio envelope interceptor on success.** Use a bytes response type, check the status first, and decode as the JSON envelope only when the status is not 200.
* **Do not cache the file in the app and do not put it in shared storage by default.** It holds the user's whole history for the period. Hand it to the OS share sheet or open it in a viewer, and let the user decide.

### CSV
No token (capture `03-download-no-token`, status 401):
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
  "request_id": "cda9626c923f45a8ab7181ee395928af"
}
```

Success (capture `04-download-csv`, status 200). The capture stores the CSV body as one JSON string per line so it can be read here; on the wire it is a single `text/csv; charset=utf-8` body with `\r\n` line endings:
Status 200
Headers:
```
content-disposition: attachment; filename="timpbills-statement-2026-11-01-to-2026-11-30.csv"
cache-control: no-store
x-content-type-options: nosniff
content-type: text/csv; charset=utf-8
```
Body:
```csv
Date,Reference,Type,Description,Status,Credit,Debit
2026-11-02 09:00,TMPST000000001,Wallet funding,Wallet funding,success,120000.00,
2026-11-03 10:00,TMPST000000002,Transfer sent,To Ada Obi: Lunch,success,,2500.00
2026-11-04 11:00,TMPST000000003,Bank transfer,"To Rent Landlord, ACCESS BANK",success,,30000.00
2026-11-04 11:00,TMPST000000004,Transfer fee,Transfer fee,success,,10.00
2026-11-05 08:00,TMPST000000005,Airtime,Airtime,success,,1000.00
2026-11-06 10:00,TMPST000000006,Data,Data,failed,,2000.00
2026-11-06 10:00,TMPST000000007,Refund,Refund,success,2000.00,
2026-11-07 12:00,TMPST000000008,Transfer received,From Ben Eze,success,4000.00,
2026-11-08 13:00,TMPST000000009,Transfer sent,To =HYPERLINK(1): +cmd|x,success,,700.00
2026-11-09 14:00,TMPST000000010,Gift card,Gift card,pending,,5000.00

Total credits,124000.00
Total debits,39210.00
```

Reading it:
* Columns, in this order: `Date,Reference,Type,Description,Status,Credit,Debit`. `Date` is `YYYY-MM-DD HH:MM` in **Africa/Lagos**.
* **Credit and Debit are mutually exclusive per row**; the empty one is an empty cell, not `0.00`. Amounts are plain decimal strings with two places and no thousands separator or currency symbol.
* Every transaction in the range is a row, **including `failed` ones**. The totals at the bottom ignore them (see UX consequences). `Status` is the transaction status string (`success`, `pending`, `failed`, and so on).
* After the rows: a blank line, then `Total credits,<amount>` and `Total debits,<amount>`.
* Free text from other people (names, narrations) is guarded against spreadsheet formula injection: a cell that would start with `=`, `+`, `-`, `@`, tab or carriage return gets a leading `'`. In the capture the `=HYPERLINK(1)` payload sits after `To ` so it is not at the start of the cell and is left as typed. Do not strip a leading `'` on the phone; it is part of the guard.
* Only a fixed set of fields is ever printed (time, reference, type label, who it was to or from, narration, plan name, status, amount). Account numbers, card data and provider references are never printed. Capture `06-download-csv-october` seeded those into the row on purpose:
Status 200
Headers:
```
content-disposition: attachment; filename="timpbills-statement-2026-10-01-to-2026-10-31.csv"
cache-control: no-store
x-content-type-options: nosniff
content-type: text/csv; charset=utf-8
```
Body:
```csv
Date,Reference,Type,Description,Status,Credit,Debit
2026-10-12 10:00,TMPST000000011,Transfer sent,To Chi Ade,success,,1500.00

Total credits,0.00
Total debits,1500.00
```

### PDF
Success (capture `05-download-pdf`, status 200). The capture does not embed the bytes; it records the headers and the size. **The real file is committed at `docs/captures/ui-statements/download-pdf.sample.pdf`**, rendered and read back with `pdftotext`:
Status 200
Headers:
```
content-disposition: attachment; filename="timpbills-statement-2026-11-01-to-2026-11-30.pdf"
cache-control: no-store
x-content-type-options: nosniff
content-type: application/pdf
```
Body:
```
<2473 bytes of application/pdf, starts b'%PDF-1.4'>
```
```
Timpbills
Account statement

Name:      Capture Tester
Account:   9000000001
Period:    2026-11-01 to 2026-11-30   (Africa/Lagos)
Created:   2026-12-09 19:35

Date             Reference              Description                    Status          Credit       Debit
---------------------------------------------------------------------------------------------------------
2026-11-02 09:00 TMPST000000001         Wallet funding                 success      120000.00
2026-11-03 10:00 TMPST000000002         To Ada Obi: Lunch              success                    2500.00
2026-11-04 11:00 TMPST000000003         To Rent Landlord, ACCESS BANK success                    30000.00
2026-11-04 11:00 TMPST000000004         Transfer fee                   success                      10.00
2026-11-05 08:00 TMPST000000005         Airtime                        success                    1000.00
2026-11-06 10:00 TMPST000000006         Data                           failed                     2000.00
2026-11-06 10:00 TMPST000000007         Refund                         success        2000.00
2026-11-07 12:00 TMPST000000008         From Ben Eze                   success        4000.00
2026-11-08 13:00 TMPST000000009         To =HYPERLINK(1): +cmd|x       success                     700.00
2026-11-09 14:00 TMPST000000010         Gift card                      pending                    5000.00
---------------------------------------------------------------------------------------------------------
Total credits: 124000.00    Total debits: 39210.00
Totals leave out failed and refunded transactions and refund credits.
10 transaction(s).
```
* Plain monospaced A4 pages. The title, name, account number, period, "created" time and column headings **repeat on every page**. It is a simple generated PDF (no logo, no fonts to embed), by design: it opens in any viewer and is cheap to build. The PDF font covers Latin-1 only: accented letters such as `ë` and `Ñ` print as typed (checked on a local sample, not in the committed capture), but characters outside Latin-1, for example Yoruba `ẹ` and `ọ` or any non-Latin script, print as `?`. The CSV is UTF-8 and keeps every character. If a user's name matters on paper, tell them the CSV is exact. The replacement rule is covered by `tests/utils/test_simple_pdf.py`.
* "Account" is the user's Timpbills (Anchor) account number, shown in full on the user's own statement. `9000000001` in the capture is a **placeholder** issued by the fake Anchor client, not a real account.
* The totals line is the same rule as the CSV.

### Errors
End before start, or longer than 366 days (captures `07-download-end-before-start` and `08-download-too-long`, both status 422 with the same body):
Status 422
Body:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "INVALID_RANGE",
    "message": "Choose a range of 1 to 366 days, with the end date on or after the start.",
    "details": null
  },
  "request_id": "1c1f21cad085451ebda221fcc2df8b7a"
}
```

More than 5000 transactions in the period (capture `09-download-too-large`, status 422):
Status 422
Body:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "STATEMENT_TOO_LARGE",
    "message": "That period has more than 5000 transactions. Choose a shorter period.",
    "details": null
  },
  "request_id": "6c200a8e5a4c48358066d17675f815e2"
}
```

Missing `to` (capture `10-download-missing-to`, status 422):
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
        "type": "missing",
        "loc": [
          "query",
          "to"
        ],
        "msg": "Field required",
        "input": null
      }
    ]
  },
  "request_id": "75eacf068f3d4eb9bea1492becb17e70"
}
```

Bad `format` (capture `11-download-bad-format`, status 422):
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
        "type": "literal_error",
        "loc": [
          "query",
          "format"
        ],
        "msg": "Input should be 'csv' or 'pdf'",
        "input": "xlsx",
        "ctx": {
          "expected": "'csv' or 'pdf'"
        }
      }
    ]
  },
  "request_id": "3c0e6d90f383484eaf3d391be7f12879"
}
```

Rate limited, the 11th request inside the hour (capture `12-download-rate-limited`, status 429, with a `Retry-After` header in seconds):
Status 429
Headers:
```
retry-after: 3600
content-type: application/json
```
Body:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RATE_LIMITED",
    "message": "Too many requests. Please wait a moment and try again.",
    "details": {
      "retry_after_seconds": 3600
    }
  },
  "request_id": "a50bc9a587714c4a9cc0de9b267c5443"
}
```

| Status | `error.code` | When | What the FE shows |
|---|---|---|---|
| 401 | `UNAUTHORIZED` (capture 03) | no or expired token | the normal sign-in flow |
| 422 | `INVALID_RANGE` | `to` before `from`, or more than 366 days | "Choose a range of up to a year." Prefer to prevent it in the date picker. |
| 422 | `STATEMENT_TOO_LARGE` | more than 5000 transactions | "That period has too many transactions. Choose a shorter one." Offer the month list. |
| 422 | `VALIDATION_ERROR` | missing or malformed `from`, `to`, `format`; an impossible date such as 30 February | a bug in the app, not a user mistake: log it |
| 429 | `RATE_LIMITED` | more than 10 downloads in an hour | "You have downloaded a lot of statements. Try again in about an hour." Use `error.details.retry_after_seconds`. |

`error.message` is safe to show for `INVALID_RANGE` and `STATEMENT_TOO_LARGE`. For `VALIDATION_ERROR` do not show it.

## 3. UX consequences the FE must surface
* **The statement lists failed transactions but does not count them.** A failed purchase shows as a row with status `failed`, and the totals at the bottom leave it out, together with refunded originals and the `refund` credit rows that cancel them. So the totals will not equal the sum of the rows. Say so under the download button ("Totals leave out failed and refunded transactions"); the PDF already prints that sentence.
* **Pending and processing money is counted** in the debit total. A pending transfer that later fails is listed as `failed` on a statement downloaded afterwards, and drops out of the totals.
* **The running month is partial.** `ready: false` means more rows will land today.
* **Ten downloads an hour.** Do not generate a file on a screen open or a preview; only on an explicit tap. Do not auto-retry a failed download in a loop.
* **The file is sensitive.** Offer share or save, never upload it anywhere on the user's behalf and never keep a copy in app storage after sharing.
* **Times are Lagos time** in both formats, whatever the phone's timezone says.
* A very heavy user can hit `STATEMENT_TOO_LARGE` on a whole year; the month list always works.

## 4. Verification table
| Behaviour | Verified |
|---|---|
| Month list (shape, newest first, `ready: false` on the running month, 12 month cap) | live (local, capture 02) |
| CSV content, column order, totals ignoring failed and refund rows | live (capture 04, totals checked by hand against the seed: credits 120000 + 4000, debits 2500 + 30000 + 10 + 1000 + 700 + 5000) |
| Hidden fields never printed | live (capture 06 seeded `account_number` and `provider_ref`) |
| PDF is a valid file, header repeats, text layout | live (sample file in the captures, read back with `pdftotext`) |
| Multi-page PDF header repeat | automated tests only (the live capture month fits on one page), **NOT LIVE** |
| 401, `INVALID_RANGE`, `STATEMENT_TOO_LARGE`, `VALIDATION_ERROR`, 429 with `Retry-After` | live (captures 03, 07 to 12) |
| 5000 row ceiling | live (capture 09, 5001 seeded rows) |
| Another user's rows never appear | automated tests only (`tests/api/test_statements.py`), **NOT LIVE** (one live user) |
| Formula injection guard on a cell that starts with `=` | automated tests only, **NOT LIVE** (the live payload was mid-cell) |
| Opening the PDF in the iOS or Android viewer, share sheet | **NOT LIVE** (needs the app) |
| Production data volumes and timing | **NOT LIVE** |
