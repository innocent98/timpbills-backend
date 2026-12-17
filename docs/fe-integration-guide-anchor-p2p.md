# FE integration guide: send money to a Timpbills user, request money, report a problem (Anchor phase 5)

Every body in this guide is copied from a live call against **staging** on 2026-12-08, image `641e32f`. The captures are in `docs/fe-integration-captures/anchor-phase5-staging/`, cited as `[P5-NN]`, and their README explains the placeholders. Anything not exercised live is marked **NOT verified live**, with the reason. See the verification table at the end.

## What the feature is (app terms)
- **Send.** A user sends money from their Timpbills balance to another Timpbills user, found by phone number or Timpbills account number. It is free and normally lands in about a second.
- **Request money.** A user asks another Timpbills user for an amount, with an optional note. The other user sees it under Requests, Incoming, and can Pay (the same confirm flow as Send, prefilled) or Decline. The requester can Cancel. A request expires after 7 days.
- **Report a problem.** Either party can report a transfer (or the payee can report an incoming request). A report goes to the ops queue. **It does not stop, reverse or return money.**
- **Who sees it.** Only users whose `GET /wallet` says `provider: "anchor"` [P5-01]. Hide Send, Request money and Requests for everyone else, including on deep links and pushes.

## Auth and headers
| Call | `Authorization: Bearer` | `X-Pin-Token` | `Idempotency-Key` |
|---|---|---|---|
| lookup | yes | no | no |
| send | yes | **yes** (from `POST /auth/pin/verify`, valid 5 minutes) | **yes**, a fresh UUID per attempt |
| request create | yes | no | **yes** |
| request list / decline / cancel | yes | no | no |
| request pay | yes | **yes** | **yes** |
| report | yes | no | no |

Reuse the PIN token while it is valid (the app's 5 minute PIN window); never ask for the PIN per transfer.

## 1. Lookup: `POST /api/v1/transfers/p2p/lookup`
Request [P5-05]:
```json
{"type": "phone", "value": "PLACEHOLDER_PHONE_USER_2"}
```
`type` is `"phone"` or `"account_number"` [P5-06]. Response 200 [P5-05]:
```json
{"success": true, "data": {"recipient_ref": "PLACEHOLDER_RECIPIENT_REF", "name": "PLACEHOLDER_NAME_USER_2", "expires_in": 600}, "error": null, "request_id": "100bc5959bdc4b989c913b8bc90cea9f"}
```
- Show `name` and nothing else. It is the recipient's full verified name.
- Keep `recipient_ref` in memory for the send or the request. It expires in 600 seconds and is bound to the user who looked it up.

Miss, 404 [P5-07]:
```json
{"success": false, "data": null, "error": {"code": "RECIPIENT_NOT_FOUND", "message": "We could not find a Timpbills account that can receive money with these details.", "details": null}, "request_id": "6616926c3ac84c11999edf2bd80156c1"}
```
**The same body comes back for your own number [P5-09]** and for any user who cannot receive (for example a Paystack-mode user). Do not try to tell these cases apart, and do not add your own "that's you" message. Show the server message.

Throttle: the server limits lookups (20 a minute, 100 a day, and 10 misses in an hour lock lookups for an hour) with 429 `LOOKUP_LIMIT`. **NOT verified live:** there is no third staging account to burn; this is unit tested. Show the server message and disable Continue.

## 2. Send: `POST /api/v1/transfers/p2p`
Request [P5-13] (headers: Bearer, `X-Pin-Token`, `Idempotency-Key`):
```json
{"recipient_ref": "PLACEHOLDER_RECIPIENT_REF", "amount": "100.00", "narration": "lunch money"}
```
Response 200 [P5-13]:
```json
{"success": true, "data": {"reference": "202612081537TMPT3c2eecPKTFD4GKEZ", "status": "success", "amount": "100.00", "recipient_name": "PLACEHOLDER_NAME_USER_2", "narration": "lunch money", "created_at": "2026-12-08T14:37:19.594803Z"}, "error": null, "request_id": "5b21525027e147c9a68bfd45af59b462"}
```
- `narration` is optional. Without it, the response carries `"narration": null` [P5-20]; the field is present but null.
- `amount` is a string with 2 decimals.
- **`status` can be `"pending"` with HTTP 200** when Anchor has not confirmed within the request. Treat 200 + `pending` as "on its way", not as success or failure (see State machines). **NOT verified live:** every staging send completed at once (outbox rows completed in under a second, [P5-80]). The pending path is unit tested.
- **Replay:** sending the same body with the same `Idempotency-Key` returns the same response and moves no money [P5-18]. One movement per send is confirmed in [P5-80].

### Send errors (exact bodies)
| Case | HTTP | `error` |
|---|---|---|
| same key, different body [P5-19] | 409 | `{"code": "IDEMPOTENCY_CONFLICT", "message": "Idempotency key reused with different request", "details": null}` |
| note over 100 characters [P5-21] | 422 | `{"code": "NARRATION_TOO_LONG", "message": "Keep your note to 100 characters or fewer.", "details": null}` |
| above the per transfer limit [P5-22] | 422 | `{"code": "TRANSFER_LIMIT_EXCEEDED", "message": "The most you can send at once is ₦100,000.", "details": {"limit": "per_transaction", "remaining": "100000.00"}}` |
| below ₦100 (was ₦50 when [P5-24] was captured; changed 2026-12-17, NOT verified live) | 422 | `{"code": "AMOUNT_TOO_LOW", "message": "The least you can send is ₦100.", "details": null}` |
| more than the balance [P5-25] | 402 | `{"code": "INSUFFICIENT_BALANCE", "message": "Wallet balance is not enough for this purchase", "details": null}` |
| expired `recipient_ref` (older than 10 minutes) | 400 | NOT verified live: the capture after expiry could not sign in again; unit tested. Treat it as "look the person up again" |
| daily limit | 422 | `TRANSFER_LIMIT_EXCEEDED` with `details.limit: "daily"` (from the backend code). **NOT verified live** (the test user's balance cannot reach the ₦200,000 tier 2 daily limit); unit tested |
| sender frozen / recipient frozen | (sender) / 422 (recipient) | `ACCOUNT_FROZEN` / `RECIPIENT_UNAVAILABLE` (codes and status from the backend code). **NOT verified live** (needs freezing a real test user); unit tested |
| Anchor declined the transfer | 422 | `{"code": "PAYMENT_DECLINED", "message": "This payment could not go through. No money left your account."}` (from the backend code). **NOT verified live** (the sandbox did not decline a valid send); unit tested. See the late completion trap below |
| payments paused | 503 | `PAYMENTS_UNAVAILABLE`, "Payments are paused for a moment. No money left your account. Please try again shortly." (from the backend code; the ops switch). **NOT verified live**; unit tested |
| a money move already in flight | 409 | `TX_IN_FLIGHT`. **NOT verified live** (needs a pending transfer); unit tested. Open the pending status page |

Notes:
- The limit is checked **before** the balance: an amount above ₦100,000 gets `TRANSFER_LIMIT_EXCEEDED` even with an empty wallet [P5-22].
- The 402 message says "purchase" [P5-25]. It is the shared wallet message; show it verbatim.
- Show every limit message verbatim. The server owns the copy and the amounts.

## 3. Transaction rows: `GET /api/v1/transactions/{reference}` and `GET /api/v1/transactions`
Sender's row [P5-14]:
```json
{"reference": "202612081537TMPT3c2eecPKTFD4GKEZ", "type": "p2p_sent", "status": "success", "amount": "100.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-08T14:37:19.594803Z", "meta": {"narration": "lunch money", "paid_from": "anchor", "recipient_name": "PLACEHOLDER_NAME_USER_2", "idempotency_key": "PLACEHOLDER_UUID_V4_A", "counterparty_reference": "202612081537TMPI27d241YR13VN8JQS"}}
```
Recipient's row [P5-15]:
```json
{"reference": "202612081537TMPI27d241YR13VN8JQS", "type": "p2p_received", "status": "success", "amount": "100.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-08T14:37:20.389073Z", "meta": {"notified": true, "narration": "lunch money", "sender_name": "PLACEHOLDER_NAME", "counterparty_reference": "202612081537TMPT3c2eecPKTFD4GKEZ"}}
```

### Field traps
- **The name lives in a different key on each side.** `p2p_sent` has `meta.recipient_name` (title it "Sent to {name}"). `p2p_received` has `meta.sender_name` (title it "Received from {name}"). Neither row has the other key.
- **The send response uses `recipient_name` at the top level of `data`** [P5-13], while the transaction row has it in `meta` [P5-14].
- **`meta.narration` is absent, not null, on rows without a note**, while the send response carries `"narration": null` [P5-20]. Read it as optional in both places.
- **`meta.request_id` appears only on rows that paid a request**, on both sides [P5-57], [P5-65]. Use it to link "Paid your request" in the detail page.
- `counterparty_reference` is the other party's row reference. Never show it as "your reference".
- `meta.paid_from: "anchor"` is only on the sender's row (show Method "Timpbills balance").
- `meta.idempotency_key` is on the sender's row. It is internal; do not show it.
- Money values are strings with 2 decimals.

## 4. Request money
### Create: `POST /api/v1/transfers/requests` (Bearer + `Idempotency-Key`)
Request and response 201 [P5-50]:
```json
{"recipient_ref": "PLACEHOLDER_RECIPIENT_REF", "amount": "200.00", "narration": "request 1"}
```
```json
{"success": true, "data": {"id": "2b95889f-898e-459d-a56a-48875d401c1e", "status": "pending", "amount": "200.00", "narration": "request 1", "other_party_name": "PLACEHOLDER_NAME_USER_2", "direction": "outgoing", "expires_at": "2026-12-15T14:38:24.007069Z", "created_at": "2026-12-08T14:38:24.049112Z"}, "error": null, "request_id": "..."}
```
A fourth open request to the same person, 429 [P5-53]:
```json
{"code": "REQUEST_LIMIT", "message": "You already have open requests with this person.", "details": null}
```
The daily cap of 20 requests answers with the same code. **NOT verified live** (needs 20 requests); unit tested.

### List: `GET /api/v1/transfers/requests?direction=incoming|outgoing[&status=...]`
Incoming for the payee [P5-54], one item:
```json
{"id": "db3ca745-f9bb-47cc-94dd-2df3e0327f17", "status": "pending", "amount": "200.00", "narration": "request 3", "other_party_name": "PLACEHOLDER_NAME", "direction": "incoming", "expires_at": "2026-12-15T14:38:26.330957Z", "created_at": "..."}
```
- **`other_party_name` is always the OTHER person.** For incoming it is the requester, for outgoing the payee.
- **The defaults differ by direction.** Incoming with no `status` returns **open (`pending`) requests only**: after paying, declining and cancelling, the payee's incoming list is `[]` [P5-61]. Outgoing with no `status` returns **every status**, newest first [P5-64]. To show a closed incoming request, ask for its status explicitly (`&status=paid` [P5-62], `declined`, `cancelled`, `expired`).
- `status` is one of `pending`, `paid`, `declined`, `cancelled`, `expired`. Show "Open" for `pending`.
- The list is a plain array in `data` (no `items` or `total`), unlike `/transactions`.

### Pay: `POST /api/v1/transfers/requests/{id}/pay` (Bearer + `X-Pin-Token` + `Idempotency-Key`, no body)
Response 200 [P5-56], the same shape as a send:
```json
{"success": true, "data": {"reference": "202612081538TMPT27d241NX8J74DX8E", "status": "success", "amount": "200.00", "recipient_name": "PLACEHOLDER_NAME", "narration": "request 1", "created_at": "2026-12-08T14:38:29.770963Z"}, "error": null, "request_id": "96f87558d46f4b89a6ba90c8de5ab338"}
```
- The amount and note come from the request; the payer cannot change them. The Pay screen is prefilled and not editable.
- Paying again, 409 [P5-58]: `{"code": "REQUEST_NOT_OPEN", "message": "This request is no longer open.", "details": null}`. Refresh the list.
- All the send errors in section 2 apply to Pay as well (limit, balance, in flight).

### Decline and cancel: `POST .../{id}/decline` (payee), `POST .../{id}/cancel` (requester), no body
Each returns the updated request [P5-59], [P5-60]:
```json
{"id": "5f433506-173a-4c9e-9174-9bb99ce4b03f", "status": "declined", "amount": "200.00", "narration": "request 2", "other_party_name": "PLACEHOLDER_NAME", "direction": "incoming", "expires_at": "2026-12-15T14:38:25.238045Z", "created_at": "2026-12-08T14:38:25.243293Z"}
```

Expired requests: paying or declining one returns 409 `REQUEST_NOT_OPEN`, and the list shows `status: "expired"`. **NOT verified live:** expiry takes 7 days and forcing it needs a staging SQL update not approved for this run; unit tested. A request to a payee who can no longer receive returns the lookup's 404 body. **NOT verified live:** no such payee on staging; unit tested.

## 5. Report a problem
- `POST /api/v1/transactions/{reference}/report`, for either party to a transfer.
- `POST /api/v1/transfers/requests/{id}/report`, for the payee of a request.

Request and response 201 [P5-70]:
```json
{"reason": "wrong_amount", "note": "typed the wrong amount"}
```
```json
{"success": true, "data": {"id": "710c17df-16ea-4d75-833a-45d701dc700c", "status": "open"}, "error": null, "request_id": "183a9360f6444da59f9fd288cc64b091"}
```
- `reason` is one of `wrong_person`, `wrong_amount`, `suspicious`, `other`. `note` is optional, up to 500 characters (`NOTE_TOO_LONG` above that).
- The recipient can report too [P5-71].
- A second open report by the same user on the same item, 409 [P5-72]: `{"code": "REPORT_ALREADY_OPEN", "message": "You have already reported this. We are looking into it.", "details": null}`.
- Balances do not change [P5-74], [P5-75].
- A user who is not a party gets 404. **NOT verified live:** there is no third staging account; unit tested.
- There is no PIN for a report. The rate limit is 5 reports an hour per user.

## State machines and polling
**Transfer (`p2p_sent` row):**

| State | What the FE shows |
|---|---|
| `pending` | "Sending". The money is on its way. Poll `GET /transactions/{reference}`. |
| `success` | Done. |
| `failed` | The money was never taken, or was returned. |

Poll `GET /transactions/{reference}` every 2 s for 10 s, then every 10 s up to 2 minutes, then stop and leave the row on "Sending" (the backend settles it within minutes and the next history load shows the result). **Never retry a pending send with a new key, and never tell the user it failed because of a timeout.** On a network timeout, retry with the **same** `Idempotency-Key`, which returns the current status.

**Request:**

| From | To | How |
|---|---|---|
| `pending` | `paid` | the payee pays |
| `pending` | `declined` | the payee declines |
| `pending` | `cancelled` | the requester cancels |
| `pending` | `expired` | 7 days pass |

Only `pending` has actions. The other four states show a status chip and no buttons.

## UX the FE must surface
- **Hide Send, Request money and Requests unless `provider == "anchor"`**, everywhere: tiles, routes, push deep links.
- **Never retry a pending send** and never claim failure on a timeout (see above).
- **A declined or failed send can still complete within 24 hours.** If Anchor reports a late success, the backend moves both balances, notifies both parties, and the `p2p_sent` row goes from `failed` to `success`. Never cache a failed transfer as final: reload the row on the detail page and in history. Avoid copy like "this will never go through". **NOT verified live:** it needs Anchor to complete a transfer after we closed it; unit tested against the fake client.
- **Show limit, balance and request messages verbatim.** They carry the amounts and the tier rules.
- **Recipient over their cap:** the money arrives but is held. The recipient cannot spend it until they upgrade. The recipient's `GET /wallet` and a bill purchase show the existing `WALLET_SPEND_LOCKED` message, which must be shown. **The sender is told nothing different:** their response is a normal success. **NOT verified live:** putting a test wallet near its cap needs a staging SQL change not approved for this run. The shape comes from the backend code and phase 4's spend lock.
- **"Report a problem" does not stop or return money.** The sheet must say so before Send, and the done message must not promise a refund.
- **Requests expire after 7 days.** Show `expires_at` as "Expires in N days".
- **The Pay screen for a request is prefilled and not editable.**
- Lookup misses are deliberately vague. Do not add "this is you" or "this user is on Paystack".

## Push and email
| Event | To | Channel |
|---|---|---|
| `p2p_sent` | sender | push + email [P5-82] |
| `p2p_received` | recipient | email in [P5-82]; push to a device that has a token |
| `money_request_received` | payee | push |
| `money_request_paid` | requester | push [P5-82] |
| `money_request_declined` | requester | push [P5-82] |

Test user 2 has never signed in on a phone, so it has no push token, and the recipient-side pushes (`p2p_received`, `money_request_received`) were not attempted. **NOT verified live:** these go to the device smoke.

Push routing: a `money_request_received` push opens Requests, Incoming. `money_request_declined` opens Requests, Outgoing. The others open the transaction by `reference`.

## Caveats
- **Staging only:** test user 2 is tier 1 but linked to an Anchor account through a staging script (its mirror was backfilled to the account's Anchor balance). It gets the tier 2-and-below P2P limits. In production every Anchor user goes through the normal BVN flow.
- Test user 1 carries a known phase 4 drift (a ₦500 sandbox probe gap). P2P moved Anchor and the mirror together, so the gap did not change [P5-81].
- No `book.transfer.*` webhook was ever received on staging. Transfers are settled by the backend sweep, and the FE never depends on a webhook.
- The 14:10 to 14:21 UTC reconcile failures in [P5-85] are an Anchor sandbox outage, not a P2P issue.

## Verification table
| Behaviour | Status |
|---|---|
| lookup by phone and by account number | verified live [P5-05], [P5-06] |
| the same 404 for unknown and own number | verified live [P5-07], [P5-09] |
| the same 404 for a Paystack user | NOT verified live: no Paystack-mode test user identified; unit tested |
| lookup throttle `LOOKUP_LIMIT` | NOT verified live: no third staging account; unit tested |
| send with and without a note | verified live [P5-13], [P5-20] |
| replay: one movement | verified live [P5-18], [P5-80] |
| idempotency conflict | verified live [P5-19] |
| note too long, below minimum, per transfer limit, insufficient balance | verified live [P5-21], [P5-24], [P5-22], [P5-25] |
| expired `recipient_ref` | NOT verified live (the re-sign-in for the capture failed); unit tested |
| daily limit | NOT verified live: balance too low to reach it; unit tested |
| pending / unknown outcome | NOT verified live: needs Anchor to time out; unit tested |
| `ACCOUNT_FROZEN`, `RECIPIENT_UNAVAILABLE` | NOT verified live: needs freezing a real test user; unit tested |
| Anchor's own `TRANSFER_LIMIT_EXCEEDED` | NOT verified live: sandbox limits are unset (Task 0); unit tested |
| `TX_IN_FLIGHT` | NOT verified live: needs a pending transfer; unit tested |
| `PAYMENT_DECLINED`, `PAYMENTS_UNAVAILABLE` | NOT verified live: the sandbox did not decline, and the switch was not flipped; unit tested |
| a late completion turns a failed send to success | NOT verified live: needs Anchor to complete after close; unit tested |
| transaction rows and meta on both sides | verified live [P5-14], [P5-15], [P5-57], [P5-65] |
| request create, limit, lists, pay, second pay, decline, cancel | verified live [P5-50] to [P5-65] |
| request expiry | NOT verified live: needs 7 days or an unapproved SQL update; unit tested |
| request daily cap of 20 | NOT verified live: needs 20 requests; unit tested |
| request to an unreachable payee | NOT verified live: no such payee; unit tested |
| reports by sender and recipient, second report 409, balances unchanged | verified live [P5-70] to [P5-75] |
| report by a third user (404) | NOT verified live: no third staging account; unit tested |
| `transfer_report_opened` ERROR alert | verified live [P5-84] |
| admin report list and resolve | NOT verified live: needs an admin session; unit tested |
| recipient over cap, spend lock | NOT verified live: needs an unapproved staging SQL change; unit tested |
| notifications to the sender and requester | verified live [P5-82] |
| notifications to the recipient by push | NOT verified live: test user 2 has no push token; device smoke |
| outbox rows complete, reconcile matched, no new drift | verified live [P5-80], [P5-81], [P5-85], [P5-86] |
| no `book.transfer.*` webhooks | verified live (read-only `webhook_events` look, 2026-12-08) |
