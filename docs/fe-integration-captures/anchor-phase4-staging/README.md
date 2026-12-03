# Anchor phase 4 captures against STAGING, 2026-12-03

Cited from `docs/fe-integration-guide-anchor-money-out.md` as `[P-NN]` (file number).

- **App:** staging (`https://staging-api.timpbills.com`), image `4bf8d4f` (PR #71 merged to `develop`; CD deployed at about 21:47 UTC). Migration head `202612040001`. `ANCHOR_ENABLED=true`, real Anchor sandbox and VTPass sandbox behind it.
- **User:** staging test user 1 (Anchor account `active`, wallet provider `anchor`). Login is the real `/auth/login`, followed by a real `/auth/pin/verify` for the money calls. Its login phone was looked up in-process from the staging DB and never written out.
- **Method:** a harness outside the repo (Python standard library only) redacts tokens, phone, email, password, PIN, 10-digit numbers and personal-name fields, and refuses to write a file if any secret is left. Idempotency keys were throwaway UUIDs, shown as `PLACEHOLDER_UUID_V4`. The recipient numbers `08011111111` (success) and `08022222222` (failure) are VTPass's public sandbox test numbers.
- **Writes:** three sandbox money movements on test user 1 only: one ₦100 airtime purchase, one ₦100 airtime purchase that VTPass's sandbox fails (refunded), and one ₦50,000 airtime attempt refused before any money moved. No other writes.
- **Read-only DB and log evidence:** `psql` inside `BEGIN READ ONLY ... ROLLBACK` over SSH, and `docker logs` of the worker. No payloads, no PII; ids shortened.

## Placeholders
`PLACEHOLDER_TOKEN` (access, refresh and PIN tokens), `PLACEHOLDER_UUID_V4` (Idempotency-Key), `PLACEHOLDER_PASSWORD`, `PLACEHOLDER_PIN`, `PLACEHOLDER_PHONE_USER_1`, `PLACEHOLDER_EMAIL_USER_1`, `PLACEHOLDER_10_DIGITS` (the NUBAN; also any 10-digit run inside a hex `request_id`), `PLACEHOLDER_NAME` (account and sender names).

## Index
| # | What |
|---|---|
| 01 | DB start state: migration head, wallet `anchor` ₦400.00, drift `ecf375be` `open` (Anchor 90,000, mirror 40,000, diff 50,000 kobo), 0 outbox rows |
| 02 | login, user 1 |
| 03 | `GET /wallet`: `provider: "anchor"`, `card_funding_enabled: false`, ₦400.00 |
| 04 | `GET /account/bank`: `active`, `receiving_enabled: true` |
| 05 | `POST /wallet/fund` ₦100: 409 `CARD_FUNDING_UNAVAILABLE` |
| 06 | `POST /bills/airtime` ₦100 to `08011111111`: 200 `success` |
| 07 | `GET /transactions/{ref}` for 06: `meta.paid_from: "anchor"` |
| 08 | `GET /wallet` after 06: ₦300.00 |
| 09 | DB for 06: tx `success`, payment provider `anchor` (reference `anchor_bk:...`), outbox debit `purchase` `completed` (reference `<tx ref lowercased>-d`, attempt 1, about 0.8 s from create to complete), one `anchor_bk:` credit key, wallet ₦300.00 |
| 10 | `POST /bills/airtime` ₦100 to `08022222222` (VTPass sandbox failure): 200 with `status: "failed"` |
| 11 | DB for 10: airtime `failed`, refund row `success` (created 21:49:50.027, updated 21:49:50.933), outbox: the purchase debit `completed` and the refund credit (`-c`) `completed` about 0.9 s after it was staged; notification logs `bill_success` and `bill_failure_refund`, each `push`/`fcm` and `email`/`resend` `sent` |
| 12 | `POST /bills/airtime` ₦50,000: 402 `INSUFFICIENT_BALANCE`. It still left a `failed` airtime row (see 15) with no outbox row and no `paid_from` |
| 13 | `GET /transactions/{ref}` for 10: `failed`, `paid_from: "anchor"` |
| 14 | `GET /transactions/{ref}` for the refund: `type: "refund"`, `meta.original_reference` |
| 15 | `GET /transactions?limit=6`: the 402 row, the refund, both airtime rows, two phase 3 `anchor_nip` funding rows |
| 16 | DB: Anchor `webhook_events` since the deploy: 0 rows; `book.transfer.*` ever stored on staging: 0 |
| 17 | worker log: `settle_anchor_book_transfers` every minute, `send_anchor_book_transfer` for the refund credit `completed` in 0.98 s, `reconcile_anchor_balances` `{'failed': 0, 'drift_open': 1}` |
| 18 | DB: drift `ecf375be` after the three book transfers: Anchor 80,000, mirror 30,000, diff still 50,000 kobo, `passes: 82` |
| 19 | `scripts/apply_anchor_book_transfer.py` DRY RUN on the ₦500 transfer: `REFUSED: source is not our Master account`, exit 2. Without `PYTHONPATH=/app` the script fails at import inside the container |
| 20 | `POST /bills/gift-cards/quote` (no purchase): the smallest NG card (USD 10, fixed) quotes ₦16,995.00 |

## Not captured (and why)
- **Gift card purchase on Sogo sandbox:** the cheapest card costs ₦16,995 and user 1's mirror is ₦300. Funding the user needs another sandbox inbound simulation, which this task did not have approval for. Only the quote (20) was captured.
- **`processing` refund state:** the refund credit completed within about 0.9 s, so the row was already `success` when read.
- **`book.transfer.*` webhooks:** staging has never received one for API transfers (16). The one-minute sweep settles everything today.
- **`PAYMENTS_UNAVAILABLE`, `ACCOUNT_FROZEN`, `PAYMENT_DECLINED`, `TX_IN_FLIGHT` (Anchor lock), rewards and clawbacks, stuck-credit alerts:** see the guide's verification table.
- **Reconcile `matched` for user 1:** impossible while the acknowledged ₦500 drift stands (Adebayo's "(a) Master only"); 18 shows the diff did not move.
