# Anchor phase 7 captures against STAGING, 2026-12-09

The FE guide `docs/fe-integration-guide-anchor-migration.md` cites these files as `[P7-NN]`, where NN is the file number.

- **App:** staging (`https://staging-api.timpbills.com`), image `dbd9a5a` (PR #80 and PR #81 merged to `develop`, deployed by CD). `ANCHOR_ENABLED=true`, with the real Anchor sandbox behind it.
- **Settings:** `anchor_rollout = public` and `anchor_bank_out_enabled = true`, both already set before this pass. `min_app_build_ios` / `min_app_build_android` are `0` (the default). **No staging setting was changed in the first pass.** The min-build change and staff mode were not approved in that session. A follow-up run the same day, approved by Adebayo in session, changed two settings briefly and restored both:
  - `min_app_build_ios` / `min_app_build_android` = `11` from 08:57:50Z to 09:03:17Z (rows deleted again), captures 70 to 78;
  - `anchor_rollout = staff` with `anchor_staff_user_ids` = test user 2 only, from 09:04:26Z to 09:05:09Z (back to `public`, the staff row deleted), captures 80 to 93.
- **Headers:** every call sends the R1 headers `X-App-Version: 1.2.8+11` and `X-App-Platform: ios`. The exceptions are 07 and 08, which send none.
- **Users** (sign-in through the real `/auth/login` and `/auth/pin/verify`, approved by Adebayo in the session):
  - **Test user 3** (id `...143c`, tier 2) is the journey user. It was seeded on staging for this pass, with Adebayo's approval, as a Paystack-provider wallet with a DB-seeded ₦1,000, a fake Paystack DVA row and a passed BVN KYC record. It had no stored BVN and no Anchor account. That is the "existing verified user" the L5 activation is for.
  - **Test user 1** (tier 2, BVN stored, active since phase 2) is used only for 09 and 14.
  - **Test user 2** (tier 1, active) is used only for 10 and 15.
- **Method:**
  - A harness outside the repo (Python standard library) writes every request and response.
  - It replaces tokens, user ids, phones, emails, names, the BVN, address line 1, and every 10 or 11 digit run with placeholders. It refuses to write a file if any known secret survives.
  - Script outputs (60 to 63) are pasted verbatim, with the user id replaced.
- **Read-only DB evidence:** `psql` inside `BEGIN READ ONLY ... ROLLBACK` over SSH. Results are summarised in `sim-pass-2026-12-09.md`, with ids shortened and no personal data.

## What happened to test user 3, in order
1. Before activation: 01 to 08. The wallet is frozen, card top-up returns 410, and spending returns 403 `BVN_REQUIRED`.
2. Error paths: 11 to 15.
3. The R1 app on the simulator activated the account (sim step 2). Steps 16 to 18 were taken seconds later.
4. **The Anchor sandbox answered "BVN in use" three times.** The fixed sandbox BVN had been used by earlier probes. Each answer released the stored BVN, counted one re-entry, and left status `kyc_rejected` (19 to 25). After 3 re-entries the row is terminal: 409 `ACTIVATION_NEEDS_SUPPORT`.
5. With Adebayo's approval, the row's `l5_reentries` was reset to 0 and the KYC record's BVN tail was changed to match a fresh random sandbox BVN. **This is a staging-only data edit**, done to get past the shared sandbox BVN.
6. Retry in the app: activate returned 200. The account was `active` within 2 s, and the balance moved to Anchor at 07:32:20Z to 07:32:22Z (book transfer `migration`, ₦1,000) (30 to 32, 40). Then `migrate_wallets_to_anchor.py` ran as a dry run and then `--apply --user-id` (63): `already_done=1`, nothing written.
7. Bills after the move:
   - The app's ₦100 airtime on the seeded fake number failed at VTPass (code 016) and was refunded by an Anchor book transfer.
   - A ₦100 airtime on the VTPass sandbox success number then went through from the Anchor balance (33 to 35).

## Placeholders
| Placeholder | Stands for |
|---|---|
| `PLACEHOLDER_TOKEN` | access, refresh and PIN tokens |
| `PLACEHOLDER_USER_U1` / `_U2` / `_U3` | user ids |
| `PLACEHOLDER_PHONE`, `PLACEHOLDER_PHONE_U2`, `PLACEHOLDER_PHONE_U3` | phone numbers (the bill phone, user 2's, user 3's) |
| `PLACEHOLDER_BVN` | any BVN sent (right, wrong or malformed; the note says which) |
| `PLACEHOLDER_LINE1` | address line 1 |
| `PLACEHOLDER_NAME` | account names |
| `PLACEHOLDER_10_DIGITS` | account numbers and any other 10 digit run |
| `PLACEHOLDER_DOJAH_*`, `PLACEHOLDER_*_WIDGET_ID` | Dojah client ids in `/kyc/config` |

## Index
| # | What |
|---|---|
| 01 | `GET /wallet` before activation: `provider: "paystack"`, `frozen_until_bvn: true`, `card_funding_enabled: false`, `spend_locked: false` |
| 02 | `GET /account/bank` before: `status: "awaiting_bvn"` (no row yet), `activation_available: true`, `bvn_step_available: false` |
| 03 | `GET /kyc/config`: `anchor_enabled: true` |
| 04 | `POST /wallet/fund`: 410 `CARD_FUNDING_RETIRED` |
| 05 | `POST /bills/airtime` on the frozen wallet: 403 `BVN_REQUIRED` |
| 06 | `POST /transfers/p2p/lookup` on the frozen wallet: 403 `BVN_REQUIRED` |
| 07 | `GET /wallet` with no version headers: 200 (min build 0) |
| 08 | `POST /wallet/fund` with no version headers: 410, not 426 (min build 0) |
| 09 | user 1 `GET /account/bank`: active, `activation_available: false`, `bvn_step_available: false` |
| 10 | user 2 (tier 1) `GET /account/bank`: active, `bvn_step_available: true`, `activation_available: false` |
| 11 | activate with a malformed BVN: 422 `VALIDATION_ERROR`, value not echoed |
| 12 | activate with a BVN whose tail does not match the KYC record: 422 `BVN_MISMATCH` |
| 13 | activate with the right BVN, no gender or address: 422 `PROFILE_INCOMPLETE`, `details.fields: ["gender","address"]` |
| 14 | user 1 activate: 409 `ALREADY_ACTIVATED` |
| 15 | user 2 (tier 1) activate: 409 `BVN_STEP_REQUIRED` |
| 16 | the same BVN, gender and address again, seconds after the app's 200: 200 with the account body, `status: "awaiting_bvn"` |
| 17 | `GET /wallet` at that moment: still `frozen_until_bvn: true` (the BVN had been released) |
| 18 | airtime at that moment: 403 `BVN_REQUIRED` (409 `BALANCE_MOVING` NOT seen) |
| 19 | `GET /account/bank`: `status: "kyc_rejected"`, `message` set, `activation_available: true` |
| 20 | `GET /wallet` at `kyc_rejected`: still frozen |
| 21 | `GET /account/bank` at `l5_reentries = 2`: still `activation_available: true` |
| 22 | activate at `l5_reentries = 2`: 200, back to `awaiting_bvn` |
| 23 | `GET /wallet`: still frozen |
| 24 | `GET /account/bank` at `l5_reentries = 3`: `kyc_rejected`, `activation_available: false` |
| 25 | activate at `l5_reentries = 3`: 409 `ACTIVATION_NEEDS_SUPPORT` |
| 30 | `GET /account/bank` after the retry: `active`, Providus number, `receiving_enabled: true` |
| 31 | `GET /wallet` after the move: `provider: "anchor"`, `frozen_until_bvn: false`, `bank_transfers_enabled: true`, ₦1,000.00 |
| 32 | `GET /transactions`: empty; the hidden `migration` row is not listed |
| 33 | `POST /bills/airtime` ₦100 from the Anchor balance: 200 `status: "success"` |
| 34 | `GET /wallet`: ₦900.00; `balance_cap` is now `500000.00` (it was `300000.00` in 31) |
| 35 | `GET /transactions`: the airtime success, the earlier failed airtime and its refund; `meta.paid_from: "anchor"`; still no migration row |
| 40 | Anchor sandbox balances after the move: user 3's deposit account 100000 kobo; Master 95,710,800 down to 95,610,800 kobo |
| 60 | `migrate_wallets_to_anchor.py` dry run before activation: `eligible=0`, `skipped_not_active=4` |
| 61 | notices script dry runs: switch and frozen_reminder would reach 4 users. **NOT applied**: no user filter, and 3 of the 4 are not test accounts |
| 62 | `deactivate_paystack_dvas.py` dry run: 2 active DVAs. **NOT applied** |
| 63 | migrate dry run and `--apply --user-id <user 3>` after the move: `already_done=1`, nothing written |
| 70 | min build 11, no headers: `GET /wallet` 200 (not gated) |
| 71 | min build 11, no headers: `POST /bills/airtime` **426 `APP_UPDATE_REQUIRED`**, refused before any purchase |
| 72 | min build 11, `X-App-Version: 1.2.7+10`: airtime 426 |
| 73 | min build 11, no headers: `GET /account/bank` 426 |
| 74, 75 | min build 11, no headers: `/transactions` and `/auth/me` 200 (not gated) |
| 76 | min build 11, R1 header `1.2.8+11`: `/account/bank` 200 |
| 77 | min build 11, build 10: `/transfers/banks` 426 |
| 78 | after the min-build rows were deleted (and the 60 s cache ran out): no headers, `/account/bank` 200 |
| 80 to 82 | staff mode, user 3 (non-staff, **already has an active Anchor account**): wallet 200 with `bank_transfers_enabled: false`; `/account/bank` `{"enabled": false}`; KYC status 200 |
| 83 to 85 | staff mode, user 1 (non-staff, Anchor wallet): same as user 3 |
| 86 to 88 | staff mode, user 2 (staff): wallet `bank_transfers_enabled: true`; `/account/bank` active with the Providus number |
| 89 | staff mode, staff user 2 looks up non-staff user 3: 404 `RECIPIENT_NOT_FOUND` |
| 90 | staff mode, non-staff user 3 looks up user 2: **503 `PAYMENTS_UNAVAILABLE`** "Payments are paused for a moment..." |
| 91 | staff mode, non-staff user 3: `/transfers/banks` 503 `PAYMENTS_UNAVAILABLE` |
| 92, 93 | back in public mode: user 3 `/account/bank` and `/transfers/banks` 200 |
