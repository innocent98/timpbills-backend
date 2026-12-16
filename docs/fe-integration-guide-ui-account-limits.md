# FE integration guide: account limits (UI redesign gap 8)

Backend PRs: `feature/ui-account-limits`, then `feature/tier-limits-2026-12` (tier table of 2026-12-09; captures re-run). Every body below is copied from `docs/captures/ui-account-limits/NN-*.json`, captured from the running app (local uvicorn, scratch Postgres + Redis, FAKE Anchor client) by `scripts/capture_ui_account_limits.py`. One seeded user was moved between tiers in the scratch DB between calls; the transactions were inserted straight into the DB; every response is real. Tokens and seeded identity are placeholders. This is a local capture, not staging. Captures 08 to 10 (2026-12-09, re-run after the message change) are **local-harness captures, not staging**: the same script against local uvicorn on a throwaway local Postgres 17 with the schema built from the models (Docker's disk was full), the tier 1 user pushed over the cap by a credit in that local DB only. No staging data was touched. Anything not exercised live is marked **NOT LIVE**.

Paths are under `/api/v1`. Envelope `{ "success", "data", "error", "request_id" }`. Auth: bearer access token. No PIN token. No build gate (`426`).

## What it is, in the app's terms
The **Account limits** screen (tier page): the user's tier, the most they can send at once and per day, how much of today's allowance is used, the most their wallet can hold, and what unlocks the next tier. The Home tier pill keeps using `kyc_level` from `/auth/me`; this endpoint is for the numbers.

## GET /account/limits
**The numbers are the real enforced ones.** The send endpoints enforce the same values this endpoint reads, **including any change an admin has approved in the limit settings** (capture `06`), so what the screen shows is what a send will accept. Do not hard code any of these numbers.

Today's values (tier table decided 2026-12-09, all live in captures 02 to 05):

| Tier | `single_transaction` | `daily` | `wallet_balance_max` |
|---|---|---|---|
| 0 | 50000.00 | 50000.00 | 200000.00 |
| 1 | 50000.00 | 50000.00 | 200000.00 |
| 2 | 100000.00 | 200000.00 | 500000.00 |
| 3 | 5000000.00 | 5000000.00 | `null` (no maximum) |

No token (capture `01-limits-no-token`, status 401):
Status 401
Body:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "UNAUTHORIZED",
    "message": "Missing credentials",
    "details": null
  },
  "request_id": "fbf23b4f30d94ca88183706ef135c4d4"
}
```

Tier 1 user with usage (capture `02-limits-tier-1`, status 200). Seeded: a 12500.00 transfer to a Timpbills user and a 2500.00 bank transfer still processing, today (Lagos), counted; a failed bank transfer, an airtime purchase, a funding credit and a 40000.00 transfer from yesterday (Lagos) are not:
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "currency": "NGN",
    "tier": 1,
    "tier_name": "Tier 1",
    "min_transaction": "50.00",
    "single_transaction": "50000.00",
    "daily": "50000.00",
    "daily_used": "15000.00",
    "daily_remaining": "35000.00",
    "daily_resets_at": "2026-12-09T23:00:00Z",
    "wallet_balance_max": "200000.00",
    "next_tier": {
      "tier": 2,
      "tier_name": "Tier 2",
      "single_transaction": "100000.00",
      "daily": "200000.00",
      "wallet_balance_max": "500000.00",
      "requirements": [
        "BVN",
        "Selfie"
      ]
    },
    "tiers": [
      {
        "tier": 0,
        "tier_name": "Tier 0",
        "single_transaction": "50000.00",
        "daily": "50000.00",
        "wallet_balance_max": "200000.00",
        "requirements": [],
        "current": false
      },
      {
        "tier": 1,
        "tier_name": "Tier 1",
        "single_transaction": "50000.00",
        "daily": "50000.00",
        "wallet_balance_max": "200000.00",
        "requirements": [
          "Phone number"
        ],
        "current": true
      },
      {
        "tier": 2,
        "tier_name": "Tier 2",
        "single_transaction": "100000.00",
        "daily": "200000.00",
        "wallet_balance_max": "500000.00",
        "requirements": [
          "BVN",
          "Selfie"
        ],
        "current": false
      },
      {
        "tier": 3,
        "tier_name": "Tier 3",
        "single_transaction": "5000000.00",
        "daily": "5000000.00",
        "wallet_balance_max": null,
        "requirements": [
          "NIN",
          "Selfie"
        ],
        "current": false
      }
    ]
  },
  "error": null,
  "request_id": "aee96400dcba4168a69c1c9bd0d7b57b"
}
```

### Fields
| Field | Meaning |
|---|---|
| `tier`, `tier_name` | integer 0 to 3 and `"Tier N"` (same integer as `kyc_level` on `/auth/me`) |
| `single_transaction` | the most one transfer can be (P2P, bank transfer, betting funding) |
| `daily` | the most that can leave per day, across P2P, bank transfers and betting funding |
| `daily_used` | counted so far today: those types, status pending, processing or success. Failed ones do not count. Bills, gift cards and money in never count |
| `daily_remaining` | `daily` minus `daily_used`, never below `0.00` |
| `daily_resets_at` | the end of the user's day: next **Africa/Lagos midnight**, as a UTC instant (`...Z`). Render it in local time or say "resets at midnight" |
| `min_transaction` | the smallest transfer, `"50.00"` |
| `wallet_balance_max` | the most the wallet can hold at this tier; **`null` at tier 3 (no maximum)**. The key is always present |
| `next_tier` | the next tier with its own `single_transaction`, `daily`, `wallet_balance_max` and `requirements`; **`null` at tier 3** (key present, null) |
| `tiers` | all four tiers in order, each with the same fields plus `current: true` on the user's tier, for the tiers table. `requirements` is what it takes to reach **that** tier from the one below (empty for tier 0) |
| `currency` | `"NGN"` |

All money fields are decimal **strings** with two places, never numbers.

### Requirements text
`requirements` are short labels to show as is: tier 1 `["Phone number"]`, tier 2 `["BVN", "Selfie"]`, tier 3 `["NIN", "Selfie"]`. They mirror the KYC flow (`/kyc`): BVN then NIN, each with the selfie liveness and face match step. They are display text, not codes; to start a step use the KYC endpoints, not this one.

### Other tiers (same user, same seed)
Differences only; the bodies are in the capture files.
* `03-limits-tier-0`: `tier` 0, `single_transaction` `"50000.00"`, `daily` `"50000.00"`, `wallet_balance_max` `"200000.00"`; `next_tier.tier` 1 with `["Phone number"]` and **the same three numbers** (tiers 0 and 1 are equal).
* `04-limits-tier-2`: `tier` 2, `single_transaction` `"100000.00"`, `daily` `"200000.00"`, `daily_remaining` `"185000.00"`, `wallet_balance_max` `"500000.00"`, `next_tier.tier` 3 with `["NIN", "Selfie"]`.

### After an admin changes a limit
Capture `06-limits-tier-1-after-setting-change`: the tier 0 and 1 daily limit was set to 80000.00 in the settings (as an approved change leaves it). Without a new login the same user sees `daily` `"80000.00"` and `daily_remaining` `"65000.00"`, and the tier 0 and tier 1 rows of `tiers` both show 80000.00. Tier 2 is untouched.

Tier 3 (capture `05-limits-tier-3`, status 200): `wallet_balance_max` is null, `next_tier` is null, the limits are the tier 3 ones:
Status 200
Body:
```json
{
  "success": true,
  "data": {
    "currency": "NGN",
    "tier": 3,
    "tier_name": "Tier 3",
    "min_transaction": "50.00",
    "single_transaction": "5000000.00",
    "daily": "5000000.00",
    "daily_used": "15000.00",
    "daily_remaining": "4985000.00",
    "daily_resets_at": "2026-12-09T23:00:00Z",
    "wallet_balance_max": null,
    "next_tier": null,
    "tiers": [
      {
        "tier": 0,
        "tier_name": "Tier 0",
        "single_transaction": "50000.00",
        "daily": "50000.00",
        "wallet_balance_max": "200000.00",
        "requirements": [],
        "current": false
      },
      {
        "tier": 1,
        "tier_name": "Tier 1",
        "single_transaction": "50000.00",
        "daily": "50000.00",
        "wallet_balance_max": "200000.00",
        "requirements": [
          "Phone number"
        ],
        "current": false
      },
      {
        "tier": 2,
        "tier_name": "Tier 2",
        "single_transaction": "100000.00",
        "daily": "200000.00",
        "wallet_balance_max": "500000.00",
        "requirements": [
          "BVN",
          "Selfie"
        ],
        "current": false
      },
      {
        "tier": 3,
        "tier_name": "Tier 3",
        "single_transaction": "5000000.00",
        "daily": "5000000.00",
        "wallet_balance_max": null,
        "requirements": [
          "NIN",
          "Selfie"
        ],
        "current": true
      }
    ]
  },
  "error": null,
  "request_id": "1cb8629908574e87a629bb876cec00a6"
}
```

## Over the wallet maximum: spending locked until tier 2 (DECIDED)

**Decision (Adebayo, 2026-12-09, "a"):** a tier 0 or 1 wallet whose balance is over the maximum is **spend-locked until the user upgrades to tier 2**. There is no spend-down and no grandfathering. Money is never lost: it stays in the wallet, visible, and unlocks the moment the upgrade passes.

### What locks the wallet
The balance going over the maximum through money the user did not send:
* a bank transfer in, or money from another Timpbills user;
* a refund of a failed purchase or transfer;
* **the move of their old balance to their new account (Paystack to Anchor). This can lock the wallet with no new money arriving**: a tier 1 user who held, say, 250000.00 under the old 300000.00 maximum is locked the moment the move completes. **UX note:** the user did nothing, so never phrase it as "a transfer put you over". Say their balance is above the tier 1 maximum.

Card top up never locks: it is refused before payment instead (`422 KYC_LIMIT_EXCEEDED`, wallet guide).

### How the app knows
1. **`GET /wallet`, on load (no failed send needed).** Capture `08-wallet-tier-1-over-cap-locked` (status 200; other wallet keys trimmed, values verbatim). Tier 1 at 190000.00, then a 20000.00 credit landed through the same call the bank-in, P2P and refund paths make:
```json
{
  "success": true,
  "data": {
    "balance": "210000.00",
    "balance_cap": "200000.00",
    "currency": "NGN",
    "provider": "anchor",
    "spend_locked": true,
    "spend_locked_reason": "over_cap"
  },
  "error": null,
  "request_id": "42b6e2374f3042c48529a1d82e902683"
}
```
`spend_locked: true` with `spend_locked_reason: "over_cap"` is the locked state. (`spend_locked_reason: "migrating"` is different: the balance move is still running. It answers `409 BALANCE_MOVING` and clears by itself; do not show the upgrade prompt for it.)

2. **Any money out while locked** (bills, airtime, P2P, bank transfer, betting funding) answers **423 `WALLET_SPEND_LOCKED`**. Capture `09-airtime-while-over-cap-locked` (status 423), an airtime purchase:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "WALLET_SPEND_LOCKED",
    "message": "Your wallet is on hold because your balance is above your KYC limit. Upgrade your KYC to spend from your wallet.",
    "details": null
  },
  "request_id": "78f4c29169714c1a8a2f7af1e822e2ed"
}
```
`details` is `null`; the code is the signal.

3. `GET /account/limits` for the same user (capture `10-limits-tier-1-while-locked`) shows `next_tier` 2 with `wallet_balance_max` `"500000.00"`: the numbers for the upgrade card.

### What the app and support must do
* **Never show this as a generic error** or a toast. On `spend_locked_reason == "over_cap"` (wallet load) or a `423 WALLET_SPEND_LOCKED` (any send), show a dedicated state: **"Upgrade to Tier 2 to unlock your wallet"**, with the balance, the Tier 1 maximum (`wallet_balance_max`) and an **Upgrade** button that opens the BVN step (`/kyc`).
* Use **your own copy** keyed on the code, with the Upgrade action. The server `message` is trigger-neutral (since 2026-12-09 it no longer says "a recent transfer"), so it is safe as a fallback line, but on its own it is not the required Upgrade state.
* Keep the balance visible and say the money is safe. Disable the send buttons up front while `spend_locked` is true, rather than letting the user fill a form and fail at the PIN.
* After the BVN upgrade passes, reload `GET /wallet`: the lock clears on the server at the upgrade (no app call needed).
* Support script: "Your money is safe. Your balance is above the Tier 1 maximum of 200,000 naira, so spending is paused. Upgrade to Tier 2 in the app (BVN and a selfie) and it unlocks straight away." Spending down is not possible while locked, by decision.

## Errors
Only the 401 above. There is no other expected error shape; a 5xx is the normal server error. The limit **errors a send returns** (`TRANSFER_LIMIT_EXCEEDED` with `details.limit` `per_transaction` or `daily`) are documented, with captures, in `docs/fe-integration-guide-anchor-p2p.md`; this endpoint lets the Send screen warn before the user hits them.

## UX consequences the FE must surface
* **Daily usage includes money still settling.** A transfer that is pending or processing counts against today. If it fails it stops counting on the next load, so "remaining" can go up. Say "remaining today", not "you have".
* **The day ends at midnight in Lagos**, whatever the phone's timezone says. Use `daily_resets_at` for any "resets at" text.
* **Tiers 0 and 1 are the same.** Going from tier 0 to tier 1 (phone number) raises nothing on this screen. Do not promise more for that step; compare `next_tier` with the current numbers and only show what actually rises. Tier 2 (BVN) raises all three; tier 3 (NIN) raises the limits and removes the maximum.
* **The wallet maximum is a hard cap on what the wallet can hold.** Money that would take the balance over it can lock spending until the user upgrades or the balance is within the cap (see the wallet guide for the spend lock). Show `wallet_balance_max` near the balance on the limits screen, and `null` as "No limit".
* `wallet_balance_max` here and `balance_cap` on `GET /wallet` are both read from the tier now, so both are right immediately after an upgrade or a cap change (capture `07`: a wallet whose stored cap was still the old 300000.00 shows `"balance_cap": "200000.00"`). Tier 3's `balance_cap` on `GET /wallet` is a very large number, not null; use this endpoint's `null` for "No limit".
* **Over the maximum means spending is locked until tier 2** (decided): see "Over the wallet maximum" above for what triggers it, the `GET /wallet` flag, the 423 and the required Upgrade state. Card funding that would go over is refused before payment with `KYC_LIMIT_EXCEEDED` (wallet guide).
* Refresh on screen open and after a send; there is nothing to poll.

## Verification table
| Behaviour | Verified |
|---|---|
| Shape, numbers and types at tiers 0 to 3, `null` at tier 3, 401 | live (local, captures 01 to 05) |
| `daily_used` counts transfer and bank transfer (processing), skips failed, bills, money in, yesterday | live (capture 02, checked by hand against the seed: 12500 + 2500 = 15000) and automated tests |
| Lagos day boundary and `daily_resets_at` | automated tests (`tests/api/test_account_limits.py`); the live capture shows `2026-12-09T23:00:00Z` (midnight Lagos) |
| Numbers equal what a send enforces | automated test compares to `OutboundLimitService`; the send rejections are verified live in the P2P guide (captured before the 2026-12 values; the shape is unchanged) |
| Tier table of 2026-12-09 at tiers 0 to 3 | live (local, captures 02 to 05) |
| An approved limit change shows without re-login | live (capture 06, setting row written in the scratch DB; the admin approval flow itself is live in the admin security guide) |
| `GET /wallet` `balance_cap` is the live tier cap, not the stored one | live (capture 07) |
| Over-cap lock: `GET /wallet` shows `spend_locked` / `over_cap`; a send answers 423 `WALLET_SPEND_LOCKED`; limits show tier 2 | live (captures 08 to 10). The credit that caused the lock was made through `WalletService.credit(..., OverCapPolicy.LOCK)` in the scratch DB, the same call the bank-in path makes; a real bank transfer in is **NOT LIVE** here (needs Anchor) |
| Lock from the Paystack-to-Anchor move with no new money | automated code path (`anchor_money_service._lift_migrating_lock`), **NOT LIVE** (needs a real balance move) |
| Card funding refused before payment over the cap | automated test (`tests/api/test_wallet_fund.py`), **NOT LIVE** here (needs Paystack) |
| Lock clears after the BVN upgrade | automated test (`test_upgrade_to_tier_2_clears_the_lock`), **NOT LIVE** (needs the KYC provider) |
| Betting funding counted in `daily_used` | follows the shared counted types; **NOT LIVE** (no betting row in the seed) |
| Another user's transactions never counted | automated test only, **NOT LIVE** (one live user) |
| Upgrade changes the numbers with no re-login | live for the numbers (capture moved the same token across tiers); the real BVN or NIN upgrade is **NOT LIVE** here (needs the KYC provider) |
