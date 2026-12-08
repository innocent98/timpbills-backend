# Anchor phase 6 captures against STAGING, 2026-12-08

Cited from `docs/fe-integration-guide-anchor-bank-out.md` as `[P6-NN]` (the file number).

- **App:** staging (`https://staging-api.timpbills.com`), image `ca625fa` (PR #78 merged to `develop`; CD deployed, `/health` 200). `ANCHOR_ENABLED=true`, with the real Anchor sandbox behind it.
- **Switch:** `anchor_bank_out_enabled = 'true'` inserted into `app_settings` on staging by SQL, 2026-12-08 ~21:00Z (plan Task 10 step 1, approved by Adebayo in the session). No other staging setting was changed; the fee and duty settings are at their defaults (3 free a day, ₦10, `anchor_deducts`).
- **Users:**
  - **Sender: test user 2** (tier 1, id `...edcd`, wallet `anchor`, Anchor deposit account = sandbox probe B, linked by the phase 5 staging script). Mirror ₦11,334.00, no open drift at the start. Chosen because it was funded; no new funding was needed.
  - **Test user 1** (tier 2, id `...856d`) is only the *recipient number* for the Timpbills-route resolve [04]. It carries the known phase 4 drift (Anchor ₦500 above a ₦0 mirror, open since 2026-12-03), untouched.
  - Sign-in used the real `/auth/login` and `/auth/pin/verify`, on Adebayo's own yes in the session, for test users 1 and 2 only. User 1's login phone came from the staging DB (read-only), because the stored one is stale.
- **Method:**
  - A harness outside the repo (Python standard library) writes every request and response.
  - It replaces tokens, phones, emails, account numbers, names, the password, refs and idempotency keys with placeholders, and refuses to write a file if any known secret or personal value survives.
  - The "other bank" account is GTBank `000013` with the made-up number `0123456789`. **The Anchor sandbox answers every name enquiry with a random name**, so each resolve returns a different `account_name`; all of them are `PLACEHOLDER_NAME` / `PLACEHOLDER_NAME_OTHER` here.
- **Money moved (sandbox, test user 2 only):** five NIP transfers to `0123456789` at GTBank: ₦100 with a note [13], ₦100 [22], ₦100 [23], ₦100 with the ₦10 fee [26], ₦10,000 with the ₦10 fee and ₦50 stamp duty [33]. Mirror ₦11,334.00 → ₦864.00. All five settled `successful` from real `nip.transfer.successful` webhooks in about 1.5 s [80].
- **Simulated (staging only, `scripts/simulate_nip_outcome.py`):** `reversed` on transfers 1 and 4 [83]. Mirror ₦864.00 → ₦1,074.00. `failed` on transfer 4 was **refused** as a state conflict (a `successful` row can only be reversed) [83].
- **Read-only DB evidence:** `psql` inside `BEGIN READ ONLY ... ROLLBACK` over SSH. Ids shortened; no payloads or personal data.

## Expected staging drift (L20), not acknowledged
Staging has no admin account, so nothing was acknowledged in the admin. After this run test user 2's mirror is **above** its Anchor balance by ₦160.00:
- the two simulated reversals refunded ₦100 + ₦100 + the ₦10 fee to the mirror while Anchor kept the payouts (₦210), and
- the ₦50 levy was taken from the mirror while the sandbox took no stamp duty (`anchor_deducts` mode, mirror ₦50 below).

The hourly reconciler will open a drift row for `...edcd` with `diff_kobo` of about -16000. That is this run, not a bug.

## Placeholders
| Placeholder | Stands for |
|---|---|
| `PLACEHOLDER_TOKEN` | access, refresh and PIN tokens |
| `PLACEHOLDER_UUID_V4_A`, `_B`, ... | `Idempotency-Key` values; the same letter means the same key |
| `PLACEHOLDER_BENEFICIARY_REF_A` | the signed `beneficiary_ref` from a bank resolve (the harness keeps the latest one under this name) |
| `PLACEHOLDER_REF` | any other `beneficiary_ref` |
| `PLACEHOLDER_RECIPIENT_REF` | the signed `recipient_ref` from a Timpbills-route resolve |
| `PLACEHOLDER_NUBAN_U1`, `_U2` | test users' Providus account numbers |
| `PLACEHOLDER_NUBAN_OTHER` | the made-up GTBank number `0123456789` |
| `PLACEHOLDER_NAME_U1` | test user 1's verified name |
| `PLACEHOLDER_NAME_OTHER`, `PLACEHOLDER_NAME` | the sandbox's random name-enquiry names |
| `PLACEHOLDER_10_DIGITS` | any other 10 digit run |

## Index
| # | What |
|---|---|
| 01 | `GET /wallet` before: `provider: "anchor"`, `bank_transfers_enabled: true`, ₦11,334.00 |
| 02 | `GET /transfers/banks`: 292 banks, `{code, name}` |
| 03 | resolve GTBank `0123456789`: 200 `route: "bank"`, `beneficiary_ref`, `account_name`, `bank_name`, `expires_in: 600` |
| 04 | resolve test user 1's Providus number: 200 `route: "timpbills"`, `recipient_ref`, `name` |
| 05 | resolve the caller's own number: 422 `CANNOT_SEND_TO_SELF` |
| 06 | resolve a 5 digit number: 422 `VALIDATION_ERROR` |
| 07 | resolve bank code `123456` (not in the list): 422 `BANK_NOT_SUPPORTED` (see the note in the file: `999999` IS in Anchor's list) |
| 08 | preview ₦100: fee `0.00`, `free_transfers_left_today: 3`, `daily_remaining: "199800.00"` (₦200 P2P earlier the same day) |
| 09 | preview ₦10: 422 `AMOUNT_TOO_LOW` |
| 10 | preview ₦4,999,999: 422 `TRANSFER_LIMIT_EXCEEDED`, `details.limit: "per_transaction"` |
| 11 | preview with a JSON number amount: 422 `VALIDATION_ERROR` "amount must be a string" |
| 12 | preview with a junk `beneficiary_ref`: 400 `BENEFICIARY_EXPIRED` |
| 13 | send ₦100 with the note "rent share": 200 `status: "processing"` |
| 14 | replay of 13 (same key, same body): the same response |
| 15 | same key, different `expected_fee`: 409 `IDEMPOTENCY_CONFLICT` |
| 16 | send without `X-Pin-Token`: 401 `PIN_TOKEN_REQUIRED` |
| 17 | send without `Idempotency-Key`: 400 `IDEMPOTENCY_KEY_REQUIRED` |
| 18 | 101 character note: 422 `NARRATION_TOO_LONG` |
| 19 | `GET /transactions/{ref}` of 13, 8 s later: `bank_transfer`, `success` |
| 20 | wallet after 13: ₦11,234.00 |
| 21 | replay of 13 after it settled: 200, now `status: "success"` |
| 22, 23 | sends 2 and 3 (₦100, free, no note): 200 `processing`, `narration: null` |
| 24 | preview of the 4th: fee `10.00`, `free_transfers_left_today: 0` |
| 25 | send the 4th with `expected_fee: "0.00"`: 409 `FEE_CHANGED`, `details` = the new preview |
| 26 | send the 4th with `expected_fee: "10.00"`: 200 `processing`, `fee: "10.00"`, `total: "110.00"` |
| 27 | `GET /transactions?limit=8`: the `transfer_fee` row with `meta.parent_reference` |
| 28 | detail of the 4th: `meta.fee`, `meta.fee_reference` |
| 29 | wallet after the 4th: ₦10,924.00 |
| 30, 31 | ₦10,894 (amount + fee fits, + ₦50 duty does not): preview and send both 402 `INSUFFICIENT_BALANCE` |
| 32 | preview ₦10,000: fee `10.00`, `stamp_duty: "50.00"`, `total: "10060.00"` |
| 33 | send ₦10,000 with the note "school fees": 200 `processing` |
| 34 | detail of 33: `meta.stamp_duty`, `meta.levy_reference`, `meta.fee_reference` |
| 35 | list: `levy` ₦50 and `transfer_fee` ₦10, both with `meta.parent_reference` = 33's reference |
| 36 | wallet after 33: ₦864.00 |
| 37 | 21st resolve inside a minute: 429 `LOOKUP_LIMIT` |
| 40 | wallet before the simulation: ₦864.00 |
| 41 | detail of 13 after simulated `reversed`: `status: "refunded"`, `meta.notified_reversed`, `meta.simulated` |
| 42 | detail of 26 after simulated `reversed`: `refunded` |
| 43 | list after the simulation: a `refund` ₦10 row with `meta.original_reference` = the fee row; the fee row itself stays `success` |
| 44 | wallet after the simulation: ₦1,074.00 (864 + 100 + 100 + 10) |
| 45 | same key as 13 but a newer `beneficiary_ref`: 409 `IDEMPOTENCY_CONFLICT` (a replay must resend the identical body) |
| 80 | DB: `anchor_nip_transfers` rows, `nip.transfer.*` webhook rows, `notification_logs`, open drift rows |
| 81, 82 | the real `nip.transfer.initiated` and `nip.transfer.successful` webhook payloads (pointer-only) |
| 83 | simulator output (`reversed` applied; `failed` on a successful row refused, exit 3) |
| 84 | DB after the simulation: rows `reversed`, `bank_transfer_reversed` emails sent |
