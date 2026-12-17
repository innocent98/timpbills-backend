# FE integration guide: send money to a bank account (Anchor phase 6, NIP)

Every body in this guide is copied from a live call against **staging** on 2026-12-08, image `ca625fa`. The captures are in `docs/fe-integration-captures/anchor-phase6-staging/`, cited as `[P6-NN]`, and their README explains the placeholders and what money moved. Anything not exercised live is marked **NOT verified live**, with the reason and where the shape comes from instead. See the verification table at the end.

## Changes 2026-12-17 (NOT verified live)

- **Minimum is ₦100** (was ₦50) for bank transfers, Timpbills sends, money requests, scan to pay and business payments. The reply below was captured from the app running in the test harness, not from staging:

```json
{"success": false, "data": null, "error": {"code": "AMOUNT_TOO_LOW", "message": "The least you can send is ₦100.", "details": null}, "request_id": "6132008a37f0464fbf8d2f3ffb2b8bd4"}
```

- **Stamp duty is now collected before the transfer is sent.** Preview and send bodies are unchanged. What changes in history (from tests, not a live capture):
  - The `levy` row exists from the moment the user confirms, not only once the bank accepts. The balance drops by the ₦50 even while the outcome is unknown.
  - A transfer the bank rejects: the `levy` row ends `failed` and a `refund` row returns the ₦50, the same as the ₦10 fee.
  - A transfer returned later: the `levy` row ends `refunded` and a `refund` row returns the ₦50.
  - The ₦50 and the fee come back a moment **after** the amount. Show each refund row; do not expect one combined credit.

## What the feature is (app terms)
- **Send to bank.** A user sends naira from their Timpbills balance to any Nigerian bank account. Flow: pick a bank, type the 10 digit account number, see the account name, enter the amount and an optional note, see the preview (fee, free transfers left today, stamp duty, total), approve with the PIN, then a status page.
- **Fees.** The first 3 bank transfers a day are free. From the 4th, each costs ₦10. Transfers of ₦10,000 or more also carry ₦50 stamp duty. The preview shows both; the user never pays more than the preview showed (see `FEE_CHANGED`).
- **Timpbills accounts are free.** If the number typed is a Timpbills account (Providus), the resolve answers `route: "timpbills"` and the flow becomes the phase 5 free send (`POST /transfers/p2p`). It does not use a free bank slot.
- **One daily limit** is shared by bank transfers and P2P sends [P6-08].
- **Who sees it.** Only when `GET /wallet` says `provider: "anchor"` **and** `bank_transfers_enabled: true` [P6-01]. Hide "To bank account" otherwise, including on deep links.

## Auth and headers
| Call | `Authorization: Bearer` | `X-Pin-Token` | `Idempotency-Key` |
|---|---|---|---|
| `GET /transfers/banks` | yes | no | no |
| `POST /transfers/bank/resolve` | yes | no | no |
| `POST /transfers/bank/preview` | yes | no | no |
| `POST /transfers/bank` (send) | yes | **yes** (`POST /auth/pin/verify`, valid 5 minutes) | **yes**, a fresh UUID per new transfer |

Missing PIN token: 401 [P6-16]
```json
{"code": "PIN_TOKEN_REQUIRED", "message": "Missing X-Pin-Token", "details": null}
```
Missing key: 400 [P6-17]
```json
{"code": "IDEMPOTENCY_KEY_REQUIRED", "message": "Idempotency-Key header required for this endpoint", "details": null}
```

## 1. Banks: `GET /api/v1/transfers/banks`
200 [P6-02], 292 entries, `{code, name}` (first two shown):
```json
{"success": true, "data": [{"code": "110005", "name": "3LINE CARD MANAGEMENT LIMITED"}, {"code": "120001", "name": "9 Payment Service Bank"}, "..."], "error": null, "request_id": "..."}
```
- Names come in Anchor's casing (`GTBANK PLC`, `PROVIDUS BANK`, `9 Payment Service Bank`). Search case-insensitively.
- The list includes wallets and test entries (e.g. `999999` "NIP VIRTUAL BANK" resolves 200 on staging) [P6-07 note]. Cache it for the session; it rarely changes.

## 2. Resolve: `POST /api/v1/transfers/bank/resolve`
Request [P6-03]:
```json
{"bank_code": "000013", "account_number": "PLACEHOLDER_NUBAN_OTHER"}
```
**The response shape depends on `route`. Branch on `route` before reading anything else.**

Bank account, 200 [P6-03]:
```json
{"success": true, "data": {"route": "bank", "beneficiary_ref": "PLACEHOLDER_BENEFICIARY_REF_A", "account_name": "PLACEHOLDER_NAME_OTHER", "bank_name": "GTBANK PLC", "expires_in": 600}, "error": null, "request_id": "3a5012dea5944a9dab4135ba61960fff"}
```
Timpbills account, 200 [P6-04]:
```json
{"success": true, "data": {"route": "timpbills", "recipient_ref": "PLACEHOLDER_RECIPIENT_REF", "name": "PLACEHOLDER_NAME_U1", "expires_in": 600}, "error": null, "request_id": "4cfae846451b49c9a52d2dff3a7b47ab"}
```
- `route: "bank"` gives `beneficiary_ref` + `account_name` + `bank_name`. `route: "timpbills"` gives `recipient_ref` + `name` and **no** `bank_name`. Different keys for the name: `account_name` vs `name`.
- On `route: "timpbills"`, show the "Timpbills account, free" note and continue with the phase 5 send (`POST /transfers/p2p` with `recipient_ref`, see `fe-integration-guide-anchor-p2p.md`). Do not call bank preview or bank send.
- `beneficiary_ref` / `recipient_ref` expire in 600 seconds and are bound to the user who resolved. Keep them in memory only.
- Show `account_name` exactly. Do not let the user edit it.

### Resolve errors (exact bodies)
| Case | HTTP | `error` |
|---|---|---|
| caller's own account number [P6-05] | 422 | `{"code": "CANNOT_SEND_TO_SELF", "message": "You cannot send money to yourself.", "details": null}` |
| not 10 digits [P6-06] | 422 | `{"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "value_error", "loc": ["body", "account_number"], "msg": "Value error, account number must be 10 digits", "ctx": {"error": {}}}]}` |
| bank code not in the list [P6-07] | 422 | `{"code": "BANK_NOT_SUPPORTED", "message": "This bank is not supported.", "details": null}` |
| more than 20 resolves a minute [P6-37] | 429 | `{"code": "LOOKUP_LIMIT", "message": "Too many searches. Please try again later.", "details": null}` |
| name enquiry miss | 404 | `BANK_ACCOUNT_NOT_FOUND` "We could not verify this account. Check the account number and bank." **NOT verified live:** the sandbox answers every number with a random name. Copy from the backend code (`app/services/p2p_errors.py`). |

- **Validate 10 digits on the client** so the user never sees the raw `VALIDATION_ERROR` list. If it does come back, show "Enter a 10 digit account number", not `details`.
- The 429 sets in after 20 resolves in a minute (verified live). Disable Continue and show the message.

## 3. Preview: `POST /api/v1/transfers/bank/preview`
Request [P6-08]:
```json
{"beneficiary_ref": "PLACEHOLDER_BENEFICIARY_REF_A", "amount": "100.00"}
```
Free, 200 [P6-08]:
```json
{"success": true, "data": {"amount": "100.00", "fee": "0.00", "stamp_duty": "0.00", "total": "100.00", "free_transfers_left_today": 3, "daily_remaining": "199800.00"}, "error": null, "request_id": "8d14d2d1de1a4ecba2197a2c3e0d057d"}
```
4th of the day [P6-24]:
```json
{"amount": "100.00", "fee": "10.00", "stamp_duty": "0.00", "total": "110.00", "free_transfers_left_today": 0, "daily_remaining": "199500.00"}
```
₦10,000 [P6-32]:
```json
{"amount": "10000.00", "fee": "10.00", "stamp_duty": "50.00", "total": "10060.00", "free_transfers_left_today": 0, "daily_remaining": "199400.00"}
```
- **`amount` must be a JSON string**, never a number. A number is 422 `VALIDATION_ERROR` "amount must be a string" [P6-11].
- All money fields are strings with 2 decimals. `free_transfers_left_today` is an integer.
- `daily_remaining` is shared with P2P: test user 2 had sent ₦200 by P2P earlier that day, so it starts at ₦199,800 of ₦200,000 [P6-08].
- Show "Free" when `fee` is `"0.00"`, and "Free transfers left today: N" from `free_transfers_left_today`. Show the stamp duty line only when `stamp_duty` is not `"0.00"`.
- **Keep `fee` from the preview: the send must echo it as `expected_fee`.**
- **The preview is not a reservation.** It does not check another transfer in flight, and does not re-check whether the account became a Timpbills account. The send can still answer 409 `TX_IN_FLIGHT` or 400 `BENEFICIARY_EXPIRED` after a clean preview (see send errors).

### Preview errors (exact bodies)
| Case | HTTP | `error` |
|---|---|---|
| below ₦100 (changed 2026-12-17, see "Changes") | 422 | `{"code": "AMOUNT_TOO_LOW", "message": "The least you can send is ₦100.", "details": null}` |
| over the per transfer limit [P6-10] | 422 | `{"code": "TRANSFER_LIMIT_EXCEEDED", "message": "The most you can send at once is ₦100,000.", "details": {"limit": "per_transaction", "remaining": "100000.00"}}` |
| amount + fee + duty above the balance [P6-30] | 402 | `{"code": "INSUFFICIENT_BALANCE", "message": "Wallet balance is not enough for this purchase", "details": null}` |
| junk or expired `beneficiary_ref` [P6-12] | 400 | `{"code": "BENEFICIARY_EXPIRED", "message": "Check the account again.", "details": null}` |
| amount as a JSON number [P6-11] | 422 | `VALIDATION_ERROR`, `details[0].msg`: "Value error, amount must be a string" |

- **402 counts the duty.** ₦10,894 with a ₦10,924 balance fails: amount + fee fits, amount + fee + ₦50 does not [P6-30]. Do not pre-check the balance against `amount` alone.
- The per transfer limit is the user's tier limit (₦100,000 for tier 1 here). The message carries the number; show it verbatim.
- On `BENEFICIARY_EXPIRED`, send the user back to the account step to resolve again.

## 4. Send: `POST /api/v1/transfers/bank`
Request [P6-13] (headers: Bearer, `X-Pin-Token`, `Idempotency-Key`):
```json
{"beneficiary_ref": "PLACEHOLDER_BENEFICIARY_REF_A", "amount": "100.00", "expected_fee": "0.00", "narration": "rent share"}
```
Response 200 [P6-13]:
```json
{"success": true, "data": {"reference": "202612082205TMPB27d241ZP93JDR55P", "status": "processing", "amount": "100.00", "fee": "0.00", "stamp_duty": "0.00", "total": "100.00", "recipient_name": "PLACEHOLDER_NAME_OTHER", "bank_name": "GTBANK PLC", "narration": "rent share", "created_at": "2026-12-08T21:05:25.028007Z"}, "error": null, "request_id": "9ea824059a7442caaa724aa8b373b745"}
```
- **`expected_fee` is required** and must be the preview's `fee`. A different value is 409 `FEE_CHANGED` (below).
- `narration` is optional; without it the response has `"narration": null` [P6-22]. Max 100 characters [P6-18].
- **HTTP 200 does not mean delivered.** `status` is the transaction status: `processing` (Anchor accepted it; the result comes by push), `pending` (outcome not known yet), or `success` (rare on the first response, common on a replay). Show "Transfer on its way" for `processing` and `pending`.
- On staging every send came back `processing` and settled to `success` about 1.5 s later [P6-80]; real banks may take longer (see NOT verified live).
- With a fee or duty, `fee`, `stamp_duty` and `total` are filled in [P6-26], [P6-33]:
```json
{"reference": "202612082206TMPB27d2417G8N3T42Y3", "status": "processing", "amount": "10000.00", "fee": "10.00", "stamp_duty": "50.00", "total": "10060.00", "recipient_name": "PLACEHOLDER_NAME", "bank_name": "GTBANK PLC", "narration": "school fees", "created_at": "2026-12-08T21:06:35.020230Z"}
```

### Replays
- Same key, same body: the same response, no second transfer [P6-14], [P6-80] (five sends, five NIP rows).
- **A replay returns the current status:** the same key and body after settlement answered `status: "success"`, with the original `request_id` [P6-21]. On a network timeout, retry with the **same** key and **the identical body** (same `beneficiary_ref`, amount, `expected_fee`, note).
- Same key with any different field, including a newer `beneficiary_ref` from a fresh resolve: 409 `IDEMPOTENCY_CONFLICT` [P6-15], [P6-45]. Keep the exact body with the key.
- **After a send that failed with a 4xx/5xx error, use a new key** for the next attempt. (Reusing a key after a failed send accepts a new body. **NOT verified live:** no send failed at Anchor on staging; from the Task 5 review, same as P2P.)

### Send errors (exact bodies)
| Case | HTTP | `error` |
|---|---|---|
| `expected_fee` differs from the current fee [P6-25] | 409 | `{"code": "FEE_CHANGED", "message": "The fee for this transfer has changed. Check the new total and try again.", "details": {"amount": "100.00", "fee": "10.00", "stamp_duty": "0.00", "total": "110.00", "free_transfers_left_today": 0, "daily_remaining": "199500.00"}}` |
| same key, different body [P6-15] | 409 | `{"code": "IDEMPOTENCY_CONFLICT", "message": "Idempotency key reused with different request", "details": null}` |
| amount + fee + duty above the balance [P6-31] | 402 | `{"code": "INSUFFICIENT_BALANCE", "message": "Wallet balance is not enough for this purchase", "details": null}` |
| note over 100 characters [P6-18] | 422 | `{"code": "NARRATION_TOO_LONG", "message": "Keep your note to 100 characters or fewer.", "details": null}` |
| no PIN token / no key [P6-16], [P6-17] | 401 / 400 | see Auth and headers |

**From the backend code, NOT verified live** (the sandbox never declined, and no switch was flipped during the run; each is unit tested):
| Case | HTTP | `code`, message |
|---|---|---|
| Anchor declined the transfer, no fee taken | 422 | `PAYMENT_DECLINED` "This payment could not go through. No money left your account." |
| Anchor declined, a ₦10 fee was taken (it comes back as a refund row) | 422 | `PAYMENT_DECLINED` "This transfer could not go through. Any fee taken will be returned to your balance." |
| Anchor says the bank is unreachable (`SYSTEM_UNAVAILABLE`) | 422 | `BANK_UNAVAILABLE` "The recipient's bank is not available right now. Please try again later." |
| name enquiry miss at send time | 404 | `BANK_ACCOUNT_NOT_FOUND` (copy above) |
| the account became a Timpbills account since the resolve | 400 | `BENEFICIARY_EXPIRED` "Check the account again." |
| another money movement in flight for this user | 409 | `TX_IN_FLIGHT` "Transaction is still being processed; retry shortly" |
| bank-out switched off, Anchor off or money-out off | 503 | `PAYMENTS_UNAVAILABLE` "Payments are paused for a moment. No money left your account. Please try again shortly." |
| account not active on Anchor | 409 | `ACCOUNT_NOT_READY` "Sending is not available on your account yet." |
| account frozen | 403 | `ACCOUNT_FROZEN` "Your account is on hold. Please contact support." |
| wallet spend-locked | 423 | `WALLET_SPEND_LOCKED` (phase 4 copy) |

**On `FEE_CHANGED`:** `details` is a full new preview. Re-open the confirm screen with the new fee and total, and on approval send with the new `expected_fee` and **a fresh `Idempotency-Key`**. Never auto-resend.

## 5. Transaction rows: `GET /api/v1/transactions/{reference}` and `GET /api/v1/transactions`
Bank transfer detail [P6-34]:
```json
{"reference": "202612082206TMPB27d2417G8N3T42Y3", "type": "bank_transfer", "status": "success", "amount": "10000.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-08T21:06:35.020230Z", "meta": {"fee": "10.00", "bank_code": "000013", "bank_name": "GTBANK PLC", "narration": "school fees", "paid_from": "anchor", "stamp_duty": "50.00", "account_name": "PLACEHOLDER_NAME", "fee_reference": "202612082206TMPF27d241JDJSKBV6V5", "account_number": "PLACEHOLDER_NUBAN_OTHER", "levy_reference": "202612082206TMPL27d241EJT3HB1DAZ", "idempotency_key": "PLACEHOLDER_UUID_V4_I", "notified_successful": true}}
```
The fee and the duty are **their own rows**, linked back by `meta.parent_reference` [P6-35]:
```json
{"reference": "202612082206TMPL27d241EJT3HB1DAZ", "type": "levy", "status": "success", "amount": "50.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-08T21:06:36.837798Z", "meta": {"paid_from": "anchor", "parent_reference": "202612082206TMPB27d2417G8N3T42Y3"}}
{"reference": "202612082206TMPF27d241JDJSKBV6V5", "type": "transfer_fee", "status": "success", "amount": "10.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-08T21:06:35.024279Z", "meta": {"paid_from": "anchor", "parent_reference": "202612082206TMPB27d2417G8N3T42Y3"}}
```
After a reversal, the fee comes back as a **`refund`** row [P6-43]:
```json
{"reference": "202612082209TMPR27d241NQJCC6JR9C", "type": "refund", "status": "success", "amount": "10.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-08T21:09:23.783749Z", "meta": {"original_type": "transfer_fee", "original_reference": "202612082206TMPF27d241FPKKXNDPPD"}}
```

### Field traps
- **Top-level `fee` on a `bank_transfer` row is `"0.00"` even when a fee was charged.** The fee lives in `meta.fee` and in its own `transfer_fee` row [P6-34]. Read `meta.fee` and `meta.stamp_duty` for the detail page.
- **`meta.fee_reference` and `meta.levy_reference` are absent** when there was no fee or no duty [P6-19]. Treat absent as "none".
- Fee and duty rows point **up** with `meta.parent_reference`; the bank row points **down** with `meta.fee_reference` / `meta.levy_reference`. A fee refund points at the **fee row** with `meta.original_reference`, not at the bank row [P6-43].
- **After a reversal the fee row stays `success`**; the money back is the separate `refund` row. The `bank_transfer` row becomes `refunded` [P6-41], [P6-42]. Do not try to infer the refund from the fee row's status.
- History rows for one ₦10,000 transfer: up to three (`bank_transfer`, `transfer_fee`, `levy`), plus `refund` if it was returned. Group by `parent_reference` if the design shows one card.
- `meta.account_number` is the full number on the user's own row (shown here as a placeholder). Display it masked if the design calls for it.
- `meta.account_name` on the row is what name enquiry returned at send time. On staging it differs between resolves (random sandbox names); in production it is the bank's name for the account.
- `meta.narration` is absent when there was no note [P6-28].
- `meta.simulated: true` appears only on staging rows settled by the simulator [P6-41]. Ignore it.

## State machines and polling
**`bank_transfer` row:**

| State | Meaning | FE shows |
|---|---|---|
| `processing` | Anchor accepted it; waiting for the bank | "Transfer on its way" |
| `pending` | outcome not known yet (Anchor did not answer in time) | "Transfer on its way" |
| `success` | delivered | "Transfer successful" |
| `refunded` | failed or returned by the bank; money back in the balance | "Transfer failed" / "Transfer returned" |
| `failed` | never left (declined at send) | the send error message |

Seen live: `processing` → `success` [P6-13], [P6-19]; `success` → `refunded` by a simulated reversal [P6-41]. `pending` and `processing` → `refunded` (failed after accept) are **NOT verified live** (sandbox transfers complete at once; the simulator refuses `failed` on a completed row [P6-83]); unit tested.

Polling: on the status page poll `GET /transactions/{reference}` every 2 s for 10 s, then every 10 s up to 2 minutes, then stop and leave "Transfer on its way" (the push and the next history load bring the result). A row can go `success` → `refunded` later (a bank return), so **never cache a successful transfer as final**: reload the row on the detail page.

## UX the FE must surface
- **Never retry a `processing` or `pending` transfer with a new key, and never tell the user it failed because of a timeout.** On a timeout, retry with the same key and body: it returns the current status [P6-21].
- **The preview's total is what the user pays.** If the server's fee changed, the send refuses with `FEE_CHANGED`; show the new total and ask again. Never send a different `expected_fee` silently.
- **A successful transfer can come back.** A bank return turns the row to `refunded` and refunds amount + fee + duty (the duty refund is NOT verified live, see the table). Copy must not promise the money "can't be returned".
- **Balance moves at send time.** The balance drops by amount + fee + duty on the 200 [P6-20], [P6-29], [P6-36], not on delivery. A return brings it back [P6-44].
- **A declined send after a fee was taken** briefly shows the fee gone, then a `refund` row restores it. The message says "Any fee taken will be returned to your balance." Show it verbatim. **NOT verified live** (see above).
- **Free transfers counter:** only bank transfers count. P2P sends and Timpbills-routed sends never use a free slot (backend rule, unit tested).
- **Timpbills route:** after a `route: "timpbills"` resolve the transfer is free and instant. Show the note before the amount step.
- Show every error message verbatim; they carry the amounts and tier rules. Exception: `VALIDATION_ERROR`, which needs your own copy.

## Push and email
| Event | Title | Channel |
|---|---|---|
| `bank_transfer_successful` | "Transfer successful" | email sent [P6-80]; push (see below) |
| `bank_transfer_reversed` | "Transfer returned" | email sent [P6-84]; push (see below) |
| `bank_transfer_failed` | "Transfer failed" | NOT verified live (no failed transfer could be produced) |

Push bodies (from the backend code, `app/services/notification_service.py`; **NOT verified live:** test user 2 has no device, so only emails were sent):
- successful: "₦{amount} sent to {account_name}, {bank_name}."
- failed, money had moved: "Your transfer of ₦{amount} to {account_name} did not go through. ₦{refund} is back in your balance."
- failed, nothing had moved: "Your transfer of ₦{amount} to {account_name} did not go through. No money left your account."
- reversed: "Your transfer of ₦{amount} to {account_name} was returned by the bank. ₦{refund} is back in your balance."

Push routing: all three open the transaction by `reference`. The iOS simulator pass (plan Task 11) covers the device side.

## Caveats
- **Staging only:** the sender is test user 2, tier 1, linked to sandbox probe B by a staging script. Tier 1 limits applied at capture time (₦100,000 per transfer, ₦200,000 a day); since the tier table of 2026-12-09 tier 1 sends ₦50,000 per transfer and ₦50,000 a day.
- The run leaves test user 2's mirror about ₦160 above Anchor (two simulated reversals, and the ₦50 duty the sandbox never took). Expected; see the captures README.
- The real `nip.transfer.initiated` and `.successful` webhooks reached staging and carry ids only [P6-81], [P6-82]. The FE never depends on a webhook.
- `999999` "NIP VIRTUAL BANK" is a real entry in Anchor's bank list and resolves 200; use a code outside the list to see `BANK_NOT_SUPPORTED` [P6-07].

## NOT verified live (and why)
- **Real settlement timing:** sandbox NIP completes in about 1.5 s; real banks can take minutes. Hence the polling and the "on its way" copy.
- **Real `nip.transfer.failed` / `.reversed` payloads and a return credit:** the sandbox cannot produce a failed-after-accept or a bank return; reversals here are simulated [P6-83]. Phase 7's live proof includes one.
- **Anchor's ₦50 NIP fee source** (Master, not the user) and **stamp duty deduction by Anchor:** the sandbox takes neither. Live proof only (phase 7, N4).
- **What the recipient's bank statement shows** (narration, sender name): live proof only.
- **Name enquiry misses (`BANK_ACCOUNT_NOT_FOUND`):** the sandbox resolves every number to a random name.
- **Anchor per-account NIP limits:** unset in the sandbox.
- **Declines (`PAYMENT_DECLINED` with and without a fee), `BANK_UNAVAILABLE`, `TX_IN_FLIGHT`, `PAYMENTS_UNAVAILABLE`, `ACCOUNT_FROZEN`, `WALLET_SPEND_LOCKED`:** not reachable on staging without unapproved changes; unit tested; copy from code.
- **`bank_transfers_enabled: false`** in `GET /wallet`: the switch was only turned on in this run. The iOS pass checks hiding the option when it is off.
- **Daily limit (`TRANSFER_LIMIT_EXCEEDED` with `limit: "daily"`):** the test balance is far below ₦200,000; the shared count is shown by `daily_remaining` [P6-08].
- **Levy refund on a return:** only free and ₦10-fee transfers were reversed, to keep staging drift small.

## Verification table
| Behaviour | Status |
|---|---|
| wallet flag `bank_transfers_enabled: true` | verified live [P6-01] |
| bank list | verified live [P6-02] |
| resolve: bank route, Timpbills route | verified live [P6-03], [P6-04] |
| resolve: own number, malformed, unknown bank, throttle | verified live [P6-05], [P6-06], [P6-07], [P6-37] |
| resolve: name enquiry miss | NOT verified live: sandbox resolves everything |
| preview: free, 4th with ₦10, ₦10,000 with duty | verified live [P6-08], [P6-24], [P6-32] |
| preview: below minimum, per transfer limit, float amount, bad ref | verified live [P6-09], [P6-10], [P6-11], [P6-12] |
| 402 counts the duty (preview and send) | verified live [P6-30], [P6-31] |
| daily limit shared with P2P | partly: `daily_remaining` reflects the P2P [P6-08]; the `daily` error is not reached |
| send ₦100 with a note: 200 `processing` | verified live [P6-13] |
| send without a note | verified live [P6-22] |
| replay same key: same response, one transfer | verified live [P6-14], [P6-80] |
| replay after settlement returns the current status | verified live [P6-21] |
| key conflict (different fee, newer ref) | verified live [P6-15], [P6-45] |
| `FEE_CHANGED` with the new preview | verified live [P6-25] |
| ₦10 fee from the 4th transfer, `transfer_fee` row | verified live [P6-26], [P6-27] |
| ₦50 stamp duty, `levy` row, `parent_reference` links | verified live [P6-33], [P6-34], [P6-35] |
| no PIN token, no key, note too long | verified live [P6-16], [P6-17], [P6-18] |
| balances at each step | verified live [P6-01], [P6-20], [P6-29], [P6-36], [P6-44] |
| settlement by real `nip.transfer.successful` webhook | verified live [P6-80], [P6-82] |
| `nip.transfer.initiated` payload | verified live [P6-81] (stored, not processed) |
| reversed after success: row `refunded`, fee `refund` row, balance back | verified live (simulated outcome through the real `settle_nip`) [P6-41] to [P6-44] |
| failed after accept, levy refund | NOT verified live: no pending row exists on the sandbox; simulator refuses `failed` on a completed row [P6-83]; unit tested |
| declines, bank unavailable, in flight, switch off, frozen, spend lock | NOT verified live; unit tested; copy from code |
| email notifications successful / reversed | verified live [P6-80], [P6-84] |
| push notifications | NOT verified live: no device token on test user 2; iOS pass |
| real settlement timing, Anchor fee source, stamp duty by Anchor, statement text, Anchor NIP limits | NOT verified live: production live proof (phase 7) |
