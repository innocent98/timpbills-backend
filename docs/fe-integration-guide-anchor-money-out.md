# FE Integration Guide: paying from the Timpbills bank account (Anchor phase 4), 2026-12-03

Backend: PR #71 (`4bf8d4f` on `develop`). SOP: `docs/sop/2026-12-04-anchor-phase4-money-out.md`.
Evidence: staging captures `[P-01]` to `[P-20]` in `docs/fe-integration-captures/anchor-phase4-staging/` (see its README). Every body below is copied from those files; anything not captured live is marked **NOT verified live** inline, with where the shape came from.

Production stays off (L16). Everything here applies only to a user whose wallet has `provider: "anchor"`; Paystack wallets behave exactly as before.

## 1. What changed, in app terms
- A user with a Timpbills bank account (Anchor) **pays from that account**. Each purchase moves the money from their account to Timpbills before the biller is called. The endpoints, request bodies and success responses are unchanged.
- **No card top up** for these users. To add money they transfer into their Timpbills account number (phase 3). The backend refuses a card top up with 409.
- **Refunds** go back into the user's account the same way, usually within a second. They can briefly show as in progress.
- **Referral rewards** become real money in the account, with their own transaction type.
- **New errors** can come back from any purchase: payments paused, account on hold, payment declined.

## 2. Which flow to show: `GET /api/v1/wallet` [P-03]
```json
{"success": true, "data": {"balance": "400.00", "balance_cap": "500000.00", "currency": "NGN", "provider": "anchor", "card_funding_enabled": false}, "error": null, "request_id": "a4560fb66e7a4402b581ef17c4ca69c2"}
```
After a ₦100 purchase the same call returned `"balance": "300.00"` [P-08].

### Field traps
- `provider` and `card_funding_enabled` are **new**. An older backend (or a rollback) does not send them: treat absent as `provider: "paystack"`, `card_funding_enabled: true`, which is today's behaviour.
- Decide the card UI from `card_funding_enabled`, **not** from `provider`. Never offer card top up when it is `false`.
- `balance` is the Timpbills mirror. It changes only after a money movement completes on Anchor, so it can lag a purchase or refund by about a second.

## 3. Card top up is refused: `POST /api/v1/wallet/fund` [P-05]
Request (headers `Idempotency-Key`, `X-Pin-Token` as before): `{"amount": "100"}`
```json
{"success": false, "data": null, "error": {"code": "CARD_FUNDING_UNAVAILABLE", "message": "Card top up is not available on your account. Add money by bank transfer to your Timpbills account number.", "details": null}, "request_id": "334de484fb07471bb890bdc8f8a71685"}
```
Status **409**. Show the message and the account number screen (phase 3, `GET /api/v1/account/bank` [P-04] with `receiving_enabled: true`). Normally the app never calls this, because it hides card top up when `card_funding_enabled` is `false`.

## 4. A purchase: `POST /api/v1/bills/airtime` (same for every bill type)
Request [P-06] (headers `Authorization`, `Idempotency-Key`, `X-Pin-Token`):
```json
{"network": "mtn", "phone": "08011111111", "amount": "100"}
```
Response, 200:
```json
{"success": true, "data": {"reference": "202612032248TMP3c2eecAS2NMWSG9T", "status": "success", "delivered_amount": "100.00", "requested_amount": "100", "partial": false}, "error": null, "request_id": "7e12fe1e1a4644d8a4a3e446e8832dd6"}
```
Unchanged from today. Behind it [P-09]: the Anchor debit completed about 0.8 s after the request, the payment row has provider `anchor`, and the mirror went from ₦400.00 to ₦300.00.

### The transaction: `GET /api/v1/transactions/{reference}` [P-07]
```json
{"reference": "202612032248TMP3c2eecAS2NMWSG9T", "type": "airtime", "status": "success", "amount": "100.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-03T21:48:35.966811Z", "meta": {"phone": "08011111111", "network": "MTN", "paid_from": "anchor", "service_id": "mtn", "vtpass_transaction_id": "17963345177472825432158471"}}
```
- **New: `meta.paid_from: "anchor"`** on purchases paid from the Timpbills account. Show the Method row as "Timpbills balance". It is absent on Paystack-wallet purchases, and also absent on a purchase refused before any money moved (see section 6).

## 5. A failed purchase and its refund
Request [P-10]: `{"network": "mtn", "phone": "08022222222", "amount": "100"}` (VTPass's sandbox failure number). Response, 200:
```json
{"success": true, "data": {"reference": "202612032249TMP3c2eecS5CR7DFW1C", "status": "failed", "delivered_amount": "0.00", "requested_amount": "100", "partial": false}, "error": null, "request_id": "9a9309fdecb64384ba546c3187b17ee8"}
```
The failed purchase [P-13]:
```json
{"reference": "202612032249TMP3c2eecS5CR7DFW1C", "type": "airtime", "status": "failed", "amount": "100.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-03T21:49:41.820216Z", "meta": {"phone": "08022222222", "network": "MTN", "paid_from": "anchor", "service_id": "mtn"}}
```
The refund, a separate row [P-14]:
```json
{"reference": "202612032249TMPR3c2eec9JYRW3RVNB", "type": "refund", "status": "success", "amount": "100.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-03T21:49:50.027243Z", "meta": {"original_type": "airtime", "original_reference": "202612032249TMP3c2eecS5CR7DFW1C"}}
```
- The refund row appeared about 8 s after the purchase and was `success` 0.9 s later [P-11]. The money went back into the user's Anchor account, and the mirror returned to ₦300.00.
- Push `bill_failure_refund` was `sent` (FCM), and so was the email (Resend) [P-11]. The push text is not stored; **NOT verified live** (copy is the existing refund push, unchanged).
- **A refund can be `processing`** while the money moves back (and much longer if Timpbills' own account is short: the backend retries forever, it never drops a refund). **NOT verified live:** the refund completed before we could read it; the state comes from the code and unit tests. Show it as "Refund in progress", never as failed.

## 6. Errors from any purchase
Every error uses the standard envelope `{"success": false, "data": null, "error": {"code", "message", "details"}, "request_id"}`. In all of the cases below **no money left the user's account**.

| Status | `code` | `message` | Live? |
|---|---|---|---|
| 402 | `INSUFFICIENT_BALANCE` | "Wallet balance is not enough for this purchase" | verified live [P-12] |
| 503 | `PAYMENTS_UNAVAILABLE` | "Payments are paused for a moment. No money left your account. Please try again shortly." | **NOT verified live** (needs Anchor down or the kill switch on staging; code `app/api/v1/endpoints/bills.py:125` + unit tests) |
| 403 | `ACCOUNT_FROZEN` | "Your account is on hold. Please contact support." | **NOT verified live** (needs freezing a real test user, only with Adebayo's yes; code + unit tests) |
| 422 | `PAYMENT_DECLINED` | "This payment could not go through. No money left your account." | **NOT verified live** (Anchor declines with a reason other than balance or freeze; code + unit tests) |
| 409 | `TX_IN_FLIGHT` | "Transaction is still being processed; retry shortly" | **NOT verified live** for the Anchor lock case (two purchases at the same moment); code + unit tests. In that case `details` is `null` (no reference) |

The live 402 [P-12]:
```json
{"success": false, "data": null, "error": {"code": "INSUFFICIENT_BALANCE", "message": "Wallet balance is not enough for this purchase", "details": null}, "request_id": "5e6e0340c3324be98e7b88509033ee2a"}
```
### Traps
- **A refused purchase still leaves a `failed` row in history.** The 402 above produced `{"reference": "202612032250TMP3c2eec4XPAGS3PRB", "type": "airtime", "status": "failed", "amount": "50000.00", "meta": {"phone": "08011111111", "network": "MTN", "service_id": "mtn"}}` in the list [P-15], with **no** `paid_from` and no money movement. The same is true, by code, for the four errors above.
- For a 503 `PAYMENTS_UNAVAILABLE` the app may retry with the same key **only if the first attempt was not ambiguous**. After a timeout or any other 5xx, keep the key and treat the payment as pending. (The app does this as of `6c199f1`.)
- Show the server's `message` verbatim for 403 and 422. It is written for users and has no dashes.

## 7. History: `GET /api/v1/transactions?limit=6` [P-15]
`data` is `{"items": [...], "total": N}`, as before. New `type` values the list can contain:

| `type` | Label | Direction | Live? |
|---|---|---|---|
| `refund` | "Refund" ("Refund in progress" while `processing`) | money in | verified live (`success`) [P-14], [P-15] |
| `reward` | "Referral reward" | money in | **NOT verified live** (needs a full referral journey; unit tests) |
| `reward_clawback` | "Referral reward reversed" | money out | **NOT verified live**, and dormant: the backend has no trigger for it yet |
| `wallet_funding` with `meta.funding_channel: "anchor_book"` | "Money received from Timpbills" | money in | **NOT verified live** (only from the ops script's `--apply`, which was not run; code) |

An app that does not know a `type` must still render the row (amount and status) and not crash.

## 8. Push notifications
- `bill_success` and `bill_failure_refund` are unchanged and were delivered live [P-11].
- **New `referral_reward_credited`:** title "Referral reward", body "₦{amount} referral reward is in your account.". **NOT verified live** (code `app/services/notification_service.py:366`). On receipt, refresh the balance and the history, as for money in.

## 9. Backend behaviour the FE should know about
- Purchases take one more network hop (about 1 s on staging [P-09]). Keep the existing loading state; no new polling is needed, since the response is still final or `processing` as before.
- Refunds and rewards are sent by a background job, retried with backoff (30 s, 1, 2, 5, 15 min, then every 15 min), never dropped [P-17].
- Anchor's `book.transfer.*` webhooks have never reached staging [P-16]. A one-minute sweep settles everything, so a stuck `processing` refund resolves within about a minute once Anchor answers.
- Ops can pause all Anchor purchases with an app setting (the 503 above). Nothing to do in the app beyond showing the message.

## 10. UX rules the app must follow
1. **Never offer card top up when `card_funding_enabled` is `false`.** Offer "Add money by bank transfer" and show the account number. When a payment is short, show the shortfall and the account number (the app's Add money sheet).
2. **Never show a `processing` refund as failed.** Label it "Refund in progress", and tell the user the money is on its way back.
3. For 503, 403 and 422, show the server message, and **say no money was taken** (the messages already do).
4. A failed row with no `paid_from` after a 402 is normal; don't present it as a lost payment.
5. Treat absent `provider` / `card_funding_enabled` as Paystack with card on.

## 11. Verification table
| Behaviour | Status | Evidence |
|---|---|---|
| `GET /wallet` new fields for an `anchor` wallet | verified live | [P-03] |
| Fields absent on an old backend | NOT verified live | DTO defaults in the app; backend always sends them now |
| `POST /wallet/fund` 409 `CARD_FUNDING_UNAVAILABLE`, exact message | verified live | [P-05] |
| Purchase paid from Anchor: response unchanged, `paid_from: "anchor"`, mirror debited once | verified live | [P-06] to [P-09] |
| Forced biller failure: purchase `failed`, refund row `success`, money back via Anchor, push + email sent | verified live | [P-10], [P-11], [P-13], [P-14] |
| Refund `processing` state | NOT verified live | too fast to observe (0.9 s); code + unit tests |
| 402 `INSUFFICIENT_BALANCE` (status 402, not 422), exact message | verified live | [P-12] |
| Refused purchase leaves a `failed` row without `paid_from` | verified live | [P-15] |
| 503 `PAYMENTS_UNAVAILABLE` / unknown Anchor outcome | NOT verified live | needs Anchor down; unit tests |
| 403 `ACCOUNT_FROZEN` | NOT verified live | needs a frozen test user (Adebayo's yes); unit tests |
| 422 `PAYMENT_DECLINED` | NOT verified live | unit tests |
| 409 `TX_IN_FLIGHT` without reference (Anchor lock) | NOT verified live | unit tests |
| `reward` / `reward_clawback` rows and `referral_reward_credited` push | NOT verified live | need a full referral journey; unit tests |
| Gift card purchase from Anchor | NOT verified live | the cheapest sandbox card quotes ₦16,995 [P-20]; test user 1 holds ₦300; topping up needs another sandbox simulation (not approved) |
| Book transfers keep Anchor and mirror in step (drift unchanged) | verified live | [P-01], [P-18] |
| `book.transfer.*` webhook path | NOT verified live | staging received none [P-16]; the sweep covers it [P-17] |
| Stuck-credit alert after 5 failures | NOT verified live | unit tests |
| Ops script refuses a non-Master transfer (strict L12) | verified live (dry run) | [P-19] |
