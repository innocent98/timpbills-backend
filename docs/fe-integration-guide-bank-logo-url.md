# FE integration guide: bank `logo_url`

Backend PR: `feature/bank-logo-url` (to `develop`). SOP: `docs/sop/2026-12-09-bank-logo-url.md`.

## 1. What it is

Every bank the app shows can now carry a logo URL served by **our** API, so logos can be added or changed with a backend deploy and no app release.

* The field is **`logo_url`** on banks, and **`meta.bank_logo_url`** on transactions.
* **`null` means we have no logo for that bank: show the initials avatar**, exactly as today. Today the logo folder ships **empty**, so **every value is `null` until design supplies files**. Build the null path first; it is what users will see at launch.
* A URL is absolute, public (no auth header needed to load it), and ends in `?v=<hash>`. The hash changes whenever the image changes, so it is safe to cache the image by its full URL.
* Logos are PNG (preferred) or SVG. Check the extension in the URL path, or the `Content-Type` of the response: `image/png` or `image/svg+xml`. If you do not want to render SVG, treat a `.svg` URL like `null`.

All bodies below are copied from `docs/captures/bank-logo-url/`, captured against the running app (local uvicorn, scratch DB, FAKE Anchor client) by `scripts/capture_bank_logo_url.py`. For the capture only, a generated plain grey square was placed as the logo for `000023`. So the host in these URLs is the local one (`http://127.0.0.1:8021`); on staging and production it is the API's own public origin. `0123456789` is a placeholder account number; refs and request ids are placeholders or random.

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
      "logo_url": null
    },
    {
      "code": "090365",
      "name": "CORESTEP MICROFINANCE BANK",
      "logo_url": null
    },
    {
      "code": "000013",
      "name": "GTBANK PLC",
      "logo_url": null
    },
    {
      "code": "000023",
      "name": "PROVIDUS BANK",
      "logo_url": "http://127.0.0.1:8021/static/bank-logos/000023.png?v=c4ba5f6b3b"
    },
    {
      "code": "000004",
      "name": "UNITED BANK FOR AFRICA",
      "logo_url": null
    }
  ],
  "error": null,
  "request_id": "88f6bb0df955487e918cee6f61417ed6"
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
    "logo_url": "http://127.0.0.1:8021/static/bank-logos/000023.png?v=c4ba5f6b3b",
    "expires_in": 600
  },
  "error": null,
  "request_id": "4e0cd5686da9406fb6dac216e0cc242e"
}
```

Without a logo (`000014`), `200`:

```json
{
  "success": true,
  "data": {
    "route": "bank",
    "beneficiary_ref": "PLACEHOLDER-BENEFICIARY-REF",
    "account_name": "TEST ACCOUNT NAME",
    "bank_name": "ACCESS BANK",
    "logo_url": null,
    "expires_in": 600
  },
  "error": null,
  "request_id": "32e9241f02c548398590bfb1477288be"
}
```

## 5. Transactions

`GET /api/v1/transactions?limit=3`, `200`. Seeded rows: a bank transfer to `000023` (has a logo), one to `000014` (no logo: `null`), and an airtime purchase (no `bank_code`, so **no `bank_logo_url` key at all**):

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
        "created_at": "2026-12-09T19:30:33.707934Z",
        "meta": {
          "fee": "10.00",
          "bank_code": "000023",
          "bank_name": "PROVIDUS BANK",
          "paid_from": "anchor",
          "stamp_duty": "0.00",
          "account_name": "TEST ACCOUNT NAME",
          "account_number": "0123456789",
          "bank_logo_url": "http://127.0.0.1:8021/static/bank-logos/000023.png?v=c4ba5f6b3b"
        }
      },
      {
        "reference": "TMPLG000000002",
        "type": "bank_transfer",
        "status": "success",
        "amount": "1000.00",
        "fee": "0.00",
        "currency": "NGN",
        "created_at": "2026-12-09T19:20:33.707934Z",
        "meta": {
          "fee": "10.00",
          "bank_code": "000014",
          "bank_name": "ACCESS BANK",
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
        "created_at": "2026-12-09T19:10:33.707934Z",
        "meta": {
          "phone": "08000000000",
          "network": "mtn"
        }
      }
    ],
    "total": 3
  },
  "error": null,
  "request_id": "5ba7c864f8b14c1795fbad3313eb8f93"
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
    "created_at": "2026-12-09T19:30:33.707934Z",
    "meta": {
      "fee": "10.00",
      "bank_code": "000023",
      "bank_name": "PROVIDUS BANK",
      "paid_from": "anchor",
      "stamp_duty": "0.00",
      "account_name": "TEST ACCOUNT NAME",
      "account_number": "0123456789",
      "bank_logo_url": "http://127.0.0.1:8021/static/bank-logos/000023.png?v=c4ba5f6b3b"
    }
  },
  "error": null,
  "request_id": "ffb4cc35bf9a458da00dcb6abeaf9521"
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
    "content-length": "267",
    "cache-control": "public, max-age=86400",
    "x-content-type-options": "nosniff",
    "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"
  },
  "body": "<binary, 267 bytes>"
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
    "request_id": "56663574eb5e43249f9a9d3e15c41aff"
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
| Real logo artwork | **NOT LIVE**: none shipped yet; design supplies files (see the SOP) |
| Frequent banks, recents, favourites | **NOT BUILT here**: follow-up once those PRs merge |
