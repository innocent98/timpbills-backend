# SOP: Account limits (UI redesign gap 8)

> Status: PR `feature/ui-account-limits` to `develop`. One read-only route, no migration, no change to any money path. FE guide: `docs/fe-integration-guide-ui-account-limits.md` (captures in `docs/captures/ui-account-limits/`).

## What shipped
| Change | Purpose |
|---|---|
| `GET /account/limits` | The user's tier, per-transfer and daily limits, today's usage, wallet balance max, the next tier's numbers and requirements, and the full tiers table |
| `wallet_service.balance_cap_for(level)` | Public read of the tier balance cap (was only reachable through a private helper) |

## Why
The Account limits screen "needs numbers". Nothing exposed the per-transfer and daily limits or today's usage, and `GET /wallet` shows only `balance_cap`, which is a stored column refreshed on credit (it lags a tier upgrade).

## How
- **No second copy of any limit.** The response is built from `OutboundLimitService.limits_for_level` (settings-aware since `feature/tier-limits-2026-12`; it first read the `TIER_LIMITS` constants, so an approved admin change never reached the screen) and `OutboundLimitService.spent_today` (the same code the send paths call inside the money lock) and from the wallet tier caps. `daily_used` therefore equals what the next send is checked against, including betting funding; a test compares the two directly.
- **Balance max read from the tier, not the wallet row.** `Wallet.balance_cap` is rewritten only when a credit lands. Rejected: returning `GET /wallet`'s value, which can show the old tier right after an upgrade. Tier 3 returns `null`, not the 900-billion sentinel stored in the column.
- **The ledger's example numbers were proposals.** Values at ship time: tiers 0 to 2 sent up to 100000 each and 200000 a day, tier 3 up to 5000000 and 5000000; balance caps 50000 / 300000 / 500000 / none. **Replaced 2026-12-09** by Adebayo's tier table (tiers 0 and 1: 50000 / 50000 / 200000; tier 2: 100000 / 200000 / 500000; tier 3: 5000000 / 5000000 / none): see `docs/sop/2026-12-09-tier-limits.md`. Captures re-run then.
- **Requirements are display labels** (`Phone number`; `BVN`, `Selfie`; `NIN`, `Selfie`) mirroring `kyc_service` and `auth_service`; they are not codes. Static, one dict in `account_limits_service.py`.
- **`daily_resets_at`** is the next Africa/Lagos midnight as a UTC instant, from the same Lagos day the limit uses.
- New router `account_limits.py` rather than `account.py`, which is the public (unauthenticated) deletion router. Rate limit 30/minute per user. Same auth dependency as `GET /wallet`.

## What's involved
- New: `app/api/v1/endpoints/account_limits.py` (registered in `app/api/v1/api.py`), `app/services/account_limits_service.py`, `scripts/capture_ui_account_limits.py`, `docs/captures/ui-account-limits/`.
- Changed: `app/services/wallet_service.py` (`balance_cap_for`).
- Tests: `tests/api/test_account_limits.py` (11), `tests/api/limits_fixtures.py`.

## Verification
- Local: ruff on touched files; `tests/api/test_account_limits.py` passes. No migration.
- Live: `scripts/capture_ui_account_limits.py` against the real app (local uvicorn, scratch Postgres and Redis, fake Anchor): 401, tiers 0 to 3 for one user, usage 15000.00 checked by hand against the seed.
- Not live: betting funding in the total, another user's rows (tests only), a real BVN or NIN upgrade.

## Operate / roll back
Nothing to deploy beyond the code; no flag, no migration. Revert the PR to remove the route. If the tier tables change, this endpoint follows them with no edit; only the requirement labels are local.

## Follow-ups
- Per-tier requirement codes (not just labels) if the app wants to deep link each step.
- A lifetime or monthly limit if Anchor or the regulator adds one; none exists today.
