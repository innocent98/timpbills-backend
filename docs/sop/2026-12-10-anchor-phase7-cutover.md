# SOP: Anchor BaaS phase 7, Paystack migration and production cut-over (2026-12-10)

> Status: **merged to `develop` and live on staging** (image `dbd9a5a`). PR A [#80](https://github.com/innocent98/timpbills-backend/pull/80) (Tasks 1 to 3) and PR B [#81](https://github.com/innocent98/timpbills-backend/pull/81) (Tasks 4 to 9) merged. Mobile R1 (Task 11) is on timpbills `main` at `64b295b`. Tasks 12 and 13 ran on staging on 2026-12-09: see Verification. Production is next (Tasks 14 to 17). Production stays exactly as today until the runbook says otherwise: `ANCHOR_ENABLED` is off in prod and every new switch fails closed.
>
> **Before PR A merges**, staging needs `anchor_rollout = public` (lead's L3). Without the row the gate fails closed to `staff`, and every staging user who is not on the staff list goes back to the Paystack experience.

## What shipped
Phase 7 moves every existing Paystack wallet to Anchor and gives a safe way to turn Anchor on in production in stages.
- **Rollout gate.** `anchor_enabled_for(db, user)` decides per user: the env flag, then the `anchor_rollout` setting (`off`, `staff` or `public`; fails closed to `staff`), then the `anchor_staff_user_ids` list. Every user-facing Anchor check uses it. Background work (webhooks, sweeps, the reconciler, outbox) keeps the global `ANCHOR_ENABLED` so money already at Anchor always settles.
- **Build number (2026-12-14).** 1.2.8 (11) is used by the iOS launch hotfix cut from the 1.2.7 code, which has no update screen and sends no version header. The first Anchor release from `main` is 1.2.9 (12), and the minimum to set is 12.
- **Minimum app version.** Money routes need `X-App-Version` / `X-App-Platform` and a build at or above `min_app_build_ios` / `min_app_build_android`. Below it: 426 `APP_UPDATE_REQUIRED` "Please update Timpbills to continue." Minimums of 0 (or absent) let everyone through.
- **Activation for existing verified users (L5).** `POST /api/v1/account/bank/activate`: a tier 2 or 3 user with no stored BVN types it again; the last 2 digits and the birth date we hold must match, then Anchor checks it. Attempt cap, throttle, and a terminal path to support.
- **Balance migration.** `WalletMigrationService.migrate` moves a user's balance by one book transfer Master to user, flips the wallet to `anchor`, and finishes only when Anchor confirms. Run by the batch script, and automatically when an account turns active (L10).
- **Late DVA credits forwarded (L11).** Money sent to an old Paystack account number after the move is forwarded through Master to the user's Anchor account.
- **Public switch effects.** In `public` mode: card top-up returns 410 `CARD_FUNDING_RETIRED`; a Paystack wallet with money but no BVN is frozen (`frozen_until_bvn`, spends return 403 `BVN_REQUIRED`); a migrating wallet returns 409 `BALANCE_MOVING`.
- **Ops tools.** Migration, notices and DVA deactivation scripts; `GET /api/v1/admin/anchor/migrations`; a daily `anchor_migration_summary`.
- **Postgres concurrency tests** (`tests/pg/`, marker `pg`), run on CI's Postgres.

## Why
Paystack wallets hold customer money under Timpbills' name, which is the licence exposure the Anchor move removes. Phases 1 to 6 built Anchor accounts and every money path on them, but only for new users on staging. Phase 7 moves the existing customers and their balances, retires card top-up and the old DVA numbers, and gives a staged, reversible switch-on for production.

## How
Owner decisions (Adebayo, plan approved 2026-12-08 22:39 WAT, "Approve with defaults"):
| # | Decision |
|---|---|
| N1 | Old Paystack numbers keep working for **30 days**; credits are forwarded; reminder 7 days before; turned off on the last day |
| N2 | Staff list: Adebayo plus one other trusted person with their own BVN |
| N3 | Live proof moves about ₦20,500, nearly all returned |
| N4 | Master holds every balance being moved plus **₦100,000 spare**; alert below ₦50,000 |
| N5 | One read-only production census (totals only; done in Task 0) |
| N6 | Existing verified users: last 2 BVN digits + stored birth date + Anchor's own check; no new selfie, no Dojah call |
| N7 | Money with no BVN stays frozen; support pays it to the user's own bank on request (ops script, follow-up) |
| N8 | Notices: switch, moved, DVA reminder; monthly to frozen balances only (R2-p7) |
| N9 | Switch date only after every Task 16 gate is green; a weekday morning, not Friday |
| N10 | Old builds: money screens only are blocked |
| N11 | Paystack account kept 90 days after the window |
| N12 | Adebayo's Anchor asks: ₦5M customer limit, live keys, tier 2 balance cap answer |

Lead ruling (2026-12-08 ~23:16): migrate only when the live Anchor balance equals the applied credits minus the deductions phases 3 and 6 already model; cap retries, and past the cap park the user in a visible `needs_ops` state (ERROR log plus admin status). Never silently stuck, never paid twice. Pinned by tests.

Key behaviour (from the build and its reviews):
| Item | Shipped behaviour |
|---|---|
| Gate default | `rollout_mode` fails closed to `staff` on a missing or unknown value. Tests run with `public` via a conftest override; `test_source_default_is_staff_not_the_test_override` pins the source default |
| KYC start decides | The gate is read once when KYC starts; `_store_verified_id` does not re-check it, so a gate change mid-flow does not strand a user |
| Version header | `parse_build` accepts ASCII digits only; any unparseable header counts as build 0. Minimums cached 60 s per process |
| Migration amount | Mirror minus Anchor credits already applied. Migrates only when Anchor's live balance equals what we expect; otherwise `anchor_migration_balance_mismatch` and a retry |
| Migration states | `staged` → `completed`; `retrying` with `attempts`; at **12** failed attempts `needs_ops` (ERROR `anchor_migration_needs_ops`). A user with open Paystack work (pending bill, card or DVA funding) gets a `retrying` row with no money staged |
| Mirror | Never credited by the migration (the balance is already in the mirror). `TransactionType.migration` is hidden from history |
| Spend lock | Wallet is spend-locked with reason `migrating` while the book transfer is in flight. Spends return 409 `BALANCE_MOVING`; `over_cap` keeps 423. `GET /wallet` returns `spend_locked` and `spend_locked_reason` |
| Provider race | `WalletService.credit/debit(expected_provider=...)` re-checks the wallet provider under the row lock; a mismatch raises `WalletProviderChanged` on card, refund, reward and clawback paths |
| DVA forward | A late DVA credit creates a `processing` tx and a `dva_forward` book credit; the mirror is credited only on Anchor `COMPLETED` |
| L5 cap | BVN re-entry bounded to 2. A terminal non-identity rejection (or a refused phone update) releases the stored BVN, does not count as a re-entry, logs ERROR `anchor_l5_rejected_needs_ops`, and `activate` returns 409 `ACTIVATION_NEEDS_SUPPORT`; `GET /account/bank` shows `activation_available: false` |
| Notices | Claimed in `anchor_notice_sends` (unique user, kind, period) **before** sending, so reruns never duplicate |

Alternatives rejected: an Alembic data migration to move balances (money never moves inside a migration); crediting the mirror on migration completion (would double the balance); moving money back to Paystack on rollback (re-creates the licence exposure).

## What's involved
| Area | Files |
|---|---|
| Gate (PR A) | `app/services/anchor_rollout.py` (`rollout_mode`, `anchor_enabled_for`, `public_switch_on`), callers across `app/api/v1/endpoints/` and `app/services/kyc_service.py` |
| App version (PR A) | `app/services/app_version_gate.py`, `app/api/deps.py` (`require_supported_app`), applied on bills, gift cards, `/wallet/fund`, `/kyc/verify/start`, transfers and `/account/bank` |
| Activation (PR A + B) | `app/api/v1/endpoints/anchor_account.py`, `app/services/anchor_account_service.py` (`activate_existing`, `l5_needs_support`) |
| Schema (PR B) | `alembic/versions/202612100001_anchor_wallet_migration.py` (table `anchor_wallet_migrations`, enums, `bvn_source`, `l5_reentries`, `attempts`, `anchor_notice_sends`), `202612100002_anchor_migration_tx_type.py` |
| Migration | `app/services/wallet_migration_service.py`, `app/services/anchor_money_service.py` (`_finish_migration`, `forward_dva_credit`), `app/workers/tasks/anchor_tasks.py` (`migrate_wallet_to_anchor`), `scripts/migrate_wallets_to_anchor.py` |
| Public switch | `app/services/wallet_service.py`, `bill_service.py`, `refund_router.py`, referral files, `app/api/v1/endpoints/webhooks.py`, `app/workers/tasks/reconcile_tasks.py`, `app/services/anchor_money_errors.py` (`spend_locked_error`) |
| Ops | `scripts/send_anchor_notices.py`, `scripts/deactivate_paystack_dvas.py`, Paystack client `deactivate_dedicated_account`, `app/services/anchor_migration_report.py`, `GET /api/v1/admin/anchor/migrations` |
| Notifications | `app/services/notification_service.py` (`anchor_bvn_needed`, `anchor_account_moved`, `dva_retiring_reminder`, `frozen_balance_reminder`) |
| Tests | `tests/api/test_min_app_version.py`, `tests/services/test_anchor_rollout.py`, `tests/services/test_kyc_service_bvn_capture.py`, migration and activation tests, `tests/pg/` |
| Mobile R1 | timpbills `64b295b`: `AppVersionInterceptor`, update page, activation page, `MigrationBanner`, DTO fields, 1.2.8+11 |

## Verification
- Opus reviews: Task 1, Task 5, Task 6 with fixes, PR A whole diff, PR B whole diff (no blockers; four should-fixes folded into `99a3570`).
- Local: tests of touched files only (252 in the last fix round), `ruff check` clean. `tests/pg` 8 of 8 on 12 consecutive runs against a scratch Postgres (container removed).
- CI: PR A green on `378831b`; PR B CI on `99a3570` (see the ledger for the final result).
- Mobile: 119 tests in touched files, `flutter analyze` clean of new issues; activation and update pages eyeballed on the iOS simulator with fake data. Banners covered by widget tests only.
- **Staging, 2026-12-09 (Tasks 12 and 13).** Captures are in `docs/fe-integration-captures/anchor-phase7-staging/`, the FE guide is `docs/fe-integration-guide-anchor-migration.md`, and the simulator pass is `sim-pass-2026-12-09.md` in the captures folder. Verified live:
  - Public-mode wallet flags; 410 on card top-up; 403 `BVN_REQUIRED` on spend and P2P.
  - Every activate error except `BVN_IN_USE` and the attempt cap.
  - The L5 re-entry loop, through the sandbox "BVN in use", reaching the terminal `ACTIVATION_NEEDS_SUPPORT`.
  - After the retry: account `active` 2 s after the 200, and the auto-migration of ₦1,000 in 2 s. The book transfer, the mirror and the Anchor balance all match, and both emails were sent.
  - The migrate script is idempotent after the auto-move (`already_done=1`).
  - A bill paid from the moved balance, and a failed bill refunded through Anchor.
- **Task 12:** with min build 0 a header-less call passes. In a follow-up run (min build 11 for 5 min, then restored) the 426 was captured live. The old iOS build 1.2.7+10 renders it as "confirming your payment", not an update screen (sim pass finding h).
- **Staff mode** (43 s on staging, then restored): staff unchanged; non-staff users with an active Anchor account lose the account card and get 503 on P2P and bank sends (finding i).
- **Staging data edits (approved):** test user 3 was seeded. Later its `l5_reentries` was reset and its KYC BVN tail was changed, to get past the spent sandbox BVN.
- **NOT verified live:**
  - 409 `BALANCE_MOVING` / `spend_locked_reason: "migrating"`. The window was not observed: rejections release the BVN at once, and the successful move took 2 s.
  - Old-build 426 rendering on Android.
  - Staff mode in the R1 app.
  - DVA credit forwarding.
  - Notices `--apply` and DVA deactivation `--apply`: dry runs only, because neither script has a user filter.
  - The real Paystack DVA deactivation and its effect on senders.
  - Real Master funding by NIP, and live migration volume.

## Operate
Settings (`app_settings`, no deploy):
```sql
-- rollout: off | staff | public (missing or unknown = staff)
INSERT INTO app_settings (key, value) VALUES ('anchor_rollout', 'staff')
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
-- staff list: comma separated user UUIDs
INSERT INTO app_settings (key, value) VALUES ('anchor_staff_user_ids', '<uuid-1>,<uuid-2>')
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
-- minimum builds (0 = no minimum); takes up to 60 s per process
INSERT INTO app_settings (key, value) VALUES ('min_app_build_ios', '12'), ('min_app_build_android', '12')
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
-- Master must keep this much after a migration batch (default 5000000 kobo = ₦50,000)
INSERT INTO app_settings (key, value) VALUES ('anchor_migration_master_floor_kobo', '5000000')
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
-- last day old DVA numbers work; after it the daily report raises paystack_liability_nonzero
INSERT INTO app_settings (key, value) VALUES ('anchor_dva_window_end', 'YYYY-MM-DD')
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
```

Scripts (inside the api container, dry run by default, counts only, never ids or PII):
```bash
docker compose exec -T api python scripts/migrate_wallets_to_anchor.py
docker compose exec -T api python scripts/migrate_wallets_to_anchor.py --apply --batch 100 [--max-total-kobo N]
docker compose exec -T api python scripts/send_anchor_notices.py {switch|dva_reminder --window-end YYYY-MM-DD|frozen_reminder|moved_backfill} [--apply] [--user-id UUID]
docker compose exec -T api python scripts/deactivate_paystack_dvas.py [--apply --batch 50] [--user-id UUID]
```
`--user-id UUID` on both scripts limits the run to that one user (staging probes, a first live try); without it they cover everyone as before. See `docs/sop/2026-12-09-phase7-small-fixes.md`.
`--apply` on the migration script exits 2 unless Master covers the batch plus every staged migration plus the floor, and while `ANCHOR_ENABLED` is off. A Celery worker must be running (the outbox sends the book transfers).

Alerts and logs to watch:
| Event | Level | Meaning / action |
|---|---|---|
| `anchor_migration_stuck` | ERROR | A staged migration has not completed in time; check the outbox row and Master |
| `anchor_migration_needs_ops` | ERROR | 12 failed attempts; investigate, then reset (below) |
| `anchor_migration_balance_mismatch` | ERROR | Anchor's live balance differs from expected; retried, counts toward the cap |
| `anchor_migration_summary` | INFO daily | Counts by status, `active_unmigrated`, `active_unmigrated_oldest_hours` |
| `paystack_liability_nonzero` | ERROR | After `anchor_dva_window_end`: money still on Paystack wallets |
| `anchor_l5_rejected_needs_ops` | ERROR | Activation ended terminally; user sees "contact support" |
| `card_funding_on_anchor_wallet` | ERROR | A card payment landed on a moved wallet |

Reset a `needs_ops` user after fixing the cause (the next run or activation re-creates the row):
```sql
DELETE FROM anchor_wallet_migrations WHERE user_id = '<uuid>' AND status = 'needs_ops';
```
Admin view: `GET /api/v1/admin/anchor/migrations?status=needs_ops`.

Full cut-over order, watches and gates: `docs/deployment/anchor-cutover-runbook.md`.

## Roll back
| Stage | Roll back |
|---|---|
| Staff mode | Keep `staff` or set `off`; env flag off if needed. Public never saw anything |
| Public, no batch run | `anchor_rollout = staff`: card top-up and Paystack spending return for everyone; new Anchor signups stay on Anchor |
| Caution for both rows above | Users already on Anchor who are not on the staff list lose their account card and get 503 on P2P and bank sends under `staff` (verified on staging 2026-12-09, finding i). Add moved users to `anchor_staff_user_ids` first |
| Public, batches started | **Forward-fix only.** Stop batches; `anchor_money_out_enabled = false` stops Anchor spends without a deploy; `anchor_bank_out_enabled = false` for bank-out alone |
| Code | Revert the merges on develop then main; keep the migration and enum values (enum adds are irreversible); wait until no migration row is `staged` and no outbox row is `sending` |

## Follow-ups
- N7 ops payout script for frozen no-BVN balances needs a Master-sourced send core (not built).
- `off` mode does not stop account openings already queued.
- Paystack `DELETE /dedicated_account/{id}` is unverified: try one staging DVA first.
- Inbound Anchor stamp duty on ₦10,000 credits could push users into `needs_ops` through the balance check: confirm in the live proof (Task 15 step 2).
- Store builds unconfirmed; mobile R1 bumped to 1.2.8+11 on the assumption the stores hold 1.2.7+10 or lower. iOS "Update now" opens an App Store search until `--dart-define=APP_STORE_URL=...` is set.
- Pre-existing dependency CVEs in `poetry.lock` (starlette, python-multipart, python-jose, ecdsa, black), not from this phase.
- Tasks 14 to 17 (production readiness, live proof, public cut-over, window close and PR C / mobile R2). The live proof should cover what staging could not show: `BALANCE_MOVING` and a forwarded DVA credit.
- Notices and DVA deactivation scripts need a `--user-id` filter so they can be exercised on staging without reaching real users.
- Mobile findings from the 2026-12-09 sim pass:
  - the "Opening your account" card does not refresh after a rejection;
  - the retry banner and the "team will review" message show together;
  - "+ Fund" is shown on a frozen wallet;
  - the PROFILE_INCOMPLETE error stays after the fields are filled;
  - the failed airtime page says "Amount delivered".
- (h) Old store builds (1.2.7+10 and earlier) show a 426 as "confirming your payment, do not pay again" and never show an update screen. Before raising `min_app_build_*` in production, plan how to tell those users to update (store note, push, email).
- (i) Staff mode hides the account card of moved users who are not on the staff list, and P2P and bank sends return 503 for them. Matters for a rollback from `public` (see the rollback table). Also check whether `off` behaves the same.
