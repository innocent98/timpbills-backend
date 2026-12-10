# FE integration guide: scan to pay (Timpbills QR)

Backend PR: `feature/scan-to-pay` → `develop` (innocent98/timpbills-backend#142). Plan and decisions
S1 to S11: `docs/superpowers/plans/2026-12-10-scan-to-pay.md`. SOP: `docs/sop/2026-12-10-scan-to-pay.md`.

**Where the bodies come from.** Every response below is pasted verbatim from
`docs/fe-integration-captures/scan-to-pay/NN-*.json`. `scripts/capture_scan_to_pay.py` captured
them against the **local** app (uvicorn, scratch Postgres and Redis, FAKE Anchor client) on
2026-12-10. Tokens, `recipient_ref`, ids, idempotency keys, phones and account numbers are
labelled placeholders (`PLACEHOLDER-...`). The envelope's own trace id is `PLACEHOLDER-TRACE-ID`.
The scan codes are real, but they are sealed with the scratch key and open nowhere else. "Ada Obi"
and "Capture Payer" are seeded fake people. **Staging** captures `[S-NN]` (2026-12-10, real Anchor
sandbox) are in the "Staging" section near the end. They match the local shapes, with one
correction to the meaning of `eligible`, which the business section now reflects.

> **This replaces the v1 guide.** The v1 codes (`kind: "static"`) are gone. Personal codes now
> have a reset, request codes are paid once for their exact amount, and there is a business QR.

## What it is

Home's **Scan** button (app flag `scanToPay`). Timpbills has its own QR. Each code is a link,
`https://timpbills.com/pay/<code>`, so a phone camera opens the app, or the store page when the
app is not installed. That landing page is in the marketing PR.

| Kind | Who shows it | Lifetime | Amount |
|---|---|---|---|
| `personal` | anyone who can receive | until they reset it | the payer types it |
| `business` | an individual seller with a business name (behind a switch, tier 2+) | until they reset it or remove the name | the payer types it |
| `request` | anyone (personal or business) | 15 minutes, **paid once** | fixed; the server enforces it |

The payer scans, the app calls **resolve**, and the app shows who they are paying. Then the app
pays with the **existing** Send to Timpbills call, `POST /transfers/p2p`: same PIN token, same
idempotency key, same errors, plus the few QR errors below. No new money path.

All routes need the normal bearer token and sit under `/api/v1/transfers/scan`. They pass the
same gates as the rest of transfers (supported app build, Anchor rollout). Without a token you
get the standard 401:

`01-my-code-no-token.json` (GET /transfers/scan/my-code): **401**
```json
{"success": false, "data": null, "error": {"code": "UNAUTHORIZED", "message": "Missing credentials", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

## 1. Personal code

### `GET /transfers/scan/my-code`

No body. Render `qr_text` as the QR. The code is the **same on every call** until the user resets
it, so the app may cache it, but it must refetch after a reset.

`02-my-code.json` (GET /transfers/scan/my-code): **200**
```json
{"success": true, "data": {"kind": "personal", "code": "ATUnefjYFNGE2J10EBNe9JnmM3_bPSVRAFt0_d7FRW0krWq0", "qr_text": "https://timpbills.com/pay/ATUnefjYFNGE2J10EBNe9JnmM3_bPSVRAFt0_d7FRW0krWq0", "name": "Ada Obi", "business_name": null}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`03-my-code-again.json` returns the identical `code`.

### `POST /transfers/scan/my-code/reset`

No body. This returns the new code. **Every old copy stops working at once**, including printed
stickers and screenshots already shared.

`04-my-code-reset.json` (POST /transfers/scan/my-code/reset): **200**
```json
{"success": true, "data": {"kind": "personal", "code": "AR4C3eJ5SdIG-HYIgDLOvMeLOSdIGMTmQDwBMYuS105ae5Wc", "qr_text": "https://timpbills.com/pay/AR4C3eJ5SdIG-HYIgDLOvMeLOSdIGMTmQDwBMYuS105ae5Wc", "name": "Ada Obi", "business_name": null}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

The old code now answers:

`05-resolve-old-code-after-reset.json` (POST /transfers/scan/resolve body `{"code": "ATUnefjYFNGE2J10EBNe9JnmM3_bPSVRAFt0_d7FRW0krWq0"}`): **400**
```json
{"success": false, "data": null, "error": {"code": "QR_CODE_INACTIVE", "message": "This code is no longer active.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

The sixth reset in a day (5 a day):

`52-my-code-reset-limit.json` (POST /transfers/scan/my-code/reset): **429**
```json
{"success": false, "data": null, "error": {"code": "QR_RESET_LIMIT", "message": "You have reset your code too many times today. Try again tomorrow.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

A user who cannot receive yet gets the same refusal as Send to Timpbills: 403 `BVN_REQUIRED`
(Paystack wallet after the public switch) or 409 `ACCOUNT_NOT_READY`. This is verified in API
tests, not in the live capture.

## 2. Request code (an amount, 15 minutes, paid once)

### `POST /transfers/scan/request-code`

Body: `{"amount": "<naira string>", "business": false}`. `business: true` shows the business name
on the request (this needs a business name set). **Amounts are strings.** A JSON number is a 422.
The range is ₦50 to ₦5,000,000.

`08-request-code.json` (POST /transfers/scan/request-code body `{"amount": "5000"}`): **200**
```json
{"success": true, "data": {"id": "PLACEHOLDER-ID-10", "kind": "request", "code": "Ad1nd5AJIAo0U37OpBN74Vhk8AKsf8XqywlkEYZvqUN0sA", "qr_text": "https://timpbills.com/pay/Ad1nd5AJIAo0U37OpBN74Vhk8AKsf8XqywlkEYZvqUN0sA", "name": "Ada Obi", "business_name": null, "amount": "5000.00", "status": "pending", "expires_at": "2026-12-10T09:25:12Z", "paid_at": null, "payer_name": null}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`09-request-code-too-low.json` (POST /transfers/scan/request-code body `{"amount": "10"}`): **422**
```json
{"success": false, "data": null, "error": {"code": "AMOUNT_TOO_LOW", "message": "The least you can send is ₦50.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`10-request-code-too-high.json` (POST /transfers/scan/request-code body `{"amount": "5000000.01"}`): **422**
```json
{"success": false, "data": null, "error": {"code": "AMOUNT_TOO_HIGH", "message": "The most you can ask for is ₦5,000,000.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`11-request-code-float.json` (POST /transfers/scan/request-code body `{"amount": 5000.5}`): **422**
```json
{"success": false, "data": null, "error": {"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "value_error", "loc": ["body", "amount"], "msg": "Value error, amount must be a string", "input": 5000.5, "ctx": {"error": {}}}]}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

Limits: 10 open (pending) requests at a time, and 50 a day. Over either, you get 429
`QR_REQUEST_LIMIT`. The message is "You have too many open requests. Wait for some to be paid or
cancel them." or "You have reached today's request limit.". This is verified in API tests, not
captured live.

### `GET /transfers/scan/requests/{id}`: the payee's screen polls this

`status` is `pending` → `paid` | `cancelled` | `expired`. `paying` can show for a few seconds
while a payer's send is in progress. Treat it as "Payment in progress".

`20-get-request-pending.json` (GET /transfers/scan/requests/PLACEHOLDER-ID-11): **200**
```json
{"success": true, "data": {"id": "PLACEHOLDER-ID-11", "kind": "request", "code": "AVE83tXCPrazrJ9DhZZtLGnr0l9HyRKLJigvz8NSv-BsHg", "qr_text": "https://timpbills.com/pay/AVE83tXCPrazrJ9DhZZtLGnr0l9HyRKLJigvz8NSv-BsHg", "name": "Ada Obi", "business_name": null, "amount": "750.50", "status": "pending", "expires_at": "2026-12-10T09:25:12Z", "paid_at": null, "payer_name": null}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

After the payer pays:

`15-get-request-paid.json` (GET /transfers/scan/requests/PLACEHOLDER-ID-10): **200**
```json
{"success": true, "data": {"id": "PLACEHOLDER-ID-10", "kind": "request", "code": "Ad1nd5AJIAo0U37OpBN74Vhk8AKsf8XqywlkEYZvqUN0sA", "qr_text": "https://timpbills.com/pay/Ad1nd5AJIAo0U37OpBN74Vhk8AKsf8XqywlkEYZvqUN0sA", "name": "Ada Obi", "business_name": null, "amount": "5000.00", "status": "paid", "expires_at": "2026-12-10T09:25:12Z", "paid_at": "2026-12-10T09:10:12.454297Z", "payer_name": "Capture Payer"}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

After expiry (the expiry is lazy: the status flips when the row is next read):

`26-get-request-expired.json` (GET /transfers/scan/requests/PLACEHOLDER-ID-12): **200**
```json
{"success": true, "data": {"id": "PLACEHOLDER-ID-12", "kind": "request", "code": "AcQ8R4kZjQlqGfqJlinexRDn7gu-VOet5lq9dym2b72iZQ", "qr_text": "https://timpbills.com/pay/AcQ8R4kZjQlqGfqJlinexRDn7gu-VOet5lq9dym2b72iZQ", "name": "Ada Obi", "business_name": null, "amount": "300.00", "status": "expired", "expires_at": "2026-12-10T09:10:11.596636Z", "paid_at": null, "payer_name": null}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

Only the requester can read a request. Anyone else gets a 404, the same as an unknown id:

`23-get-request-not-yours.json` (GET /transfers/scan/requests/PLACEHOLDER-ID-11): **404**
```json
{"success": false, "data": null, "error": {"code": "QR_REQUEST_NOT_FOUND", "message": "We could not find that request.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

### `POST /transfers/scan/requests/{id}/cancel`

`21-cancel-request.json` (POST /transfers/scan/requests/PLACEHOLDER-ID-11/cancel): **200**
```json
{"success": true, "data": {"id": "PLACEHOLDER-ID-11", "kind": "request", "code": "AVE83tXCPrazrJ9DhZZtLGnr0l9HyRKLJigvz8NSv-BsHg", "qr_text": "https://timpbills.com/pay/AVE83tXCPrazrJ9DhZZtLGnr0l9HyRKLJigvz8NSv-BsHg", "name": "Ada Obi", "business_name": null, "amount": "750.50", "status": "cancelled", "expires_at": "2026-12-10T09:25:12Z", "paid_at": null, "payer_name": null}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

You cannot cancel a paid (or paying, expired) request:

`18-cancel-paid-request.json` (POST /transfers/scan/requests/PLACEHOLDER-ID-10/cancel): **409**
```json
{"success": false, "data": null, "error": {"code": "QR_REQUEST_NOT_OPEN", "message": "This request can no longer be cancelled.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

## 3. Business QR (individual sellers)

This sits behind the backend switch `qr_business_enabled`, which is **off by default**. The user
must also be **tier 2 or above**. The business name is 3 to 40 characters. Names that look like
Timpbills, a bank, a telco, Anchor or a regulator are refused. The payer always sees the BVN name
**beside** the business name.

### `GET /transfers/scan/business`

`enabled` = the switch is on. `eligible` = this user's tier allows it (tier 2+), **whatever the
switch says**: staging returns `enabled: false, eligible: true` for a tier 2 user `[S-03]`. Show the
business entry point only when **both** are true.

`27-business-off.json` (GET /transfers/scan/business): **200**
```json
{"success": true, "data": {"enabled": false, "eligible": false, "business_name": null}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`33-business-get.json` (GET /transfers/scan/business): **200**
```json
{"success": true, "data": {"enabled": true, "eligible": true, "business_name": "Mama Ada Kitchen"}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

### `PUT /transfers/scan/business`: set or change the name

Body: `{"name": "..."}`. Spaces are trimmed and collapsed. There are 5 changes a day; over that,
you get 429 `BUSINESS_NAME_LIMIT` (API tests only).

`32-business-set.json` (PUT /transfers/scan/business body `{"name": "  Mama Ada   Kitchen "}`): **200**
```json
{"success": true, "data": {"enabled": true, "eligible": true, "business_name": "Mama Ada Kitchen"}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`28-business-set-while-off.json` (PUT /transfers/scan/business body `{"name": "Mama Ada Kitchen"}`): **403**
```json
{"success": false, "data": null, "error": {"code": "QR_BUSINESS_UNAVAILABLE", "message": "Business QR is not available yet.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`29-business-set-tier-1.json` (PUT /transfers/scan/business body `{"name": "Mama Ada Kitchen"}`): **403**
```json
{"success": false, "data": null, "error": {"code": "TIER_REQUIRED", "message": "Verify your BVN to use a business QR.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`30-business-set-blocked-name.json` (PUT /transfers/scan/business body `{"name": "GT Bank Payments"}`): **422**
```json
{"success": false, "data": null, "error": {"code": "BUSINESS_NAME_BLOCKED", "message": "This business name is not allowed. Choose another name.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`31-business-set-invalid-name.json` (PUT /transfers/scan/business body `{"name": "!!"}`): **422**
```json
{"success": false, "data": null, "error": {"code": "BUSINESS_NAME_INVALID", "message": "Use 3 to 40 letters, numbers or spaces for your business name.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

### `GET /transfers/scan/business-code` and `POST /transfers/scan/business-code/reset`

These work like the personal code: the same shape, `kind: "business"`, and `business_name`
filled in. The reset has its own limit of 5 a day.

`34-business-code.json` (GET /transfers/scan/business-code): **200**
```json
{"success": true, "data": {"kind": "business", "code": "AaGjx6gLsyATj9clDDB6HrnAzxvTgPl6KLRvBFqn11cWs-qJ", "qr_text": "https://timpbills.com/pay/AaGjx6gLsyATj9clDDB6HrnAzxvTgPl6KLRvBFqn11cWs-qJ", "name": "Ada Obi", "business_name": "Mama Ada Kitchen"}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`35-business-code-reset.json` (POST /transfers/scan/business-code/reset): **200**
```json
{"success": true, "data": {"kind": "business", "code": "AaPGFkVNYswrM1eV4CxvPvzdki4-ohIWfKJIGW9R2lLjf99a", "qr_text": "https://timpbills.com/pay/AaPGFkVNYswrM1eV4CxvPvzdki4-ohIWfKJIGW9R2lLjf99a", "name": "Ada Obi", "business_name": "Mama Ada Kitchen"}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`36-resolve-old-business-code-after-reset.json` (POST /transfers/scan/resolve body `{"code": "AaGjx6gLsyATj9clDDB6HrnAzxvTgPl6KLRvBFqn11cWs-qJ"}`): **400**
```json
{"success": false, "data": null, "error": {"code": "QR_CODE_INACTIVE", "message": "This code is no longer active.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

### `DELETE /transfers/scan/business`: remove the name

This also kills the business code (and every copy of it).

`41-business-remove.json` (DELETE /transfers/scan/business): **200**
```json
{"success": true, "data": {"enabled": true, "eligible": true, "business_name": null}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`42-resolve-business-after-remove.json` (POST /transfers/scan/resolve body `{"code": "AaPGFkVNYswrM1eV4CxvPvzdki4-ohIWfKJIGW9R2lLjf99a"}`): **400**
```json
{"success": false, "data": null, "error": {"code": "QR_CODE_INACTIVE", "message": "This code is no longer active.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`43-business-code-not-set.json` (GET /transfers/scan/business-code): **404**
```json
{"success": false, "data": null, "error": {"code": "BUSINESS_NOT_SET", "message": "Set a business name first.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

An admin can clear a user's business name (`DELETE /admin/users/{id}/business-name`, audited). The
user then sees `business_name: null`, and their business code is inactive, exactly as above.

## 4. Resolve: `POST /transfers/scan/resolve`

Body: `{"code": "<what the camera read>"}`. Send the **full QR text** or the bare code; both
work.

Personal code:

`06-resolve-personal-qr-text.json` (POST /transfers/scan/resolve body `{"code": "https://timpbills.com/pay/AR4C3eJ5SdIG-HYIgDLOvMeLOSdIGMTmQDwBMYuS105ae5Wc"}`): **200**
```json
{"success": true, "data": {"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "name": "Ada Obi", "business_name": null, "kind": "personal", "amount": null, "code_expires_at": null, "request_id": null, "expires_in": 600}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

Request code. Prefill the amount from `data.amount` and **lock the field**:

`12-resolve-request.json` (POST /transfers/scan/resolve body `{"code": "Ad1nd5AJIAo0U37OpBN74Vhk8AKsf8XqywlkEYZvqUN0sA"}`): **200**
```json
{"success": true, "data": {"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "name": "Ada Obi", "business_name": null, "kind": "request", "amount": "5000.00", "code_expires_at": "2026-12-10T09:25:12Z", "request_id": "PLACEHOLDER-ID-10", "expires_in": 600}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

Business code. Show **both** names, the business name large and "Ada Obi" under it:

`37-resolve-business.json` (POST /transfers/scan/resolve body `{"code": "AaPGFkVNYswrM1eV4CxvPvzdki4-ohIWfKJIGW9R2lLjf99a"}`): **200**
```json
{"success": true, "data": {"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "name": "Ada Obi", "business_name": "Mama Ada Kitchen", "kind": "business", "amount": null, "code_expires_at": null, "request_id": null, "expires_in": 600}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

Business request code:

`40-resolve-business-request.json` (POST /transfers/scan/resolve body `{"code": "AYOYCOlswbUrj5r7UenZB121fx-fuLhee_8O1q9uu-yehQ"}`): **200**
```json
{"success": true, "data": {"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "name": "Ada Obi", "business_name": "Mama Ada Kitchen", "kind": "request", "amount": "1200.00", "code_expires_at": "2026-12-10T09:25:12Z", "request_id": "PLACEHOLDER-ID-13", "expires_in": 600}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

### Resolve errors

| Capture | Status | `code` | When |
|---|---|---|---|
| `46` | 422 | `CANNOT_SEND_TO_SELF` | the payer scanned their own code |
| `47` | 400 | `SCAN_CODE_INVALID` | not a Timpbills code (any other QR or link) |
| `48` | 400 | `SCAN_CODE_INVALID` | tampered: one character changed |
| `05`, `36`, `42` | 400 | `QR_CODE_INACTIVE` | reset, or the business name was removed |
| `25` | 400 | `SCAN_CODE_EXPIRED` | request older than 15 minutes |
| `17` | 409 | `QR_REQUEST_PAID` | request already paid |
| `22` | 409 | `QR_REQUEST_CANCELLED` | request cancelled |
| `49` | 404 | `RECIPIENT_NOT_FOUND` | payee cannot receive (suspended, closed, not ready) |
| `51` | 429 | `LOOKUP_LIMIT` | lookup lock (shared with Send to Timpbills lookup) |
| `50` | 401 | `UNAUTHORIZED` | no token |
| n/a | 503 | `QR_UNAVAILABLE` | server QR key not configured (API tests only) |
| n/a | 503 | `PAYMENTS_UNAVAILABLE` | Redis down (API tests only) |

`46-resolve-own-code.json` (POST /transfers/scan/resolve body `{"code": "AUk_uVx555mJN7iovAiBV92_DKyhbvsUx_q435rf84owOicu"}`): **422**
```json
{"success": false, "data": null, "error": {"code": "CANNOT_SEND_TO_SELF", "message": "You cannot send money to yourself.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`47-resolve-not-a-timpbills-code.json` (POST /transfers/scan/resolve body `{"code": "https://example.com/menu"}`): **400**
```json
{"success": false, "data": null, "error": {"code": "SCAN_CODE_INVALID", "message": "This is not a Timpbills pay code.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`48-resolve-tampered.json` (POST /transfers/scan/resolve body `{"code": "AR4C3eJ5SdIG-HYIgDLOAMeLOSdIGMTmQDwBMYuS105ae5Wc"}`): **400**
```json
{"success": false, "data": null, "error": {"code": "SCAN_CODE_INVALID", "message": "This is not a Timpbills pay code.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`25-resolve-expired-request.json` (POST /transfers/scan/resolve body `{"code": "AcQ8R4kZjQlqGfqJlinexRDn7gu-VOet5lq9dym2b72iZQ"}`): **400**
```json
{"success": false, "data": null, "error": {"code": "SCAN_CODE_EXPIRED", "message": "This code has expired. Ask for a new one.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`17-resolve-paid-request.json` (POST /transfers/scan/resolve body `{"code": "Ad1nd5AJIAo0U37OpBN74Vhk8AKsf8XqywlkEYZvqUN0sA"}`): **409**
```json
{"success": false, "data": null, "error": {"code": "QR_REQUEST_PAID", "message": "This request has already been paid.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`22-resolve-cancelled-request.json` (POST /transfers/scan/resolve body `{"code": "AVE83tXCPrazrJ9DhZZtLGnr0l9HyRKLJigvz8NSv-BsHg"}`): **409**
```json
{"success": false, "data": null, "error": {"code": "QR_REQUEST_CANCELLED", "message": "This request was cancelled.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`49-resolve-suspended-payee.json` (POST /transfers/scan/resolve body `{"code": "ATpsGgmkl3rf96ChdFJ3BQM8oNeLxl58CzZe6i1kEdZnb-jP"}`): **404**
```json
{"success": false, "data": null, "error": {"code": "RECIPIENT_NOT_FOUND", "message": "We could not find a Timpbills account that can receive money with these details.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`51-resolve-lookup-locked.json` (POST /transfers/scan/resolve body `{"code": "AR4C3eJ5SdIG-HYIgDLOvMeLOSdIGMTmQDwBMYuS105ae5Wc"}`): **429**
```json
{"success": false, "data": null, "error": {"code": "LOOKUP_LIMIT", "message": "Too many searches. Please try again later.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

## 5. Pay: the existing `POST /transfers/p2p`

Use `recipient_ref` from resolve, with the usual `X-Pin-Token` and `Idempotency-Key` headers.

`07-pay-personal-via-p2p-send.json` (POST /transfers/p2p body `{"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "amount": "1500.00"}`): **200**
```json
{"success": true, "data": {"reference": "202612101010TMPT67af08BBR2GMWA7B", "status": "success", "amount": "1500.00", "recipient_name": "Ada Obi", "narration": null, "created_at": "2026-12-10T09:10:12.143923Z"}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

A request must be paid for **exactly** its amount:

`13-pay-request-wrong-amount.json` (POST /transfers/p2p body `{"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "amount": "4000.00"}`): **422**
```json
{"success": false, "data": null, "error": {"code": "QR_AMOUNT_MISMATCH", "message": "Pay the exact amount on the request.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

`14-pay-request.json` (POST /transfers/p2p body `{"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "amount": "5000.00"}`): **200**
```json
{"success": true, "data": {"reference": "202612101010TMPT67af08PRF98NY0RH", "status": "success", "amount": "5000.00", "recipient_name": "Ada Obi", "narration": null, "created_at": "2026-12-10T09:10:12.420405Z"}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

Paying the same request again (same ref, new idempotency key): refused, and no money moves.

`16-pay-request-again.json` (POST /transfers/p2p body `{"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "amount": "5000.00"}`): **409**
```json
{"success": false, "data": null, "error": {"code": "QR_REQUEST_PAID", "message": "This request has already been paid.", "details": null}, "request_id": "PLACEHOLDER-TRACE-ID"}
```

A business code payment:

`38-pay-business.json` (POST /transfers/p2p body `{"recipient_ref": "PLACEHOLDER-RECIPIENT-REF", "amount": "2000.00"}`): **200**
```json
{"success": true, "data": {"reference": "202612101010TMPT67af08W154JFKKJP", "status": "success", "amount": "2000.00", "recipient_name": "Ada Obi", "narration": null, "created_at": "2026-12-10T09:10:12.771326Z"}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

The QR errors that `POST /transfers/p2p` can now return, **only** for a ref that came from a
request code: `QR_AMOUNT_MISMATCH` 422, `QR_REQUEST_PAID` 409, `QR_REQUEST_CANCELLED` 409,
`SCAN_CODE_EXPIRED` 400. A ref from a personal or business code, or from the normal lookup,
behaves exactly as before. While another send from the **same** payer for the same request is in
flight, you get the existing 409 `TX_IN_FLIGHT` (API tests only). Every other send error
(`INSUFFICIENT_BALANCE`, `TRANSFER_LIMIT_EXCEEDED`, `ACCOUNT_RESTRICTED` 423, spend lock,
`RECIPIENT_EXPIRED` when the ref is older than 10 minutes) is documented in
`docs/fe-integration-guide-anchor-p2p.md` and applies unchanged. A refused send (for example a
limit) frees the request, so the payer can try again.

### History: `meta.source`

Scan payments carry `meta.source`: `qr` (personal), `qr_business`, or `qr_request` (plus
`meta.qr_request_id`). A typed Send to Timpbills has no `source`. Use it for a "Paid by QR" label
or icon.

`44-payer-history-shows-source.json` (GET /transactions?type=p2p_sent&limit=3): **200**
```json
{"success": true, "data": {"items": [{"reference": "202612101010TMPT67af08W154JFKKJP", "type": "p2p_sent", "status": "success", "amount": "2000.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-10T09:10:12.771326Z", "category": null, "meta": {"source": "qr_business", "paid_from": "anchor", "recipient_name": "Ada Obi", "idempotency_key": "PLACEHOLDER-IDEMPOTENCY-KEY", "counterparty_reference": "202612101010TMPId938761BWXA9AYSC"}}, {"reference": "202612101010TMPT67af08PRF98NY0RH", "type": "p2p_sent", "status": "success", "amount": "5000.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-10T09:10:12.420405Z", "category": null, "meta": {"source": "qr_request", "paid_from": "anchor", "qr_request_id": "PLACEHOLDER-ID-10", "recipient_name": "Ada Obi", "idempotency_key": "PLACEHOLDER-IDEMPOTENCY-KEY", "counterparty_reference": "202612101010TMPId938763EKCEQMNHY"}}, {"reference": "202612101010TMPT67af08BBR2GMWA7B", "type": "p2p_sent", "status": "success", "amount": "1500.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-10T09:10:12.143923Z", "category": null, "meta": {"source": "qr", "paid_from": "anchor", "recipient_name": "Ada Obi", "idempotency_key": "PLACEHOLDER-IDEMPOTENCY-KEY", "counterparty_reference": "202612101010TMPId93876AT4CV6CPYK"}}], "total": 3}, "error": null, "request_id": "PLACEHOLDER-TRACE-ID"}
```

## Traps

- **`kind` differs between endpoints.** Resolve says `request` for any request code, including a
  business request. Use `business_name != null` to decide whether to show the business layout, not
  `kind`.
- **Two expiries on a request.** `code_expires_at` (resolve) and `expires_at` (payee side) are
  the request's own expiry; show them as "expires at". `expires_in` (600 s) is how long the
  `recipient_ref` lasts. If the payer waits longer than 10 minutes on the confirm screen, the send
  returns `RECIPIENT_EXPIRED`: scan again.
- **Present but null, never absent.** `business_name`, `amount`, `code_expires_at`, `request_id`,
  `paid_at` and `payer_name` are always in the body, and are `null` when they do not apply.
- **Timestamp precision varies.** `expires_at` from create has whole seconds
  (`"2026-12-10T09:24:11Z"`); `paid_at` and an expired row's `expires_at` have microseconds.
  Parse both.
- **Amounts are strings** with two decimals (`"5000.00"`) on output, and must be strings on input.
- **The host in `qr_text`.** The backend reads the last path segment, so
  `https://anything/pay/<code>` resolves. The scanner should pass a scan to resolve only when the
  host is `timpbills.com` (or it is a bare code), and otherwise say "This is not a Timpbills pay
  code." The backend is safe either way, because only the server can mint a code.
- **The lookup budget.** Resolve spends the Send to Timpbills lookup budget. No resolve outcome
  counts as a miss, but while the lookup lock is on, resolve returns `LOOKUP_LIMIT`.

## UX the app must show

- **Before paying, always show the payee's name** (the BVN name, plus the business name for a
  business code) and, for a request, the amount. Ask the payer to confirm. The name is the defence
  against a swapped sticker.
- **Reset is destructive.** Before calling either reset, warn: "Your old code, including printed
  copies, will stop working." After it, refetch and redraw the QR.
- **Removing the business name kills the business QR.** Warn the same way.
- **Request screen (payee):** show the amount and a countdown from `expires_at`. Poll
  `GET /requests/{id}` every 3 seconds while the screen is open; stop on `paid`, `cancelled` or
  `expired`, or when the screen closes. On `paid`, show "Paid by `payer_name`". On `expired`,
  offer "New request". On `paying`, show "Payment in progress".
- **Request (payer):** the amount field is prefilled and locked. On `QR_REQUEST_PAID`,
  `QR_REQUEST_CANCELLED` or `SCAN_CODE_EXPIRED`, show the message and go back to the scanner. Do
  not retry.
- **`QR_CODE_INACTIVE`:** the payee has changed their code. Show the message, and suggest asking
  them for their new code.
- **`CANNOT_SEND_TO_SELF`:** say it is their own code.
- **Business entry point:** only when `GET /business` says `enabled: true` **and**
  `eligible: true`. When `enabled` is false, hide it. When `enabled` is true but `eligible` is
  false, you may show "Verify your BVN to use a business QR" (the `TIER_REQUIRED` message).

## State machines

Payer:
```
scan ─► resolve ─┬─ 200 ─► confirm (name[, business name][, locked amount]) ─► PIN ─► POST /transfers/p2p ─► receipt
                 ├─ 400 SCAN_CODE_INVALID / QR_CODE_INACTIVE / SCAN_CODE_EXPIRED ─► message, back to scanner
                 ├─ 409 QR_REQUEST_PAID / QR_REQUEST_CANCELLED ─► message, back to scanner
                 ├─ 404 RECIPIENT_NOT_FOUND / 422 CANNOT_SEND_TO_SELF ─► message
                 └─ 429 LOOKUP_LIMIT / 503 QR_UNAVAILABLE / PAYMENTS_UNAVAILABLE ─► try later
```

Request (server side):
```
pending ──payer claims──► paying ──send succeeds──► paid
   │  ▲                      │
   │  └──send refused / stale claim (120 s, no money moved)
   ├──payee cancels──► cancelled
   └──15 min pass───► expired
```

## Staging (2026-12-10) `[S-01]`..`[S-23]`

Captured against `https://staging-api.timpbills.com` (image `785781e`, real Anchor sandbox) with
staging test users 3 (payee, tier 2) and 2 (payer, tier 1). Method, placeholders and the full
index are in `docs/fe-integration-captures/scan-to-pay-staging/README.md`. Three ₦100 sandbox sends
went through: personal `[S-06]`, request `[S-10]` and business `[S-17]`. Every shape matches the
local captures above.

The key is configured on staging: `my-code` answers 200, not 503 `QR_UNAVAILABLE`:

`[S-01]` (GET /transfers/scan/my-code): **200**
```json
{"success": true, "data": {"kind": "personal", "code": "AYHnJG62_w-17wb9CEr7dN7Tcgb_H1GzH67JlvIOErIlVQfV", "qr_text": "https://timpbills.com/pay/AYHnJG62_w-17wb9CEr7dN7Tcgb_H1GzH67JlvIOErIlVQfV", "name": "PLACEHOLDER_NAME", "business_name": null}, "error": null, "request_id": "PLACEHOLDER_TRACE_ID"}
```

**`eligible` is the tier alone.** The switch was unset here, yet a tier 2 user is `eligible`:

`[S-03]` (GET /transfers/scan/business): **200**
```json
{"success": true, "data": {"enabled": false, "eligible": true, "business_name": null}, "error": null, "request_id": "PLACEHOLDER_TRACE_ID"}
```

A request paid once, for its exact amount:

`[S-09]` (POST /transfers/p2p body `{"recipient_ref": "PLACEHOLDER_RECIPIENT_REF", "amount": "90.00"}`): **422**
```json
{"success": false, "data": null, "error": {"code": "QR_AMOUNT_MISMATCH", "message": "Pay the exact amount on the request.", "details": null}, "request_id": "PLACEHOLDER_TRACE_ID"}
```

`[S-11]` (GET /transfers/scan/requests/PLACEHOLDER_ID_1): **200**
```json
{"success": true, "data": {"id": "PLACEHOLDER_ID_1", "kind": "request", "code": "AeFV5MiuO5I3Liq1J3D9e5Sch7b0mMzM764ds-qah_vg9A", "qr_text": "https://timpbills.com/pay/AeFV5MiuO5I3Liq1J3D9e5Sch7b0mMzM764ds-qah_vg9A", "name": "PLACEHOLDER_NAME_USER_3", "business_name": null, "amount": "100.00", "status": "paid", "expires_at": "2026-12-10T14:42:31Z", "paid_at": "2026-12-10T14:27:33.705230Z", "payer_name": "PLACEHOLDER_NAME"}, "error": null, "request_id": "PLACEHOLDER_TRACE_ID"}
```

`[S-12]` (POST /transfers/p2p body `{"recipient_ref": "PLACEHOLDER_RECIPIENT_REF", "amount": "100.00"}`): **409**
```json
{"success": false, "data": null, "error": {"code": "QR_REQUEST_PAID", "message": "This request has already been paid.", "details": null}, "request_id": "PLACEHOLDER_TRACE_ID"}
```

A business code on staging (the switch was turned on for this capture only, then off again
`[S-20]`):

`[S-16]` (POST /transfers/scan/resolve body `{"code": "https://timpbills.com/pay/AYsRTI0nuhCnGPve2aVvi3rFseuCUwbFeVb0tWwTVLR2n03D"}`): **200**
```json
{"success": true, "data": {"recipient_ref": "PLACEHOLDER_RECIPIENT_REF", "name": "PLACEHOLDER_NAME_USER_3", "business_name": "Scan Test Kitchen", "kind": "business", "amount": null, "code_expires_at": null, "request_id": null, "expires_in": 600}, "error": null, "request_id": "PLACEHOLDER_TRACE_ID"}
```

`[S-19]` (POST /transfers/scan/resolve body `{"code": "AYsRTI0nuhCnGPve2aVvi3rFseuCUwbFeVb0tWwTVLR2n03D"}`): **400**
```json
{"success": false, "data": null, "error": {"code": "QR_CODE_INACTIVE", "message": "This code is no longer active.", "details": null}, "request_id": "PLACEHOLDER_TRACE_ID"}
```

`meta.source` on the payer's history (newest first):

`[S-21]` (GET /transactions?type=p2p_sent&limit=3): **200**
```json
{"success": true, "data": {"items": [{"reference": "202612101527TMPT27d241RRY6AAV4HM", "type": "p2p_sent", "status": "success", "amount": "100.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-10T14:27:42.097183Z", "category": null, "meta": {"source": "qr_business", "paid_from": "anchor", "recipient_name": "PLACEHOLDER_NAME_USER_3", "idempotency_key": "PLACEHOLDER_UUID_V4", "counterparty_reference": "202612101527TMPIf38e28HTYTZCR6AN"}}, {"reference": "202612101527TMPT27d24151NN6ZNXRV", "type": "p2p_sent", "status": "success", "amount": "100.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-10T14:27:32.416774Z", "category": null, "meta": {"source": "qr_request", "paid_from": "anchor", "qr_request_id": "PLACEHOLDER_ID_1", "recipient_name": "PLACEHOLDER_NAME_USER_3", "idempotency_key": "PLACEHOLDER_UUID_V4", "counterparty_reference": "202612101527TMPIf38e28BPFQ3TKGMS"}}, {"reference": "202612101527TMPT27d241WYZS9HAKB0", "type": "p2p_sent", "status": "success", "amount": "100.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-10T14:27:28.815975Z", "category": null, "meta": {"source": "qr", "paid_from": "anchor", "recipient_name": "PLACEHOLDER_NAME_USER_3", "idempotency_key": "PLACEHOLDER_UUID_V4", "counterparty_reference": "202612101527TMPIf38e288J5S8PEG4P"}}], "total": 4}, "error": null, "request_id": "PLACEHOLDER_TRACE_ID"}
```

## Verification table

| Behaviour | Status |
|---|---|
| Personal code 200, stable, reset kills the old code, 401 without a token | verified live (local) `01` to `05`; staging `[S-01]`, `[S-22]`, `[S-23]` |
| Reset limit 429 | verified live (local) `52` |
| Codes refused for a user who cannot receive | API tests only |
| Request create 200, min, max, float | verified live (local) `08` to `11` |
| Open and daily request limits | API tests only |
| Request get, cancel, not yours, expired, cancel after paid | verified live (local) `15`, `18` to `26` |
| Pay a request: wrong amount, exact amount, paid again | verified live (local, FAKE Anchor) `12` to `17`; **staging, real Anchor sandbox** `[S-07]` to `[S-12]` |
| `TX_IN_FLIGHT` while the same payer's send is in flight | API tests only |
| Claim ledger: refused send frees the request, stale claim release, lost link, one transfer per request | API tests only (internal, no FE shape) |
| Business: off, tier, blocked, invalid, set, get, code, reset, remove | verified live (local) `27` to `43`; staging off/set/code/pay/remove `[S-03]`, `[S-13]` to `[S-20]` |
| Business name change limit | API tests only |
| Admin clear of a business name | API tests only |
| Resolve personal, request, business, business request | verified live (local) `06`, `12`, `37`, `40`; staging `[S-02]`, `[S-08]`, `[S-16]` (business request: local only) |
| Resolve errors: own, invalid, tampered, suspended, locked, no token | verified live (local) `46` to `51`; staging own and invalid `[S-04]`, `[S-05]` |
| `meta.source` in history | verified live (local) `44`; staging `[S-21]` |
| `QR_UNAVAILABLE` 503 (no key outside dev), Redis down 503 | API tests only |
| `QR_SIGNING_KEY` configured on staging | **verified live (staging)** `[S-01]` (200, not 503) |
| Pay a personal code with real Anchor sandbox money | **verified live (staging)** `[S-06]` |
