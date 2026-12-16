# Anchor phase 5 captures against STAGING, 2026-12-08

Cited from `docs/fe-integration-guide-anchor-p2p.md` as `[P5-NN]` (the file number).

- **App:** staging (`https://staging-api.timpbills.com`), image `641e32f` (PR #73 merged to `develop`; CD and the staging API E2E green). `ANCHOR_ENABLED=true`, with the real Anchor sandbox behind it.
- **Users:** staging test user 1 (tier 2, Anchor account `active`, wallet `anchor`, id `...856d`) and test user 2 (tier 1, id `...edcd`). User 2 was linked to sandbox probe B's existing Anchor account by the N11 staging script on Adebayo's yes. Its mirror was backfilled to probe B's Anchor balance, so it starts at ₦11,134.00 with no drift. That link is staging only (tier 1 user on an Anchor account, see the guide's caveats). Sign in used the real `/auth/login` and `/auth/pin/verify`, on Adebayo's own yes, for test users 1 and 2 only.
- **Method:**
  - A harness outside the repo (Python standard library) writes every request and response.
  - It replaces tokens, phones, emails, account numbers, names, the password and `recipient_ref` with placeholders.
  - It refuses to write a file if any known secret or personal value survives.
  - Idempotency keys are throwaway UUIDs, shown as `PLACEHOLDER_UUID_V4_A`, `_B`, and so on; the same letter means the same key.
- **Money moved (sandbox, test users only):**
  - user 1 to user 2: ₦100 with a note [13], then ₦100 with no note [20];
  - user 2 to user 1: ₦200, paying request 1 [56].

  Every other call moved nothing.
- **Read-only DB and log evidence:** `psql` inside `BEGIN READ ONLY ... ROLLBACK` over SSH, and `docker logs`. Ids are shortened, with no payloads or personal data.

## Placeholders
| Placeholder | Stands for |
|---|---|
| `PLACEHOLDER_TOKEN` | access, refresh and PIN tokens |
| `PLACEHOLDER_UUID_V4_A`, `_B`, ... | `Idempotency-Key` values |
| `PLACEHOLDER_RECIPIENT_REF` | the signed `recipient_ref` from lookup |
| `PLACEHOLDER_PHONE_USER_1`, `_USER_2` | test users' phones |
| `PLACEHOLDER_NUBAN_USER_1`, `_USER_2` | test users' account numbers |
| `PLACEHOLDER_NAME_USER_2` | test user 2's verified name |
| `PLACEHOLDER_NAME` | a personal name the harness had no mapping for. In these captures it is always test user 1's verified name |
| `PLACEHOLDER_10_DIGITS` | any other 10 digit run (this includes a run inside a hex `request_id`, which is harmless) |

## Index
| # | What |
|---|---|
| 01, 02 | `GET /wallet` for users 1 and 2: both `provider: "anchor"`, ₦200.00 and ₦11,134.00 |
| 03, 04 | `GET /account/bank` for users 1 and 2: `active` |
| 05 | lookup by phone: 200, `recipient_ref`, `name`, `expires_in: 600` |
| 06 | lookup by account number: 200, same shape |
| 07 | lookup of an unknown number: 404 `RECIPIENT_NOT_FOUND` |
| 09 | lookup of the caller's own number: the same 404 body as 07 |
| 13 | send ₦100 with the note "lunch money": 200 `status: "success"` |
| 14 | `GET /transactions/{ref}` for the sender: `p2p_sent`, `meta.recipient_name`, `meta.narration` |
| 15 | recipient's `GET /transactions`: `p2p_received`, `meta.sender_name`, `meta.narration` |
| 16, 17 | wallets after 13: ₦100.00 and ₦11,234.00 |
| 18 | replay of 13 with the same key and body: the same response, no second movement (see 80) |
| 19 | same key, different note: 409 `IDEMPOTENCY_CONFLICT` |
| 20 | send ₦100 by account number with no note: `narration: null` |
| 21 | 101 character note: 422 `NARRATION_TOO_LONG` |
| 22 | ₦4,999,999.00: 422 `TRANSFER_LIMIT_EXCEEDED`, `details.limit: "per_transaction"` (the limit is checked before the balance) |
| 23 | an expired `recipient_ref` (looked up more than 10 minutes earlier): 400 |
| 24 | ₦10: 422 `AMOUNT_TOO_LOW` |
| 25 | ₦1,000 with a ₦0 balance: 402 `INSUFFICIENT_BALANCE` |
| 50 to 52 | create three ₦200 requests from user 1 to user 2: 201 `pending`, `expires_at` 7 days out |
| 53 | a fourth open request to the same payee: 429 `REQUEST_LIMIT` |
| 54 | user 2's incoming list (default: open only) |
| 55 | user 1's outgoing list |
| 56 | user 2 pays request 1: 200 `success` |
| 57 | payer's `p2p_sent` carries `meta.request_id` |
| 58 | paying request 1 again: 409 `REQUEST_NOT_OPEN` |
| 59 | user 2 declines request 2 |
| 60 | user 1 cancels request 3 |
| 61 | user 2's incoming list after 56, 59 and 60: `[]` (default is open only) |
| 62 | user 2's incoming list with `status=paid` |
| 63 | user 1's outgoing list with `status=declined` |
| 64 | user 1's outgoing list with no status: every status, newest first |
| 65 | requester's `p2p_received` carries `meta.request_id` |
| 70 | report as sender (`wrong_amount`): 201 `open` |
| 71 | report as recipient (`suspicious`): 201 `open` |
| 72 | second open report on the same transfer: 409 `REPORT_ALREADY_OPEN` |
| 74, 75 | wallets after the reports: unchanged |
| 80 | DB: three `transfer` / `p2p` outbox rows, each `completed` on attempt 1 in under a second |
| 81 | DB: live drifts. The only one is test user 1's known phase 4 probe gap (diff 50,000 kobo, the same as before phase 5). P2P moved Anchor and the mirror together |
| 82 | DB: `notification_logs` for the sends, the request pay and the decline. Test user 2 has no push token (never signed in on a phone), so its pushes are not attempted |
| 83 | DB: the two open reports |
| 84 | api log: the ERROR line `transfer_report_opened` for each report (ids only) |
| 85 | worker log: reconcile passes, including `matched` after the link. The 14:10 to 14:21 failures are the Anchor sandbox outage (502/503) |
| 86 | DB: both active accounts reconciled at 14:35. User 2 has 0 live drifts |

Not captured (marked NOT verified live in the guide): lookup throttle and report by a third user (no third staging account), daily limit, recipient over cap, request expiry, request to an unreachable payee, admin list and resolve.

## Task 16 simulator pass

`sim-pass-2026-12-08.md`: text notes from the one-simulator pass against staging (no screenshots, which show phone and account numbers).
