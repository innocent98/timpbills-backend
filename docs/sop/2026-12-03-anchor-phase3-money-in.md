# SOP: Anchor BaaS phase 3, money in and reconciliation (2026-12-03)

> Status: MERGED to `develop` and live on staging: PR #66 (`51a135c`, 2026-12-03 14:43 WAT, CD run 47120617850). Follow-ups merged: #67, #68 (`41d9cab`), #69 (`c95eb4f`). **Phase 3 CLOSED 2026-12-03:** device smoke (Task 11) passed on the staging APK. Production flag stays off until the live ₦10,000 inbound test and the #68 production gate (lead's call L7). FE guide: `docs/fe-integration-guide-anchor-money-in.md` (captures `docs/fe-integration-captures/anchor-phase3-staging/`).

## What shipped
Money sent by bank transfer to a user's Anchor NUBAN now credits their Timpbills wallet. The credit is exactly once, whichever path sees it first: the webhook, the 2-minute replay sweep or the 5-minute reconcile backstop. Every 5 minutes, each Anchor-provider wallet is compared with Anchor's balance. A difference is flagged on an admin drift list and is never auto-corrected. The user gets an `anchor_money_received` push and email. Admin can list drifts and acknowledge them. The app account endpoint carries `receiving_enabled`.
- **Spec:** `timp/docs/specs/2026-12-01-anchor-baas-design.md` (approach A: Anchor is the source of truth, `wallets.balance` mirrors it; 5.x money in, 12 live checks).
- **Plan:** `docs/superpowers/plans/2026-12-03-anchor-phase3-money-in.md` (lead's calls L1 to L14, approved as written).
- **Sandbox probes:** `timp/docs/research/anchor-sandbox-captures/2026-12-03-phase3/README.md`.
- **Ledger:** `timp/docs/ledgers/2026-12-03-anchor-phase3-money-in/progress.md` (every ruling, deferred minor and review round).
- **Mobile:** timpbills `main` `4a07ce4` (refresh on money in) and `5895c06` (incoming transfer receipt and receive copy).

## Why
Phase 2 gave users a real NUBAN, but money sent to it went nowhere in Timpbills. Phase 3 connects the money and adds the checks a mirror needs, so we notice when the mirror and Anchor disagree.

## How
| Decision | Why / alternative rejected |
|---|---|
| The webhook is a pointer: every credit is confirmed with `GET /inbound-transfers/{id}`, and only the fetched `status`, `amount` and account are used | A forged or replayed body cannot move money; body fields are never trusted |
| Sender IP allow-list `ANCHOR_WEBHOOK_ALLOWED_IPS` (default `18.133.55.102`), checked on the proxy-resolved client IP (IPv4-mapped IPv6 normalised) before the signature; an empty list refuses to start outside dev/test | Defence in depth on top of the signature (spec hardening item) |
| L1 idempotency key = Anchor inbound transfer id, enforced by two unique keys: `payments.provider_reference = "anchor:<id>"` and `wallet_credit_keys.key = "anchor_in:<id>"` | Event ids differ across redeliveries; the transfer id does not |
| L2: the handler stages the rows; the dispatcher commits them with `webhook_events.processed = true` in ONE commit. An unprocessed row is reprocessed on redelivery and by `replay_anchor_events` every 2 minutes (max 10 attempts, then ERROR) | No half-applied credit; `_ensure_wallet` is flush-only (Task 3 Opus C1: a mid-apply commit made a lost-credit path) |
| A unique-key collision is re-checked: the payment exists means `already_applied`, otherwise re-raise; a detected race raises `InboundRaceLost` and the caller rolls back | Task 3 Opus I2: swallowing every IntegrityError hid real faults |
| L8: credit the gross fetched `amount` (`Decimal(kobo) / 100`) | Sandbox has no levy; a live EMTL would show as drift until the live ₦10,000 test |
| Types: `InboundNIPTransfer` always; `SandboxFundingTransfer` only when `ANCHOR_BASE_URL` is exactly the sandbox host. Only `COMPLETED` credits; non-positive amounts are rejected | Probe README items 4 and 5 |
| L4/L5 reconcile every 5 minutes, up to 100 ACTIVE Anchor accounts (oldest `reconciled_at` first). Step 1, the backstop, runs for every active account whatever the wallet provider or balance gap: it reads the newest 20 inbound transfers and credits only `COMPLETED` ones older than 5 minutes, through the same apply path. Step 2, for `anchor` wallets only: compare `availableBalance` (kobo) with `wallet.balance * 100`. A paystack-provider wallet ends with outcome `backstop_only` and never gets a drift row. It never writes the balance | Final review I2: a user whose flip was blocked could receive money with no safety net. `/transactions` is stale in sandbox (probes 09 to 20); book transfers never appear as inbound (probe 13) |
| Drift row: `suspect` on first sight, `open` with an ERROR log `anchor_drift_open` when it persists, `cleared` when it resolves. A partial unique index allows one live row per wallet | One noisy blip must not page anyone |
| L6: `wallets.provider` flips `paystack -> anchor` at account activation only when the balance is 0 and the user has no Paystack DVA in `pending_identity`, `pending_assign` or `active` (`DVA_BLOCKING_STATUSES`). When no wallet exists, it is created on `anchor` | A pending DVA can still go live later and feed Paystack money into an Anchor mirror (security review, fix 5db87db) |
| L12: Master low-float alert (`anchor_master_low`, ERROR) checked in minute 0 to 4 of each hour, using the task's start clock and before the account loop. The threshold comes from app setting `anchor_master_float_alert_naira`, default ₦50,000 | Task 5 Opus I1: checked after a slow loop, the alert was lost every hour |
| A wallet on `anchor` cannot get a new Paystack DVA: `provision` returns 409 `WALLET_ON_ANCHOR`. A Paystack `assign.success` for such a wallet logs ERROR `dva_on_anchor_wallet` (ids only); money that lands is still credited. An anchor-wallet user calling `POST /wallet/virtual-account` gets the 409 even if an old DVA row exists. Paystack has no deactivate call, so ops removes stray DVAs by hand | Final review I1: Paystack credits into an Anchor mirror are permanent drift |
| L10 new event `anchor_money_received` (push + email); L11 transaction meta: `anchor_inbound_id`, channel `anchor_nip`, masked sender account (`****1234`) | No full sender account number is stored or sent |
| L14 `receiving_enabled` on `GET /api/v1/account/bank`: true when the Anchor account is active | The app shows the receive UI only then (L13); the flag-off body is unchanged `{"enabled": false}` |

## What's involved
| Area | Files |
|---|---|
| Schema | `alembic/versions/202612030001_anchor_money_in.py`, `app/db/models/anchor_balance_drift.py`, `wallet.py` (`provider`), `anchor_account.py` (`reconciled_at`), `webhook_event.py` (attempts), `_enums.py` |
| Anchor client | `app/integrations/anchor/client.py` (`get_inbound_transfer`, `list_inbound_transfers`; 412 "not found" maps to `None`), `fake.py` (`add_inbound`), `schemas.py` (`InboundTransfer`) |
| Money in | `app/services/anchor_inbound_service.py` (`AnchorInboundService.apply`, `dispatch_money_received`), `app/services/transaction_service.py` (`commit` param), `app/services/anchor_events.py` |
| Webhook | `app/api/v1/endpoints/webhooks.py` (allow-list, async dispatcher, single commit), `app/core/config.py` (`ANCHOR_WEBHOOK_ALLOWED_IPS`) |
| Jobs | `app/workers/tasks/anchor_tasks.py` (`replay_anchor_events` every 2 min, `reconcile_anchor_balances` every 5 min), `app/workers/celery_app.py` |
| Reconcile | `app/services/anchor_reconcile_service.py`, `app/services/anchor_account_service.py` (`flip_wallet_provider`), `scripts/backfill_wallet_provider.py` |
| Paystack DVA guard | `app/services/virtual_account_service.py` (`WalletOnAnchor`), `app/api/v1/endpoints/webhooks.py` (`assign.success`) |
| Admin | `GET /api/v1/admin/anchor/drifts`, `POST /api/v1/admin/anchor/drifts/{drift_id}/acknowledge` (admin + CSRF; unknown id is 404 `DRIFT_NOT_FOUND`), `app/services/admin_service.py` |
| Notification | `NotificationEvent.anchor_money_received`, templates `anchor_money_received.{html,txt}`, updated `anchor_account_opened` copy |

## Verification
- TDD per task with task-scoped spec and quality reviews. Opus reviews of Tasks 3, 4 and 5, then one Opus whole-branch review; every round is in the ledger.
- Local checks: `ruff check app tests` clean; `ruff format --check` clean on all 16 new files; only the touched test files run (CI runs the full suite); one Alembic head, and the migration round trip on a scratch Postgres (Task 1).
- Sandbox probes 01 to 23 against Anchor.
- **Not yet verified live:**
  - a real `nip.inbound.completed` payload (simulation needs a dashboard login; requested);
  - the allow-list on staging behind the proxy;
  - an inbound levy (live ₦10,000 test, spec 12);
  - the staging journey after merge.

- **Device smoke (Task 11), PASSED 2026-12-03 20:33 WAT** on staging APK `1.2.7+10-staging-4aae198` (mobile `main` `4aae198`), test user 1, Adebayo: "All passed". Checklist: `timp/docs/ledgers/2026-12-03-anchor-phase3-money-in/device-smoke-phase3.md`.

  | Step | What was checked | Result |
  |---|---|---|
  | A | ₦200 on Home, "Your Timpbills account" Fund page, history rows, receipt with no Session ID row | Pass |
  | B (go A) | App open on Home: push, balance to ₦300 by itself, new history row | Pass |
  | C (go B) | App in background: push, PIN or biometric before the balance shows ₦400, no error, no logout | Pass |
  | D | One "Money received" email per credit | Pass |

  Backend timings (one code-driven sandbox `/transaction-notification` of ₦100 per go, read-only DB checks):

  | Go | Payment (sandbox) | Sent (WAT) | Webhook arrived | Credit | Push + email |
  |---|---|---|---|---|---|
  | A | `17963261586500-anc_py` | 20:29:17 | 20:29:59 (about 41 s late) | ₦200 → ₦300 at 20:30:01 | 20:30:08 |
  | B | `17963263280211-anc_py` | 20:32:07 | 20:32:20 (about 12 s) | ₦300 → ₦400 at 20:32:21 | 20:32:21 / 20:32:22 |

  Each webhook was processed on its first attempt with one credit key. Once a webhook arrives, credit and notification follow within about 2 to 9 s.

## Operate / roll back
- Everything runs only while `ANCHOR_ENABLED` is on. Staging only; production stays off (L7).
- Before running the backfill, fix deferred Minor 4 (`_ensure_wallet` still creates a paystack wallet for an active account with no wallet).
- Before turning production on, dry-run the backfill, then apply it: `poetry run python scripts/backfill_wallet_provider.py` (prints counts only), then add `--apply`. It flips only zero-balance wallets of active Anchor users with no blocking DVA, and locks the rows.
- Watch the logs for:
  - `anchor_drift_open` (ERROR; check the admin drift list);
  - `anchor_master_low` (ERROR; top up the Master);
  - `replay_anchor_events: failed`;
  - `reconcile_anchor_balances: failed`;
  - `anchor_inbound_unmapped` (ERROR; money arrived at an account we cannot map);
  - `dva_on_anchor_wallet` (ERROR; deactivate the stray Paystack DVA by hand).
- A drift is never auto-fixed. Investigate it, correct it by an admin adjustment if needed, then acknowledge it.
- Roll back: turn the flag off first, then revert the PR. The migration downgrade drops the drift table and the new columns. Wallets already on `anchor` lose the column; check none hold Anchor-only money before you downgrade.

## Follow-ups
- **Gap found on staging 2026-12-03, FIXED by PR #68 (`41d9cab`):** an inbound bank transfer to a customer's account number (a VirtualNuban) arrives as an Anchor Payment, settles as an NIPTransaction, and emits only `transaction.created`, so #66 never credited it (only the drift flagged it). #68 credits it; verified live on staging (FE guide captures [S-16] to [S-23]). See `docs/sop/2026-12-03-anchor-inbound-payments.md`, including its production gate (Anchor to confirm a transfer is never both an inbound transfer and a Payment).
- Live 2026-12-03: Anchor's deliveries from `18.133.55.102` pass the allow-list behind the staging proxy; the reconciler raises a `suspect` drift.
- Deferred minors and rulings: see the ledger (also summarised in the PR body).
- **Anchor webhook latency varies:** 1 to 2 s earlier on 2026-12-03, then about 41 s (go A) and 12 s (go B) the same evening. The push therefore lands that long after the transfer. The 5-minute reconcile `/payments` backstop credits a Payment whose webhook never arrives. Watch it in production; raise it with Anchor if it grows.
- The open ₦500 book-transfer drift on test user 1 (drift `ecf375be`, diff 50000 kobo) is phase 4's: book transfers are not inbound money in phase 3.
- Phase 4: bills and refunds on book transfers, live ₦10,000 inbound test, then the production flag. (Device smoke for phase 3 is done; see Verification.)
- FE integration guide: `docs/fe-integration-guide-anchor-money-in.md`. Live on staging: account status, wallet mirror, DVA read, webhook allow-list refusal, reconciler runs. Also live now: `WALLET_ON_ANCHOR`, the drift raised and recomputed, and (after #68) the money-in credit with push and email. Still NOT verified live: the `nip.inbound.completed` path (the sandbox never produces it) and the admin drift API, which is captured SIMULATED through the local test client because staging has no admin account (`docs/fe-integration-captures/anchor-phase3-admin-simulated/`).
- The staging test-credentials file's user 1 `phone` line no longer matches the account's login phone; fix it outside the repo.
