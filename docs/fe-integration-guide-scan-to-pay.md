# FE integration guide: scan to pay

Backend PR: `feature/scan-to-pay` → `develop`. Plan and decisions S1 to S11:
`docs/superpowers/plans/2026-12-10-scan-to-pay.md`. SOP: `docs/sop/2026-12-10-scan-to-pay.md`.

**Where the bodies come from.** Every body below is copied from
`docs/fe-integration-captures/scan-to-pay/NN-*.json`, captured by
`scripts/capture_scan_to_pay.py` against the **local** app (uvicorn, scratch Postgres and Redis,
FAKE Anchor client) on 2026-12-10. Tokens, `recipient_ref`, ids, phones and account numbers are
placeholders. The scan codes are real but sealed with the scratch key, so they open nowhere else.
A staging re-capture follows after merge (see the verification table).

## What it is

Home's **Scan** button (app flag `scanToPay`). Two sides:

- **Payee** shows a QR: either their permanent **my code** or a **request code** for a set
  amount that lasts 15 minutes.
- **Payer** scans it, the app calls **resolve**, shows the payee's name (and the amount for a
  request code), then pays with the **existing** Send to Timpbills call `POST /transfers/p2p`.
  Same PIN token, same idempotency key, same errors as any Send to Timpbills.

Person to person only (S1). There are no merchants yet.

All routes need the normal bearer token and sit under `/api/v1/transfers`, so they get the same
gates as the rest of transfers (supported app build, Anchor rollout).

## 1. My code: `GET /transfers/scan/my-code`

No body. The QR to render is `qr_text`. The code never expires and is the **same every time**,
so the app may cache it.

`02-my-code.json`: 200
```json
{"success": true, "data": {"kind": "static", "code": "ASAcyZ9vBwOB5WP4CHRAOYLOZGPxIo5n0jQ5-nOPKCkI1gA", "qr_text": "https://timpbills.com/pay/ASAcyZ9vBwOB5WP4CHRAOYLOZGPxIo5n0jQ5-nOPKCkI1gA", "name": "Ada Obi", "amount": null, "expires_at": null}, "error": null, "request_id": "ccf17bc913814f689ac7ebb1465d86ab"}
```
`03-my-code-again.json` returns the identical `code`.

No token (`01-my-code-no-token.json`): 401, the standard auth error.

A user who cannot receive yet gets the same refusal as Send to Timpbills: 403 `BVN_REQUIRED`
(Paystack wallet after the public switch) or 409 `ACCOUNT_NOT_READY`. Verified in API tests, not
in the live capture.

## 2. Request code: `POST /transfers/scan/request-code`

Body: `{"amount": "5000"}`. The amount is a **string** in naira, from ₦50 to ₦5,000,000.

`04-request-code.json`: 200
```json
{"success": true, "data": {"kind": "request", "code": "AQaGJeWdTJ19CgX3RqbaT5uK0y63ZxWHIntOxEGns2BlYg7SKz4uJsMzoWYi_hP8aA_x", "qr_text": "https://timpbills.com/pay/AQaGJeWdTJ19CgX3RqbaT5uK0y63ZxWHIntOxEGns2BlYg7SKz4uJsMzoWYi_hP8aA_x", "name": "Ada Obi", "amount": "5000.00", "expires_at": "2026-12-10T08:58:05Z"}, "error": null, "request_id": "7ded3b2f9579458d87e5064a5d7dd3c1"}
```

Errors:

| Capture | Body | Status | `code` | `message` |
|---|---|---|---|---|
| `05` | `{"amount": "10"}` | 422 | `AMOUNT_TOO_LOW` | `The least you can send is ₦50.` |
| `06` | `{"amount": "5000000.01"}` | 422 | `AMOUNT_TOO_HIGH` | `The most you can ask for is ₦5,000,000.` |
| `07` | `{"amount": 5000.5}` (a number) | 422 | `VALIDATION_ERROR` | `Validation failed` (details: `amount must be a string`) |

The `AMOUNT_TOO_LOW` copy says "send" because it is the shared message. Show your own wording on
the request screen if that reads oddly.

`08` shows that a request above the **payer's** limit is accepted. The limit is checked when
someone pays (see section 4).

Nothing is stored. Making a new code does not cancel the old one; each expires on its own.

## 3. Resolve: `POST /transfers/scan/resolve`

Body: `{"code": "<what the scanner read>"}`. Send the **full QR text** or the bare code; both
work. Always POST: the code never goes in a URL.

Static code, full QR text (`09-resolve-static-qr-text.json`): 200
```json
{"success": true, "data": {"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "name": "Ada Obi", "kind": "static", "amount": null, "code_expires_at": null, "expires_in": 600}, "error": null, "request_id": "cc82ac6a90804c198f212078b258c94e"}
```

Request code, bare code (`10-resolve-request-bare-code.json`): 200
```json
{"success": true, "data": {"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "name": "Ada Obi", "kind": "request", "amount": "5000.00", "code_expires_at": "2026-12-10T08:58:05Z", "expires_in": 600}, "error": null, "request_id": "90e2f65b03984f69b72e8957908dd1a9"}
```

- `name` is the full BVN name. There is no phone, account number or id (N4, same as lookup).
- `recipient_ref` is the same token lookup and recents return: valid 10 minutes
  (`expires_in`), bound to this payer.

Errors (all live captures):

| Capture | Case | Status | `code` | `message` |
|---|---|---|---|---|
| `15` | the payer's own code | 422 | `CANNOT_SEND_TO_SELF` | `You cannot send money to yourself.` |
| `16` | any other QR (`https://example.com/menu`) | 400 | `SCAN_CODE_INVALID` | `This is not a Timpbills pay code.` |
| `17` | one character changed | 400 | `SCAN_CODE_INVALID` | `This is not a Timpbills pay code.` |
| `18` | request code past its 15 minutes | 400 | `SCAN_CODE_EXPIRED` | `This code has expired. Ask for a new one.` |
| `19` | payee suspended (also closed, deleted, off Anchor, outside the rollout) | 404 | `RECIPIENT_NOT_FOUND` | `We could not find a Timpbills account that can receive money with these details.` |
| `21` | the payer's lookup budget is spent or locked | 429 | `LOOKUP_LIMIT` | `Too many searches. Please try again later.` |
| `20` | no token | 401 | standard auth error | |

Also verified in API tests, not live: Redis down gives 503 `PAYMENTS_UNAVAILABLE`; a payer
who cannot send yet gets the same 403 `BVN_REQUIRED` or 409 `ACCOUNT_NOT_READY` as lookup.

## 4. Pay: the existing `POST /transfers/p2p`

Nothing new. Use `recipient_ref` from resolve, with the usual `X-Pin-Token` and
`Idempotency-Key` headers.

`11-pay-static-via-p2p-send.json`: 200
```json
{"success": true, "data": {"reference": "202612100943TMPT029e8e32TP6A7999", "status": "success", "amount": "1500.00", "recipient_name": "Ada Obi", "narration": null, "created_at": "2026-12-10T08:43:06.180819Z"}, "error": null, "request_id": "026b9773a402451ba2d9e489c4c580d2"}
```

A request code above the payer's limit (`12` resolves it, then `13` pays it) is refused by the
normal limit check. The payer here is tier 1:
```json
{"success": false, "data": null, "error": {"code": "TRANSFER_LIMIT_EXCEEDED", "message": "The most you can send at once is ₦50,000.", "details": {"limit": "per_transaction", "remaining": "50000.00"}}, "request_id": "a1ca04a7b56d4cdfbd8c5d5f8f1a09f9"}
```

Every other send error (`INSUFFICIENT_BALANCE`, `ACCOUNT_RESTRICTED` 423, spend lock,
`TX_IN_FLIGHT`, `RECIPIENT_EXPIRED` when the ref is older than 10 minutes) is documented in
`docs/fe-integration-guide-anchor-p2p.md` and applies unchanged.

## Traps

- **The amount is not enforced by the server (S4).** For a request code, prefill the amount and
  **lock the field** in the app. The server pays whatever amount the send carries.
- **Two expiries.** `code_expires_at` is the request code's own expiry, shown to the payer as
  "this request expires at". `expires_in` (600 s) is how long the `recipient_ref` lasts. After a
  request code expires, a ref already resolved from it still pays until its own 10 minutes run
  out. If the payer waits longer than 10 minutes, the send returns `RECIPIENT_EXPIRED`: scan
  again.
- **`amount` and `expires_at` are present but null** on static codes, not absent. The same goes
  for `amount` and `code_expires_at` on resolve.
- **Amounts are strings** with two decimals (`"5000.00"`) on output and must be strings on input.
- **The host in `qr_text`.** The backend reads only the last path segment, so
  `https://anything/pay/<code>` resolves. The scanner should hand a scan to resolve only when the
  host is a Timpbills host (`timpbills.com`, or the bare code), and otherwise say "This is not a
  Timpbills pay code." That keeps lookalike links from looking official. The backend is safe
  either way, because only the server can mint a code.
- **The miss lock.** Resolve spends the lookup budget (20 a minute, 100 a day). Bad, expired and
  unreachable codes do **not** add misses. While the lookup miss lock is on, resolve returns
  `LOOKUP_LIMIT`.

## UX the app must show

- Before paying, always show the payee's **name** and, for a request, the **amount**, and ask
  the payer to confirm. The name is the only defence against a swapped sticker.
- On `SCAN_CODE_EXPIRED`, say the request expired and the payee should make a new one. Do not
  retry.
- On `CANNOT_SEND_TO_SELF`, say it is their own code.
- A request code that exceeds the payer's limit only fails at pay time (`TRANSFER_LIMIT_EXCEEDED`,
  with `remaining`). Show the remaining amount.
- My code: offer share and save as image. It never changes, so a printed copy keeps working,
  unless the server key is rotated (S8). There is no "reset my code" yet (S3).

## State machine (payer)

```
scan ─► resolve ─┬─ 200 ─► confirm (name, amount) ─► PIN ─► POST /transfers/p2p ─► receipt
                 ├─ 400 SCAN_CODE_INVALID / SCAN_CODE_EXPIRED ─► message, back to scanner
                 ├─ 404 RECIPIENT_NOT_FOUND / 422 CANNOT_SEND_TO_SELF ─► message
                 └─ 429 LOOKUP_LIMIT / 503 PAYMENTS_UNAVAILABLE ─► try later
```
There is no polling. A request code's countdown on the payee's screen can run locally from
`expires_at`.

## Verification table

| Behaviour | Status |
|---|---|
| My code 200, deterministic, 401 without a token | verified live (local) `01` to `03` |
| My code refused for a user who cannot receive | API tests only |
| Request code 200, min, max, float | verified live (local) `04` to `08` |
| Resolve static by full QR text, request by bare code | verified live (local) `09`, `10` |
| Pay a resolved ref through `POST /transfers/p2p` | verified live (local, FAKE Anchor) `11` |
| Limit error on paying a big request | verified live (local) `12`, `13` |
| Own code, invalid, tampered, expired, suspended payee, locked, no token | verified live (local) `15` to `21` |
| Redis down 503, payer not ready | API tests only |
| Same on staging | **not yet**: re-capture after merge with the staging Anchor sandbox |
