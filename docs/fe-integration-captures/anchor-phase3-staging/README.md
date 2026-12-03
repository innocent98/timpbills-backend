# Anchor phase 3 captures against STAGING, 2026-12-03

Cited from `docs/fe-integration-guide-anchor-money-in.md` as `[S-NN]` (file number).

- **App:** staging (`https://staging-api.timpbills.com`), image `51a135c` (PR #66 merged to `develop` 14:43 WAT, CD run 47120617850), `ANCHOR_ENABLED=true`, real Anchor sandbox behind it.
- **User:** staging test user 1 from phase 2 (Anchor account `active`). Login is the real `/auth/login`. Its login phone was looked up in-process from the staging DB and never written out: the credentials file's `phone` line for user 1 no longer matches the account's login phone.
- **Method:** a harness outside the repo redacts tokens, phone, email, password, PIN and 10-digit numbers, and asserts no secret is left before writing each file. Everything here is a read, except [06], which is one unsigned POST from a developer machine that the allow-list must refuse.
- **Read-only DB and log evidence:** [07] and [08] were taken over SSH (`docker logs`, `psql` SELECT), with no ids or PII.

## Placeholders
`PLACEHOLDER_TOKEN` (tokens), `PLACEHOLDER_EMAIL_USER_1`, `PLACEHOLDER_10_DIGITS` (the NUBAN), `PLACEHOLDER_SANDBOX_SURNAME PLACEHOLDER_SANDBOX_FIRST_NAME` (the Dojah sandbox test identity's name, surname first, as returned). Request ids are real throwaways.

## Index
| # | What |
|---|---|
| 01 | login, user 1 |
| 02 | `GET /account/bank`: `active`, `receiving_enabled: true` |
| 03 | `GET /wallet`: the mirror, ₦0.00 |
| 04 | `GET /transactions?limit=5`: empty list (`items`, `total`) |
| 05 | `GET /wallet/virtual-account`: 404 `NO_VIRTUAL_ACCOUNT` |
| 06 | `POST /webhooks/anchor` from a non-Anchor address, unsigned: 403 `FORBIDDEN_SOURCE`. Afterwards the staging DB's newest Anchor webhook row was still 2026-12-03 00:24:44 UTC (nothing stored) |
| 07 | worker log: `reconcile_anchor_balances` at 14:00 UTC returned `{'failed': 0, 'backstop_only': 1}`; `replay_anchor_events` runs every 2 minutes and finds 0 |
| 09 | after the approved backfill (Adebayo: "Yes, switch it"; dry run touched exactly 1 wallet, test user 1, ₦0.00, no DVA; applied 2026-12-03 ~14:12 UTC): `POST /wallet/virtual-account` with fake all-zero values gives 409 `WALLET_ON_ANCHOR`, with no DVA row created. The harness masked the fake `0000000000` account number as `PLACEHOLDER_10_DIGITS` |
| 10 | `GET /wallet` after the move: same shape, ₦0.00 |
| 11 | DB drift rows: test user 1 `suspect`, Anchor 50,000 kobo vs mirror 0, pass 1 at 14:50:01 UTC (from a ₦500 dashboard book transfer at 14:47 UTC) |
| 12 | worker log: reconcile `matched` from 14:15 (after the backfill) to 14:45, then `drift_suspect` at 14:50 |
| 13 | verbatim `transaction.created` Anchor delivered at 14:50:31 UTC from `18.133.55.102` (allow-list passed, 200), after one API-key `POST /transaction-notification` of ₦100 into user 1's VirtualNuban (sandbox capture 29). Stored `processed=false`: #66 has no handler, so it was not credited |
| 14, 15 | pass 2 at 14:55:01 UTC: the same drift row went `open`, diff updated to 60,000 kobo (the ₦100 Payment settled in between), `passes: 2`, and the worker logged ERROR `anchor_drift_open user_id=<id> diff_kobo=60000` |
| 08 | DB state per Anchor account (before the backfill): `active`, stamped `reconciled_at`, wallet provider `paystack`, balance 0.00, 0 blocking DVAs, 0 live drift rows |

## Not capturable today (and why)
- **A credited inbound** (`anchor_nip` transaction, push): the sandbox CAN simulate an inbound bank transfer with our API key (`POST /transaction-notification`, sandbox capture 29). It arrives as a Payment announced by `transaction.created` [13], which #66 does not credit (backend gap, fix pending).
- **Today's ₦500 on the probe account ending 9098:** that account belongs to the Task 0 probe customer, not to any staging user, so the staging reconciler never looks at it and no drift can appear for it.
- **Admin drift API bodies:** skipped by Adebayo ("Skip admin capture").
