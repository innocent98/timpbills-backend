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
| 08 | DB state per Anchor account (before the backfill): `active`, stamped `reconciled_at`, wallet provider `paystack`, balance 0.00, 0 blocking DVAs, 0 live drift rows |

## Not capturable today (and why)
- **A real NIP inbound** (credit, `anchor_nip` transaction, push): the sandbox "Simulate Transfer" button makes a book transfer from Master, with no inbound transfer and no `nip.inbound.*` event (sandbox captures 24 to 28). Adebayo is looking for an inbound simulation on the deposit account's own dashboard page, or asking Anchor support.
- **Today's ₦500 on the probe account ending 9098:** that account belongs to the Task 0 probe customer, not to any staging user, so the staging reconciler never looks at it and no drift can appear for it.
- **Drift path:** test user 1's wallet is now on `anchor` [09]. The drift needs a ₦500 dashboard Simulate Transfer into user 1's own account number (ending 9316), and the admin drift endpoints need an admin login.
