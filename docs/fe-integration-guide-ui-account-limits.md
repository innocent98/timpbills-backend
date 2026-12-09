# FE integration guide: account limits (UI redesign gap 8)

Backend PR: `feature/ui-account-limits`. Every body below is copied from `docs/captures/ui-account-limits/NN-*.json`, captured from the running app (local uvicorn, scratch Postgres + Redis, FAKE Anchor client) by `scripts/capture_ui_account_limits.py`. One seeded user was moved between tiers in the scratch DB between calls; the transactions were inserted straight into the DB; every response is real. Tokens and seeded identity are placeholders. This is a local capture, not staging. Anything not exercised live is marked **NOT LIVE**.

Paths are under `/api/v1`. Envelope `{ "success", "data", "error", "request_id" }`. Auth: bearer access token. No PIN token. No build gate (`426`).

## What it is, in the app's terms
The **Account limits** screen (tier page): the user's tier, the most they can send at once and per day, how much of today's allowance is used, the most their wallet can hold, and what unlocks the next tier. The Home tier pill keeps using `kyc_level` from `/auth/me`; this endpoint is for the numbers.

## GET /account/limits
**The numbers are the real enforced ones, not the proposal in the ledger.** The send endpoints enforce the same tables this endpoint reads, so what the screen shows is what a send will accept. Tiers 0, 1 and 2 have **the same** per-transfer and daily limits; what grows from tier to tier is the **wallet balance max**. Tier 3 raises the limits and has no balance max. Do not hard code any of these numbers.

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
  "request_id": "6b2e6ff99e23403e9d6522989314fe20"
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
    "single_transaction": "100000.00",
    "daily": "200000.00",
    "daily_used": "15000.00",
    "daily_remaining": "185000.00",
    "daily_resets_at": "2026-12-09T23:00:00Z",
    "wallet_balance_max": "300000.00",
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
        "single_transaction": "100000.00",
        "daily": "200000.00",
        "wallet_balance_max": "50000.00",
        "requirements": [],
        "current": false
      },
      {
        "tier": 1,
        "tier_name": "Tier 1",
        "single_transaction": "100000.00",
        "daily": "200000.00",
        "wallet_balance_max": "300000.00",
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
  "request_id": "36fe9ee7878543d28a0584f1a91e63a6"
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
* `03-limits-tier-0`: `tier` 0, `wallet_balance_max` `"50000.00"`, `next_tier.tier` 1 with `["Phone number"]`. `single_transaction` `"100000.00"`, `daily` `"200000.00"`.
* `04-limits-tier-2`: `tier` 2, `wallet_balance_max` `"500000.00"`, `next_tier.tier` 3 with `["NIN", "Selfie"]`. Same per-transfer and daily limits as tier 1.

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
        "single_transaction": "100000.00",
        "daily": "200000.00",
        "wallet_balance_max": "50000.00",
        "requirements": [],
        "current": false
      },
      {
        "tier": 1,
        "tier_name": "Tier 1",
        "single_transaction": "100000.00",
        "daily": "200000.00",
        "wallet_balance_max": "300000.00",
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
  "request_id": "aa4b672c0df5483f87ebbfab0ac84d51"
}
```

## Errors
Only the 401 above. There is no other expected error shape; a 5xx is the normal server error. The limit **errors a send returns** (`TRANSFER_LIMIT_EXCEEDED` with `details.limit` `per_transaction` or `daily`) are documented, with captures, in `docs/fe-integration-guide-anchor-p2p.md`; this endpoint lets the Send screen warn before the user hits them.

## UX consequences the FE must surface
* **Daily usage includes money still settling.** A transfer that is pending or processing counts against today. If it fails it stops counting on the next load, so "remaining" can go up. Say "remaining today", not "you have".
* **The day ends at midnight in Lagos**, whatever the phone's timezone says. Use `daily_resets_at` for any "resets at" text.
* **Tiers 0 to 2 send the same amounts.** Do not promise a higher send limit for upgrading to tier 2 or 3 without reading `next_tier`: from tier 1 to tier 2 only the wallet maximum rises (300000.00 to 500000.00). Tier 3 raises the limits.
* **The wallet maximum is a hard cap on what the wallet can hold.** Money that would take the balance over it can lock spending until the user upgrades or the balance is within the cap (see the wallet guide for the spend lock). Show `wallet_balance_max` near the balance on the limits screen, and `null` as "No limit".
* `wallet_balance_max` here is read from the tier, so it is right immediately after an upgrade. The `balance_cap` on `GET /wallet` is a stored value refreshed when a credit lands and can briefly show the old tier's figure; on the limits screen prefer this endpoint.
* Refresh on screen open and after a send; there is nothing to poll.

## Verification table
| Behaviour | Verified |
|---|---|
| Shape, numbers and types at tiers 0 to 3, `null` at tier 3, 401 | live (local, captures 01 to 05) |
| `daily_used` counts transfer and bank transfer (processing), skips failed, bills, money in, yesterday | live (capture 02, checked by hand against the seed: 12500 + 2500 = 15000) and automated tests |
| Lagos day boundary and `daily_resets_at` | automated tests (`tests/api/test_account_limits.py`); the live capture shows `2026-12-09T23:00:00Z` (midnight Lagos) |
| Numbers equal what a send enforces | automated test compares to `OutboundLimitService`; the send rejections are verified live in the P2P guide |
| Betting funding counted in `daily_used` | follows the shared counted types; **NOT LIVE** (no betting row in the seed) |
| Another user's transactions never counted | automated test only, **NOT LIVE** (one live user) |
| Upgrade changes the numbers with no re-login | live for the numbers (capture moved the same token across tiers); the real BVN or NIN upgrade is **NOT LIVE** here (needs the KYC provider) |
