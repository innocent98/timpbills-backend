# SOP: Tier limits of 2026-12-09

## What shipped
Adebayo's tier table now applies to sends and to wallet balance caps.
- The tier 0 to 2 limit settings are split into a tier 0-1 pair and a tier 2 pair, with a data migration.
- `/account/limits` now shows approved setting changes.
- Card funding's pre-check and `GET /wallet` read the live tier cap, not the stored column.

Branch `feature/tier-limits-2026-12`, PR to `develop` (number in the checklist). Migration `202612180005`.

## Why
Adebayo, 2026-12-09: "max daily trans for tier 0/1 should be 50k, and max account balance 200k. tier 2 should be 200k/500k, and tier 3 should be 5m/unlimited".

| Tier | Per transfer | Daily outbound | Max balance |
|---|---|---|---|
| 0 and 1 | 50,000 (was 100,000) | 50,000 (was 200,000) | 200,000 (t0 was 50,000, t1 was 300,000) |
| 2 | 100,000 (unchanged) | 200,000 (unchanged) | 500,000 (unchanged) |
| 3 | 5,000,000 (unchanged) | 5,000,000 (unchanged) | unlimited (unchanged) |

Per transfer for tiers 0 and 1 equals their daily limit, because one transfer can never be more than the day allows (the settings already enforce `per_tx <= daily`).

## How
- **Limits** (`app/services/outbound_limit_service.py`):
  - `TIER_LIMITS` holds the defaults above.
  - `TIER_KEYS` maps each tier to its setting pair.
  - New `limits_for_level(level)`; `limits_for(user)` calls it.
  - Unknown tiers fall back to the strictest pair.
- **Settings** (`app/services/app_setting_admin_service.py`): the `*_tier0_2` specs are replaced by `outbound_limit_per_{tx,day}_tier0_1` (default 50000.00 each) and `outbound_limit_per_{tx,day}_tier2` (100000.00 / 200000.00). The same ordering rule applies within each pair.
- **Migration `202612180005`** (data only, revises `202612180002`, #110; chain agreed with the lead (2026-12-09): `202612170001 -> 202612200001 (#122) -> 202612200002 (#128) -> 202612180003 (#118) -> 202612180004 (#124) -> 202612180001 (#109) -> 202612180002 (#110) -> 202612180005 (#130)`, merged in that order.):
  - A stored `*_tier0_2` row is renamed to `*_tier2`. Tier 2's values are the ones that stay, so an approved change keeps applying to tier 2.
  - Tiers 0 and 1 get no row, so they read the new defaults.
  - If a `*_tier2` row already exists, it wins and the old row is dropped.
  - Downgrade moves tier 2 back to the shared key and drops `*_tier0_1` rows.
  - No balance, wallet or approval row is touched.
- **Balance caps** (`app/services/wallet_service.py` `_KYC_CAPS`): t0 and t1 are 200000.00. New `live_cap_value(level)` is the tier cap in the column's shape (the unlimited sentinel for tier 3).
- **Stale stored caps.** `wallets.balance_cap` is rewritten only when a credit lands (`credit()` re-reads the tier on every credit). Every reader that used the stored column now uses the live cap:
  - **card funding pre-check** (`POST /wallet/fund`). This is the safety fix: a tier 1 wallet still storing 300k would have passed the pre-check, the user would have paid Paystack, and the `charge.success` credit (RAISE policy, live cap) would 422 and Paystack would retry while the money sat in the merchant balance;
  - **`GET /wallet` `balance_cap`**;
  - **admin user detail `wallet_cap`**.
- **No wallet row update needed.** No reader trusts the stored column any more, and the next credit rewrites it. Rejected: a migration rewriting every wallet's `balance_cap` (it touches every wallet row and would still lag the next tier change).
- **`/account/limits`** (`account_limits_service.py`) reads `limits_for_level` per tier. It used to read the `TIER_LIMITS` constants, so an approved admin change was enforced but never shown.

## Over-cap money (existing behaviour, kept and pinned by tests)
- **Money from a bank** (Anchor inbound, DVA, P2P received, refunds and reconcile sweeps) uses `OverCapPolicy.LOCK`. It is never refused: it lands in full, and the whole wallet is spend-locked (`spend_locked_reason=over_cap`) until a KYC upgrade covers the balance. `kyc_service` calls `clear_spend_lock_if_within_cap` after a pass.
- **Card funding** uses RAISE. It is refused before payment (`422 KYC_LIMIT_EXCEEDED`, now on the live cap); a `charge.success` over the cap still 422s, and Paystack retries.
- **Effect of the cut (independent Opus review, confirmed in code):** a tier 1 user already above 200k keeps the money and can spend normally until one of:
  - an incoming bank or P2P credit, a refund, or a reconcile sweep credit (all LOCK);
  - **their balance move from Paystack to Anchor completing:** `anchor_money_service._lift_migrating_lock` re-applies the over-cap lock when the balance is above the live cap, with no new money.

  Then **every outbound move is blocked**. The only thing that clears it is a KYC pass (`kyc_service` calls `clear_spend_lock_if_within_cap`); a locked user cannot spend down, so the whole balance stays frozen until they reach tier 2. No money is lost.

  **DECIDED (Adebayo, 2026-12-09, his word: "a"): keep this behaviour.** A tier 0 or 1 wallet over the 200k maximum stays spend-locked until a KYC upgrade to tier 2. No spend-down, no grandfathering. Options (b) (debits allowed until back within the cap) and (c) (old 300k cap for existing holders) were rejected.

  What the app receives (captured live, `docs/captures/ui-account-limits/08` to `10`):
  - `GET /wallet`: `"spend_locked": true, "spend_locked_reason": "over_cap"` (`"migrating"` is the separate move-in-progress state: 409 `BALANCE_MOVING`, clears by itself);
  - any money out (bills, P2P, bank transfer, betting): **423** `{"code": "WALLET_SPEND_LOCKED", "message": "Your wallet is on hold because your balance is above your KYC limit. Upgrade your KYC to spend from your wallet.", "details": null}`.

  **Required UX (FE guide, section "Over the wallet maximum"):** the app and support must tell the user **"upgrade to tier 2 to unlock"**, with an **Upgrade** action into the BVN step. It is never shown as a generic error. The lock appears from `GET /wallet` on load, so sends are disabled up front. The **Paystack-to-Anchor move trigger locks with no new money**, so the server message was made trigger-neutral (lead, 2026-12-09: it used to say "a recent transfer put your balance above"); the app still shows its own Upgrade state keyed on the code.

  The counts below size the cohort.
- **Checkouts open at deploy time:** a tier 1 card checkout started on the old 300k cap whose `charge.success` arrives after deploy, with balance plus amount above 200k, is refused (422) on every Paystack retry, and the paid money waits at Paystack. The window is small. After deploy, check the reconcile report for funding stuck on the KYC cap (`reconcile_tasks` defers these). An older gap, unchanged: two checkouts opened at once each pass the pre-check on their own.

## Existing users: counts only (nothing changed without the lead's word)
Run where the data is:

    poetry run python scripts/report_tier_cap_exposure.py

It prints counts only:
- `tier1_wallets`;
- `tier1_above_200k` and its bands (200k to 250k, 250k to 300k, above 300k);
- `tier1_already_spend_locked_over_cap`;
- `tier1_paystack_above_200k` (locked when their balance move completes);
- `tier0_above_200k` (expected 0);
- `old_setting_rows`;
- `old_setting_rows_below_50k`: if this is not 0, ops had set tiers 0 to 2 below 50k; the migration moves that value to tier 2 only, so tiers 0 and 1 would rise to 50k. Re-set `*_tier0_1` to the lower value through the approval flow right after deploy, or decide first;
- `pending_approvals_on_old_keys`: such a request can no longer be approved or rejected by anyone but its requester (both look up the removed key and answer 404 `SETTING_UNKNOWN`). It fails closed and expires; withdraw it before deploy where possible.

No names, ids or balances. It has not been run on staging or production: this machine has no access.

## What's involved
| Area | Path |
|---|---|
| Limits and setting keys | `app/services/outbound_limit_service.py`, `app/services/app_setting_admin_service.py` |
| Migration | `alembic/versions/202612180005_split_tier_limit_settings.py` |
| Caps | `app/services/wallet_service.py` (`_KYC_CAPS`, `live_cap_value`) |
| Live-cap readers | `app/api/v1/endpoints/wallet.py` (GET, fund pre-check), `app/services/admin_service.py` (user detail) |
| Limits screen | `app/services/account_limits_service.py` |
| Report | `scripts/report_tier_cap_exposure.py` |
| Tests | `tests/services/test_tier_limits_2026_12.py` (new); updated to the new numbers: settings, admin settings, approvals, wallet fund, account limits, outbound limits, caps, spend lock, DVA, Paystack, VTPass, refunds, referral and reconcile tests |
| Docs | `docs/fe-integration-guide-ui-account-limits.md` (captures re-run, 2 new), notes in the admin security, migration, money-in and bank-out guides, `docs/sop/2026-12-09-ui-account-limits.md`, `docs/sop/2026-12-08-anchor-phase5-p2p.md` |

## Verification
- TDD: new and updated tests red first, then green.
- Independent fresh-context Opus review of the money paths. No bug in the diff. It found the balance-move lock and the upgrade-only unlock (above), the deploy-time checkout window, and the old-key approval and low-value cases. All are documented here and counted by the report.
- 43 named test files that test caps, limits or over-cap credits (733 tests) pass. Never the full suite: CI runs it.
- Migration on a scratch Postgres 16: one head; with seeded `*_tier0_2` rows, upgrade moved them to `*_tier2`; downgrade moved them back and dropped a `*_tier0_1` row; re-upgrade gave the same state.
- Live captures (local uvicorn, scratch DB): the four tiers' numbers, a setting change shown without re-login, `GET /wallet` showing 200000.00 for a wallet storing 300000.00, and the over-cap lock (`GET /wallet` flag, a 423 on an airtime purchase, the tier 2 numbers). The lock captures ran on a throwaway local Postgres 17 (schema from the models) because Docker's disk was full.

## Operate / roll back
- Deploy runs the migration. No new env var.
- Roll back: revert the PR and `alembic downgrade 202612170001` (moves tier 2 settings back to the shared key). Wallet rows need nothing: the next credit rewrites `balance_cap`.

## Follow-ups
- Run `scripts/report_tier_cap_exposure.py` on staging and production before the prod release; the lead decides on any notice to tier 1 users above 200k.
- Over-cap tier 1 users: decided (a), see above. `WALLET_SPEND_LOCKED_MESSAGE` reworded trigger-neutral in this PR (`app/services/anchor_money_errors.py`, pinned by `tests/api/test_bills_spend_lock.py`).
- After deploy: check for card funding stuck on the KYC cap (checkouts opened before deploy).
- The mobile app must not hard-code the old figures (FE guide updated).
