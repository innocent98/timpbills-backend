# SOP: Anchor BaaS phase 6, bank transfers out by NIP (2026-12-09)

> Status: merged to `develop` 2026-12-08 (PR #78, `ca625fa`) and live on staging, where `anchor_bank_out_enabled` is on since 2026-12-08. Production stays off: `ANCHOR_ENABLED` is off in prod, and the new switch `anchor_bank_out_enabled` defaults to OFF when the row is absent. Staging captures and the FE guide (Task 10): `docs/fe-integration-guide-anchor-bank-out.md`, captures `docs/fe-integration-captures/anchor-phase6-staging/`. Task 11 (iOS simulator pass) passed on staging 2026-12-08: `docs/fe-integration-captures/anchor-phase6-staging/sim-pass-2026-12-09.md`. The live proof (real ₦100 and ₦10,000 transfers) moved to phase 7 (lead amendment R2).

## What shipped
A user with an active Anchor account can send naira to any Nigerian bank account by NIP: pick a bank, type the account number, see the account name, enter the amount and an optional note, see a preview (fee, free transfers left today, stamp duty, total), approve with the money-ops PIN token, and get a status page.
- A typed number that is a Timpbills account (Providus `000023`) is routed as a **free book transfer** through the phase 5 P2P path, never NIP.
- First 3 bank transfers per user per day are free (Timpbills absorbs Anchor's ₦50 NIP fee, billed to Master). From the 4th, ₦10 each.
- ₦50 stamp duty on transfers of ₦10,000 and above, paid by the user, shown as its own `levy` row.
- One daily limit shared with P2P (only the principal counts).

Endpoints (`app/api/v1/endpoints/transfers.py`): `GET /api/v1/transfers/banks`, `POST /api/v1/transfers/bank/resolve`, `POST /api/v1/transfers/bank/preview`, `POST /api/v1/transfers/bank` (Idempotency-Key + X-Pin-Token). `GET /wallet` gains `bank_transfers_enabled`. Admin: `GET /api/v1/admin/anchor/nip-transfers?status=`. Ops script: `scripts/simulate_nip_outcome.py` (staging only).

Commits (`git log --oneline aeadecb..HEAD`, oldest first): `e73f9c9` schema; `d47ae7b` + `5990ff5` NIP client, banks, resolve, PII fixes; `b70bfb5` send core; `889c800` + fix round settle, webhooks, sweep, notifications; `741c30d` endpoints, wallet flag, admin, simulator; whole-branch review fixes (see the PR).

References: plan `docs/superpowers/plans/2026-12-09-anchor-phase6-bank-out.md`; sandbox probes `timp/docs/research/anchor-sandbox-captures/2026-12-09-phase6/README.md`; ledger `timp/docs/ledgers/2026-12-09-anchor-phase6-bank-out/progress.md` (rulings R1-p6 to R9-p6 and every review); phase 4 SOP `docs/sop/2026-12-04-anchor-phase4-money-out.md`; phase 5 SOP `docs/sop/2026-12-08-anchor-phase5-p2p.md`.

## Why
Phases 4 and 5 moved money to bills and to other Timpbills users. Users still could not pay out to a bank account, the most common money-out need. NIP through Anchor completes the wallet migration's money-out surface (spec section 5.6).

## How
Owner decisions (Adebayo, 2026-12-08, recommended defaults approved 19:35 WAT):
| # | Decision |
|---|---|
| N1 | Only bank transfers that went through or are on their way use a free slot. **Clarified 19:40 WAT: "its only applies to transfer to other banks, not Timpbills."** P2P sends and Timpbills numbers typed in "To bank" never use a slot. Failed or returned transfers give the slot back |
| N2 | "Today" resets at midnight Lagos time (same as the daily limit) |
| N3 | A stuck `processing` transfer is never cancelled by us: "taking longer" copy after 30 minutes, ops alert after 1 hour, ops contact Anchor after 24 hours |
| N4 | Stamp duty mode copies what Anchor really does; stays open until the first live ₦10,000 transfer (R3). Ships as `anchor_deducts` |
| N5 | No saved recipients; a "Recent" row from the user's last successful bank transfers (app) |
| N6 | Anchor `reason` = the user's note if any, otherwise "Timpbills transfer" |
| N7 | First live transfers: Adebayo, staff account to his own bank account, ₦100 then ₦10,000 (phase 7 live proof) |

Lead's calls L1 to L24 were accepted; the build changed or clarified these (plan amendment R5, ledger rulings):
| Item | Shipped behaviour |
|---|---|
| Sandbox (Task 0) | Sandbox NIP **completes within about 1 s** and Anchor **debits the amount at create** (no hold). Money model unchanged: our mirror debits the amount at `PENDING`. Real `nip.transfer.initiated/successful/failed` webhooks reach staging; the transfer id is in `relationships.transfer` |
| L5, L16 fee refund | The fee is a phase 4 book debit (user to Master) on its own `transfer_fee` tx. On failure it is refunded by a **separate `refund` transaction** (phase 4 refund pattern); the fee tx ends `failed`, not `refunded` |
| L9 resolve | Unknown bank code: 422 `BANK_NOT_SUPPORTED` "This bank is not supported." Malformed number: 422 `VALIDATION_ERROR` (no echo of the value). Sandbox name enquiry never fails, so `BANK_ACCOUNT_NOT_FOUND` is unit tested only |
| L15 mapping | `INVALID_ACCOUNT` gives **404** `BANK_ACCOUNT_NOT_FOUND`; `SYSTEM_UNAVAILABLE` (seen in sandbox) gives 422 `BANK_UNAVAILABLE`; an Anchor 4xx on create gives 422 `PAYMENT_DECLINED` |
| L13 unknown create | A `sending` row is failed only after the transfer is absent on at least 3 by-reference lookups and the row is older than 10 minutes; failed-from-absent rows are re-looked-up for 24 h and a late `PENDING`/`COMPLETED` is booked (ERROR `anchor_nip_completed_after_close`), never re-sent (R7-p6) |
| Orphan fee (R6-p6) | A crash between the fee and the NIP row leaves a `bank_transfer` tx `pending` with no NIP row: after 10 minutes the sweep fails it and refunds the fee (`anchor_nip_orphan_failed`) |
| NIP return credit (R5-p6) | A failed-after-pending or reversed transfer is returned by Anchor as a real credit. It is NEVER credited again as "money received": inbound paths ignore any credit tied to one of our NIP rows (transfer id, reference or NIBSS session id), INFO `anchor_nip_return_ignored`. The real return payload is **not verified** (sandbox cannot produce it): phase 7 live proof includes one |
| L23 failed copy | The refund figure counts only money that actually moved. When nothing was debited: "Your transfer of ₦{amount} to {account_name} did not go through. No money left your account." (R8-p6) |
| L18 sweep | `pending` rows re-verified at 2, 5, 10, 30 minutes then hourly, with checks forced at the 30 minute (slow flag) and 1 hour (stuck alert) marks |
| L20 simulator | A server script, not an HTTP route (R1) |
| Declined after a fee (R9-p6) | A declined send whose fee was taken (or whose fee outcome is still unknown) says "This transfer could not go through. Any fee taken will be returned to your balance." instead of "No money left your account" |
| Admin manual refund | `POST /admin/refunds/{ref}/trigger` refuses `bank_transfer`, `transfer_fee` and `levy` with 409 `SETTLED_BY_ANCHOR`: only Anchor's outcome refunds them (whole-branch review I1) |
| Admin tx detail | `meta.account_number` is masked to the last 4 digits |

## What's involved
| Area | Files |
|---|---|
| Schema | `alembic/versions/202612090001_anchor_bank_out.py`, `app/db/models/anchor_nip_transfer.py`, `app/db/models/anchor_counterparty.py`, `app/db/models/_enums.py` |
| Anchor client | `app/integrations/anchor/client.py` (`list_banks`, `verify_account`, `create_counterparty`, `create_nip_transfer`, `verify_transfer`), `fake.py`, `schemas.py`, `safe_send.py` (`send_nip_transfer_safely`) |
| Lookup | `app/services/bank_transfer_lookup_service.py` (bank list cache, resolve, `beneficiary_ref`), `app/services/bank_out_gate.py` |
| Money | `app/services/anchor_bank_transfer_service.py` (send, `settle_nip`, sweep, notify), `app/services/bank_transfer_fee_service.py`, `app/services/anchor_money_service.py` (`_debit_locked(purpose)`, `PURCHASE_LIKE`, in-flight guard, delegates), `app/services/outbound_limit_service.py` (`COUNTED_TYPES`) |
| Events, sweep, reconcile | `app/services/anchor_events.py`, `app/services/anchor_inbound_service.py` (return guard), `app/workers/tasks/anchor_tasks.py`, `app/workers/celery_app.py`, `app/services/anchor_reconcile_service.py` |
| API | `app/api/v1/endpoints/transfers.py`, `app/schemas/bank_transfers.py`, `app/api/v1/endpoints/wallet.py`, `app/api/v1/endpoints/admin.py`, `app/services/admin_service.py`, `app/services/transfer_report_service.py`, `app/services/p2p_errors.py` |
| Privacy | `app/middleware/error_handler.py` (`account_number`, `beneficiary_ref` and PII-carrying dict inputs never echoed), `app/core/sentry_setup.py` (verify-account URL number masked) |
| Notifications | `app/services/notification_service.py` + email templates (`bank_transfer_successful/failed/reversed`) |
| Ops | `scripts/simulate_nip_outcome.py` |

## Verification
- Every task TDD with the touched test files plus named neighbour files (phase 4 and 5 money, P2P, inbound, reconcile, book webhook, replay); CI runs the full suite.
- Opus reviews on Tasks 3, 4, 5 and the whole branch; a security scan on Task 4; all findings fixed or recorded in the ledger.
- Alembic: one head, upgrade, downgrade, upgrade on a scratch Postgres 16.
- Verified live on staging (Task 10, 2026-12-08): five NIP sends settled by real `nip.transfer.successful` webhooks in about 1.5 s, free/₦10/duty previews, `FEE_CHANGED`, 402 with duty, replays, throttle, simulated `reversed` with the fee refund row, emails. See the guide's verification table.
- Verified on the iOS simulator (Task 11, 2026-12-08, test user 2): options sheet with the switch on and off, bank search and name enquiry, a Timpbills number routed to free P2P, free sends with the counter line, the 4th send with the ₦10 fee and its "Transfer fee" row, double tap sends once, low balance (inline, and fee-inclusive from the server preview), detail rows, a filed report, and a simulated `reversed` refunding amount + fee with the `bank_transfer_reversed` email. Notes: `docs/fe-integration-captures/anchor-phase6-staging/sim-pass-2026-12-09.md`.
- Not yet verified live: the ₦10,000 duty flow and the pending "Transfer on its way" state in the app; failed after accept and the levy refund (the sandbox completes at once; the simulator refuses `failed` on a completed row, by design); push on a device; real settlement timing, the return credit shape, Anchor's ₦50 fee source, stamp duty deduction, what the recipient's statement shows, name enquiry misses, per-account NIP limits (phase 7).

## Operate
Switches and settings (`app_settings`, no deploy):
```sql
-- turn bank-out on (staging) / off (any env); defaults OFF when absent
INSERT INTO app_settings (key, value) VALUES ('anchor_bank_out_enabled', 'true')
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
-- optional overrides (defaults shown)
-- anchor_bank_free_per_day = '3'; anchor_bank_fee_naira = '10'; anchor_nip_stamp_duty_mode = 'anchor_deducts' | 'none'
```
Bank-out also needs `ANCHOR_ENABLED` and `anchor_money_out_enabled`. Banks and resolve ignore `anchor_money_out_enabled` but honour `anchor_bank_out_enabled`.

Change `anchor_nip_stamp_duty_mode` only when no preview is likely open (rare ops change): a preview taken before the flip and sent after it charges or skips the ₦50 the user saw, because the send compares the fee only.

How a transfer moves: `sending` (create outcome unknown, blocks new sends from that user with 409 `TX_IN_FLIGHT`) -> `pending` (Anchor accepted and debited; mirror debited amount + levy; does NOT block new sends) -> `successful` / `failed` / `reversed` (only from Anchor: webhook, sweep or a create answered COMPLETED; one `settle_nip`). `successful -> reversed` is the only terminal-to-terminal move.

Alerts (Sentry ERROR logs):
| Log | Meaning | Action |
|---|---|---|
| `anchor_nip_stuck row=<id>` | `pending` over 1 hour | Check Anchor; contact Anchor after 24 h (N3). Never refund by hand while Anchor may still pay out |
| `anchor_nip_unmatched` | A `nip.transfer.*` for our account with no row | Investigate; no money moved |
| `anchor_nip_state_conflict` | Impossible transition or a fetched transfer that does not match the row | Investigate; no money moved |
| `anchor_nip_completed_after_close` | Anchor took a transfer we had failed as absent | Booked automatically; contact the user |
| `anchor_master_short_for_fees` | Master cannot pay Anchor's ₦50 | Fund Master (fee float) |
| `anchor_mirror_above_available` | Anchor said insufficient balance while our mirror allowed it | Reconcile the user |

The reconciler skips a user while a NIP row is young `sending` (no Anchor id) or `pending` under 1 hour. A transfer stuck pending under ₦10,000 shows NO drift (Anchor already debited), so the stuck alert is the only signal.

Staging simulator (staging only; refuses unless `ENVIRONMENT` is a sandbox env AND the Anchor host is the sandbox host):
```bash
# on staging with plain docker exec, set PYTHONPATH (else: No module named 'app'):
#   docker exec -i -e PYTHONPATH=/app timpbills-staging_api python scripts/simulate_nip_outcome.py <ref> reversed
docker compose exec -T api python scripts/simulate_nip_outcome.py <tx reference> reversed          # dry run
docker compose exec -T api python scripts/simulate_nip_outcome.py <tx reference> reversed --apply
```
Use it for `reversed` (and `failed` on a row still pending). Never run it in a local or dev environment pointed at a production database: its refusal checks only `ENVIRONMENT` and the Anchor host, not the database. The sandbox really completes NIP within a second, so a simulated `failed` or `reversed` leaves staging drift: the mirror sits above Anchor by amount + levy. Acknowledge those drift rows in admin.

## Roll back
- Stop bank-out without a deploy: `anchor_bank_out_enabled = false`. Preview and send return 503; the app hides "To bank" on the next `GET /wallet`. Settlement of `pending` rows continues (webhooks and sweep must keep running).
- Code rollback: wait until no NIP row is `sending` (ideally none `pending`). Keep the enum values and tables; never downgrade the migration while rows exist.

## Follow-ups
- Phase 7 live proof: ₦100 and ₦10,000 to Adebayo's bank (N7), Anchor fee source (Master), stamp duty mode (N4), statement text (N6), one failed-after-pending or reversed live transfer to confirm the return credit shape, Anchor per-account NIP limits.
- An inbound levy row for credits of ₦10,000 and above if live shows Anchor takes it.
- Moving the fee into the REVENUE account instead of Master.
- `send` compares the fee only; a stamp duty mode flip between preview and send is not caught.
- Admin manual refund of `p2p_sent` has the same stacking risk (phase 5); refuse it too.
- A reopened transfer that fails again: the `notified_failed` marker suppresses the second push, and the refund figure would count a fee already refunded (rare: needs a late completion then a reversal).
- One send chains up to three Anchor calls with GET retries (about 80 s each) and can outlast the 180 s money lock; row locks and the absent rule keep it safe. Tighten the timeouts.
- The simulator's test-only `sandbox_host` / `base_url` parameters (not reachable from the CLI): move to settings monkeypatching.
- Task 11 app findings: hardcoded "3 free / ₦10" fee copy (`p2p_confirm_sheet.dart:29`), counter line meaning, bank search aliases, "purchase" wording on the fee-inclusive balance error, two report buttons on the detail page, one slow detail load.
- CI advisory checks: `ruff format` would reformat four new files; mypy reports the usual Column typing pattern in `anchor_bank_transfer_service.py`.
