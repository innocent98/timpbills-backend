# FE integration guide: bank `logo_url`

Backend PR: `feature/bank-logo-url` (to `develop`). SOP: `docs/sop/2026-12-09-bank-logo-url.md`.

## 1. What it is

Every bank the app shows can now carry a logo URL served by **our** API, so logos can be added or changed with a backend deploy and no app release.

* The field is **`logo_url`** on banks, and **`meta.bank_logo_url`** on transactions.
* **`null` means we have no logo for that bank: show the initials avatar**, exactly as today. Logos ship for 64 bank codes (38 until 2026-12-14) (the most used banks and fintechs, listed in `app/static/bank_logos/SOURCES.md`); the other ~230 codes in Anchor's list are `null`, so the null path is still common.
* Every shipped logo is a **256x256 PNG on a white square**. Wide wordmarks (First Bank, UBA, Ecobank, Stanbic IBTC, Fidelity and others) sit centred with white space above and below, so render the image whole (`BoxFit.contain`) in a square or circle; do not crop it to fill.
* A URL is absolute, public (no auth header needed to load it), and ends in `?v=<hash>`. The hash changes whenever the image changes, so it is safe to cache the image by its full URL.
* Logos are PNG (preferred) or SVG. Check the extension in the URL path, or the `Content-Type` of the response: `image/png` or `image/svg+xml`. If you do not want to render SVG, treat a `.svg` URL like `null`.

All bodies below are copied from `docs/captures/bank-logo-url/`, captured against the running app (local uvicorn, scratch DB, FAKE Anchor client) by `scripts/capture_bank_logo_url.py`, using the logo files that ship in the repo (recaptured 2026-12-09 when the real logos landed). The host in these URLs is the local one (`http://127.0.0.1:8031`); on staging and production it is the API's own public origin. `0123456789` is a placeholder account number; refs and request ids are placeholders or random.

## 2. Where it appears

| Endpoint | Field | Notes |
|---|---|---|
| `GET /api/v1/transfers/banks` | `logo_url` on every entry | `null` for banks with no file |
| `POST /api/v1/transfers/bank/resolve`, bank route | `logo_url` | not on the `timpbills` route (that shows a person) |
| `GET /api/v1/transactions`, `GET /api/v1/transactions/{reference}` | `meta.bank_logo_url` | **only when `meta.bank_code` exists**; absent on airtime, bills and other types |
| `GET /static/bank-logos/{file}` | the image | public, see section 5 |

**Coming next (not in this PR):** the same `logo_url` on frequent banks (`GET /transfers/banks/frequent`) and on transfer recents and favourites, once those PRs merge. The shape will be the same: a `logo_url` next to the bank's `code`.

**Field-nesting trap:** on transactions the field is **inside `meta`** and named **`bank_logo_url`**; everywhere else it is a top-level **`logo_url`**.

## 3. `GET /api/v1/transfers/banks`

Auth: bearer token, the same gates as before. Response `200` (the FAKE client's short list; the real list is about 290 banks):

```json
{
  "success": true,
  "data": [
    {
      "code": "000014",
      "name": "ACCESS BANK",
      "logo_url": "http://127.0.0.1:8031/static/bank-logos/000014.png?v=8dfb27c112"
    },
    {
      "code": "090365",
      "name": "CORESTEP MICROFINANCE BANK",
      "logo_url": null
    },
    {
      "code": "000013",
      "name": "GTBANK PLC",
      "logo_url": "http://127.0.0.1:8031/static/bank-logos/000013.png?v=60fc091911"
    },
    {
      "code": "000023",
      "name": "PROVIDUS BANK",
      "logo_url": "http://127.0.0.1:8031/static/bank-logos/000023.png?v=3c54c43208"
    },
    {
      "code": "000004",
      "name": "UNITED BANK FOR AFRICA",
      "logo_url": "http://127.0.0.1:8031/static/bank-logos/000004.png?v=e00a9547af"
    }
  ],
  "error": null,
  "request_id": "d2590db620164a0d9f984c499f000692"
}
```

## 4. `POST /api/v1/transfers/bank/resolve`

With a logo (request `{"bank_code": "000023", "account_number": "0123456789"}`), `200`:

```json
{
  "success": true,
  "data": {
    "route": "bank",
    "beneficiary_ref": "PLACEHOLDER-BENEFICIARY-REF",
    "account_name": "TEST ACCOUNT NAME",
    "bank_name": "PROVIDUS BANK",
    "logo_url": "http://127.0.0.1:8031/static/bank-logos/000023.png?v=3c54c43208",
    "expires_in": 600
  },
  "error": null,
  "request_id": "f0e654f86b7144de91d6df7a66b8ee0c"
}
```

Without a logo (`090365`, a microfinance bank with no file), `200`:

```json
{
  "success": true,
  "data": {
    "route": "bank",
    "beneficiary_ref": "PLACEHOLDER-BENEFICIARY-REF",
    "account_name": "TEST ACCOUNT NAME",
    "bank_name": "CORESTEP MICROFINANCE BANK",
    "logo_url": null,
    "expires_in": 600
  },
  "error": null,
  "request_id": "f8a590a97d004842ab11dca89ebfd410"
}
```

## 5. Transactions

`GET /api/v1/transactions?limit=3`, `200`. Seeded rows: a bank transfer to `000023` (has a logo), one to `090365` (no logo: `null`), and an airtime purchase (no `bank_code`, so **no `bank_logo_url` key at all**):

```json
{
  "success": true,
  "data": {
    "items": [
      {
        "reference": "TMPLG000000001",
        "type": "bank_transfer",
        "status": "success",
        "amount": "1000.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-09T20:24:35.242711Z",
        "meta": {
          "fee": "10.00",
          "bank_code": "000023",
          "bank_name": "PROVIDUS BANK",
          "paid_from": "anchor",
          "stamp_duty": "0.00",
          "account_name": "TEST ACCOUNT NAME",
          "account_number": "0123456789",
          "bank_logo_url": "http://127.0.0.1:8031/static/bank-logos/000023.png?v=3c54c43208"
        }
      },
      {
        "reference": "TMPLG000000002",
        "type": "bank_transfer",
        "status": "success",
        "amount": "1000.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-09T20:14:35.242711Z",
        "meta": {
          "fee": "10.00",
          "bank_code": "090365",
          "bank_name": "CORESTEP MICROFINANCE BANK",
          "paid_from": "anchor",
          "stamp_duty": "0.00",
          "account_name": "TEST ACCOUNT NAME",
          "account_number": "0123456789",
          "bank_logo_url": null
        }
      },
      {
        "reference": "TMPLG000000003",
        "type": "airtime",
        "status": "success",
        "amount": "1000.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-09T20:04:35.242711Z",
        "meta": {
          "phone": "08000000000",
          "network": "mtn"
        }
      }
    ],
    "total": 3
  },
  "error": null,
  "request_id": "9d0c9dba22674fbca2c979a64b2a78e3"
}
```

`GET /api/v1/transactions/TMPLG000000001`, `200`:

```json
{
  "success": true,
  "data": {
    "reference": "TMPLG000000001",
    "type": "bank_transfer",
    "status": "success",
    "amount": "1000.00",
    "fee": "0.00",
    "currency": "NGN",
    "created_at": "2026-12-09T20:24:35.242711Z",
    "meta": {
      "fee": "10.00",
      "bank_code": "000023",
      "bank_name": "PROVIDUS BANK",
      "paid_from": "anchor",
      "stamp_duty": "0.00",
      "account_name": "TEST ACCOUNT NAME",
      "account_number": "0123456789",
      "bank_logo_url": "http://127.0.0.1:8031/static/bank-logos/000023.png?v=3c54c43208"
    }
  },
  "error": null,
  "request_id": "220debd4d0db410fb13abfd9ad45d424"
}
```

The URL is computed when the transaction is read, never stored. An old transaction picks up a logo as soon as one is added.

## 6. The image itself

`GET` the `logo_url` as is. Response `200`, headers as returned (the body is the image):

```json
{
  "status": 200,
  "headers": {
    "content-type": "image/png",
    "content-length": "10337",
    "cache-control": "public, max-age=86400",
    "x-content-type-options": "nosniff",
    "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"
  },
  "body": "<binary, 10337 bytes>"
}
```

An unknown file is a `404` with the usual error envelope:

```json
{
  "status": 404,
  "headers": {
    "content-type": "application/json",
    "content-length": "143"
  },
  "body": {
    "success": false,
    "data": null,
    "error": {
      "code": "NOT_FOUND",
      "message": "Not found",
      "details": null
    },
    "request_id": "a9253ba9361e433a9df5c48c069fd2e2"
  }
}
```

Cache: `Cache-Control: public, max-age=86400`. Because the URL changes when the image changes, keying your image cache on the full URL is enough.

## 7. UX the app must handle

* **Null is normal.** Show initials whenever `logo_url` (or `meta.bank_logo_url`) is `null` or the key is missing, and also if the image fails to load. Never show a broken-image icon.
* Do not hard-code any bank logos in the app: the server decides.

## 8. Verification

| Behaviour | Status |
|---|---|
| `logo_url` on the bank list, with logo and null | verified live (local) |
| `logo_url` on the resolve bank route, with logo and null | verified live (local) |
| `meta.bank_logo_url` on list and detail; absent when no `bank_code` | verified live (local) |
| Logo file `200` with headers, unknown file `404` | verified live (local) |
| Absolute URL host on staging/production | **NOT LIVE**: built from the request's public origin behind nginx (`X-Forwarded-Proto` and the trusted-proxy worker); check the first staging response |
| Real logo files served (64 codes; the live run below was on the first 38, the 26 added 2026-12-14 are covered by the file test only) | verified live (local): bank list shows URLs for `000014`, `000013`, `000023`, `000004`; `000023.png` served `200` as `image/png`. Not yet seen on staging |
| Frequent banks, recents, favourites | **NOT BUILT here**: follow-up once those PRs merge |
