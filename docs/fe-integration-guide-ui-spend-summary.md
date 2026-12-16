# FE integration guide: spend summary and transaction category (UI redesign gaps 6 and 5)

Backend PR: `feature/ui-spend-summary`. Every body below is copied from `docs/captures/ui-spend-summary/NN-*.json`, captured from the running app (local uvicorn, scratch Postgres + Redis, FAKE Anchor client) by `scripts/capture_ui_spend_summary.py`. The caller's transactions were inserted straight into the scratch DB (same columns the money services write); every response is real. Tokens and seeded identity are placeholders. This is a local capture, not staging. Anything not exercised live is marked **NOT LIVE**.

Paths are under `/api/v1`. Envelope `{ "success", "data", "error", "request_id" }`. Auth: bearer access token. No PIN token.

## What it is, in the app's terms
* **Home "Spent this week"** and the **Transactions month strip (Money in / Money out)** read one endpoint that adds up the user's whole ledger for a date range on the server. Stop summing the first page of `/transactions` on the phone.
* **Category** is what a transfer was for (the chips on Send amount). It is stored on the transaction and returned on `/transactions` rows.

## 1. GET /transactions/summary?from=YYYY-MM-DD&to=YYYY-MM-DD&group=day
* `from` and `to` are **Africa/Lagos calendar days, both inclusive**. Send local dates, not UTC instants. Home week = Monday to Sunday (send both dates).
* Range 1 to **93 days**. Longer, or `to` before `from`, is 422 `INVALID_RANGE`.
* `group=day` (default) returns one entry per day in the range, **zero-filled**. `group=none` returns `"days": null` (the key is present, null).

Week (capture `02-summary-week`, status 200). Monday to Sunday, 7 December to 13 December:
```json
{
  "success": true,
  "data": {
    "from": "2026-12-07",
    "to": "2026-12-13",
    "currency": "NGN",
    "money_in": "124000.00",
    "money_out": "50660.00",
    "days": [
      {
        "date": "2026-12-07",
        "in": "120000.00",
        "out": "3500.00"
      },
      {
        "date": "2026-12-08",
        "in": "0.00",
        "out": "31560.00"
      },
      {
        "date": "2026-12-09",
        "in": "4000.00",
        "out": "15600.00"
      },
      {
        "date": "2026-12-10",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-11",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-12",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-13",
        "in": "0.00",
        "out": "0.00"
      }
    ],
    "by_category": [
      {
        "category": "rent",
        "out": "30000.00"
      },
      {
        "category": "bills",
        "out": "9000.00"
      },
      {
        "category": "shopping",
        "out": "5000.00"
      },
      {
        "category": "food",
        "out": "4000.00"
      },
      {
        "category": "transport",
        "out": "1000.00"
      },
      {
        "category": "family",
        "out": "900.00"
      },
      {
        "category": "other",
        "out": "700.00"
      },
      {
        "category": "fees",
        "out": "60.00"
      }
    ]
  },
  "error": null,
  "request_id": "33e1efa9d19e49e490383abd83cd0827"
}
```
Month (capture `03-summary-month`). 31 entries in `days` (the full body, not trimmed):
```json
{
  "success": true,
  "data": {
    "from": "2026-12-01",
    "to": "2026-12-31",
    "currency": "NGN",
    "money_in": "124000.00",
    "money_out": "62660.00",
    "days": [
      {
        "date": "2026-12-01",
        "in": "0.00",
        "out": "2400.00"
      },
      {
        "date": "2026-12-02",
        "in": "0.00",
        "out": "2400.00"
      },
      {
        "date": "2026-12-03",
        "in": "0.00",
        "out": "2400.00"
      },
      {
        "date": "2026-12-04",
        "in": "0.00",
        "out": "2400.00"
      },
      {
        "date": "2026-12-05",
        "in": "0.00",
        "out": "2400.00"
      },
      {
        "date": "2026-12-06",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-07",
        "in": "120000.00",
        "out": "3500.00"
      },
      {
        "date": "2026-12-08",
        "in": "0.00",
        "out": "31560.00"
      },
      {
        "date": "2026-12-09",
        "in": "4000.00",
        "out": "15600.00"
      },
      {
        "date": "2026-12-10",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-11",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-12",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-13",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-14",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-15",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-16",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-17",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-18",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-19",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-20",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-21",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-22",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-23",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-24",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-25",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-26",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-27",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-28",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-29",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-30",
        "in": "0.00",
        "out": "0.00"
      },
      {
        "date": "2026-12-31",
        "in": "0.00",
        "out": "0.00"
      }
    ],
    "by_category": [
      {
        "category": "rent",
        "out": "30000.00"
      },
      {
        "category": "food",
        "out": "16000.00"
      },
      {
        "category": "bills",
        "out": "9000.00"
      },
      {
        "category": "shopping",
        "out": "5000.00"
      },
      {
        "category": "transport",
        "out": "1000.00"
      },
      {
        "category": "family",
        "out": "900.00"
      },
      {
        "category": "other",
        "out": "700.00"
      },
      {
        "category": "fees",
        "out": "60.00"
      }
    ]
  },
  "error": null,
  "request_id": "693f2e2d2caf41bab1680f967a0eb76b"
}
```
`group=none` (capture `05-summary-group-none`):
```json
{
  "success": true,
  "data": {
    "from": "2026-12-07",
    "to": "2026-12-13",
    "currency": "NGN",
    "money_in": "124000.00",
    "money_out": "50660.00",
    "days": null,
    "by_category": [
      {
        "category": "rent",
        "out": "30000.00"
      },
      {
        "category": "bills",
        "out": "9000.00"
      },
      {
        "category": "shopping",
        "out": "5000.00"
      },
      {
        "category": "food",
        "out": "4000.00"
      },
      {
        "category": "transport",
        "out": "1000.00"
      },
      {
        "category": "family",
        "out": "900.00"
      },
      {
        "category": "other",
        "out": "700.00"
      },
      {
        "category": "fees",
        "out": "60.00"
      }
    ]
  },
  "error": null,
  "request_id": "a5c8a064e68a43468d439134885a4a7c"
}
```

### What is counted (the rules the numbers follow)
| | Counts |
|---|---|
| **Money in** | `wallet_funding`, `p2p_received`, `reward` with status `success` |
| **Money out** | `p2p_sent`, `bank_transfer`, `transfer_fee`, `levy`, `reward_clawback`, bills (airtime, data, electricity, cable, education, international airtime, ePIN, flight), `gift_card`, `betting_funding` with status `pending`, `processing`, `success` (money is held while it settles) or `refund_failed` (the refund did not happen, the money is gone) |
| **Never counted** | `failed`, `refunded`, `refund_pending` originals; `refund` rows; the internal `migration` row. A refunded purchase and its refund row cancel out, so neither appears |

In the week capture: Tuesday's 31560.00 is the 30000.00 bank transfer + 1500.00 + the 10.00 fee + the 50.00 levy; the failed 2000.00 data purchase and its refund row are in neither total; the pending 900.00 family send IS in out.

### by_category
Money out only, biggest first (ties by name), zero buckets omitted, so the sum equals `money_out`:
* transfers: the category the sender picked (`food, transport, bills, family, shopping, rent, business, other`); no pick is `other`
* bills (and ePIN, flight): `bills`; gift cards: `shopping`
* transfer fees and levies: **`fees`** (an extra bucket the chip list does not have; fold it into "Other" or show it as "Fees")
* reward clawbacks and betting funding: `other`

### Day buckets
Days follow Lagos midnight. In the capture a 22:30 UTC send is Monday 23:30 in Lagos and a 23:30 UTC send is Tuesday 00:30: they fall on different days. Use `days[].date` as given; do not re-bucket with the phone's zone.

### The month is not a page
Capture `04-list-total-for-comparison` shows the seeded user has `total: 135` rows while `/transactions` pages at 100 at most. The month summary above covers all of them.
```json
{
  "success": true,
  "data": {
    "items": [
      {
        "reference": "TMP2323339D9C3F42",
        "type": "p2p_sent",
        "status": "pending",
        "amount": "900.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-09T14:00:00Z",
        "category": "family",
        "meta": {}
      }
    ],
    "total": 135
  },
  "error": null,
  "request_id": "64b24ba11d004c5681e9d5f7d9fe9eb5"
}
```

### Errors
| Case | Status | `error.code` | `error.message` | Capture |
|---|---|---|---|---|
| No token | 401 | `UNAUTHORIZED` | `Missing credentials` | `01` |
| `to` before `from`, or over 93 days | 422 | `INVALID_RANGE` | `Choose a range of 1 to 93 days, with the end date on or after the start.` | `06`, `07` |
| Missing `from`/`to`, bad date, bad `group` | 422 | `VALIDATION_ERROR` | `Validation failed` (with `details`) | `08`, `09`, `10` |
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "INVALID_RANGE",
    "message": "Choose a range of 1 to 93 days, with the end date on or after the start.",
    "details": null
  },
  "request_id": "a303e528b76f42e68c3c0edc2ff0cbfe"
}
```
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
  "request_id": "f9d666bdab3c491d80637a0cea51f32e"
}
```

## 2. category on transactions
`GET /transactions` rows and `GET /transactions/{reference}` gain `"category"` (additive, always present):
* transfers (`p2p_sent`, `bank_transfer`): the saved pick, or `null`
* bills and ePIN: `"bills"`; gift cards: `"shopping"`
* everything else (credits, fees, refunds): `null`

Capture `11-transactions-with-category`, status 200:
```json
{
  "success": true,
  "data": {
    "items": [
      {
        "reference": "TMP2323339D9C3F42",
        "type": "p2p_sent",
        "status": "pending",
        "amount": "900.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-09T14:00:00Z",
        "category": "family",
        "meta": {}
      },
      {
        "reference": "TMPE7D28B4D8FF048",
        "type": "gift_card",
        "status": "success",
        "amount": "5000.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-09T13:00:00Z",
        "category": "shopping",
        "meta": {}
      },
      {
        "reference": "TMPBE6CE35B998741",
        "type": "p2p_sent",
        "status": "success",
        "amount": "700.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-09T12:00:00Z",
        "category": null,
        "meta": {}
      },
      {
        "reference": "TMP3B06BCFA8EF341",
        "type": "airtime",
        "status": "success",
        "amount": "1000.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-09T07:00:00Z",
        "category": "bills",
        "meta": {}
      },
      {
        "reference": "TMPA2E41B56A7F548",
        "type": "p2p_sent",
        "status": "success",
        "amount": "1500.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-07T23:30:00Z",
        "category": "food",
        "meta": {}
      },
      {
        "reference": "TMP9B9CF5AD09D041",
        "type": "p2p_sent",
        "status": "success",
        "amount": "1000.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-07T22:30:00Z",
        "category": "transport",
        "meta": {}
      },
      {
        "reference": "TMPF4A832AA38934D",
        "type": "p2p_sent",
        "status": "success",
        "amount": "2500.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-07T09:00:00Z",
        "category": "food",
        "meta": {}
      },
      {
        "reference": "TMP6ECE45C1FF8540",
        "type": "wallet_funding",
        "status": "success",
        "amount": "120000.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-07T08:00:00Z",
        "category": null,
        "meta": {}
      }
    ],
    "total": 128
  },
  "error": null,
  "request_id": "aec019275f0f4216ae2fb534e1b205ab"
}
```
Detail (capture `12-transaction-detail-category`):
```json
{
  "success": true,
  "data": {
    "reference": "TMPA2E41B56A7F548",
    "type": "p2p_sent",
    "status": "success",
    "amount": "1500.00",
    "fee": "0.00",
    "currency": "NGN",
    "created_at": "2026-12-07T23:30:00Z",
    "category": "food",
    "meta": {}
  },
  "error": null,
  "request_id": "79075fbed01d45f2b95fb8ae83bc4b5b"
}
```

### Sending a category
`POST /transfers/p2p` and `POST /transfers/bank` accept an optional `"category"` in the body, one of `food, transport, bills, family, shopping, rent, business, other`; anything else is 422 and nothing moves. The send **response is unchanged** (no category echoed); read it from the transaction. It is not part of the idempotency check: replaying a key with another category returns the first result and keeps the first category.

**NOT LIVE**: the live capture seeded categorised rows directly because the fake Anchor balances live inside the server process; sending with a category is covered by automated tests (`tests/api/test_transfer_category_p2p.py`, `test_transfer_category_bank.py`) which run the real send endpoints.

## 3. UX consequences
* "Spent this week" counts money that is still settling (pending, processing). A purchase that later fails and is refunded drops out of the number on the next load. Tell nobody the number is final until the transactions are.
* The week and month totals will not equal "sum of what the list shows" if the list shows failed or refunded rows. The summary hides those on purpose.
* Fees are part of "out". A 500.00 bank transfer with a 10.00 fee reads as 510.00.
* The `fees` bucket is not one of the picker chips; do not offer it in the Send category picker.

## 4. Verification table
| Behaviour | Verified |
|---|---|
| Week and month totals, zero-filled days, `group=none`, error shapes, 401 | live (local, captures 01 to 10) |
| Totals match a hand calculation of the seeded rows | yes (checked per day against the seed) |
| Month over one page of rows | live (capture 04 total 135, month covers all) |
| Lagos midnight bucketing | live (capture 02, the 22:30 and 23:30 UTC sends) |
| `category` on list and detail | live (captures 11, 12) |
| Send with `category` (p2p and bank) end to end | automated tests only, **NOT LIVE** |
| Betting funding, ePIN, flight, clawback rows in the summary | automated tests only, **NOT LIVE** (not in the live seed) |
