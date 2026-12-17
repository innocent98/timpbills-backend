# Runbook: Anchor production cut-over (phase 7)

> **DRAFT** (Task 10, 2026-12-10). Written before the staging pass. Task 13 (staging) and Task 15 (live proof) will correct it. Do not run any production step until the lead has reviewed this file after Task 13.
>
> Background, decisions and code: `docs/sop/2026-12-10-anchor-phase7-cutover.md`. Plan: `docs/superpowers/plans/2026-12-10-anchor-phase7-cutover.md` (Tasks 12 to 17).

Every step has a **Do**, a **Watch** and a **Tick** (date, time WAT, who). A step that surprises us stops the stage; write what happened in the ledger before going on.

Settings are changed with:
```sql
INSERT INTO app_settings (key, value) VALUES ('<key>', '<value>')
  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
```
Scripts run inside the api container (`docker compose exec -T api python scripts/<name>.py`), dry run first, and print counts only.

## Flag order (forward)
1. `anchor_rollout = staff` + `anchor_staff_user_ids` (before the env flag)
2. `ANCHOR_ENABLED=true` (env, Adebayo)
3. Live proof, with `anchor_bank_out_enabled = true` briefly
4. `min_app_build_ios` / `min_app_build_android` = R1 builds, **only after the update warning sequence (Stage 2b) has run**
5. `anchor_rollout = public`
6. Migration batches
7. `anchor_bank_out_enabled = true`
8. DVA deactivation at window end

## Stage 0: staging (Task 13)
- [ ] Before PR A merges: staging `anchor_rollout = public` (else staging users fall back to Paystack).
- [ ] Captures, FE guide, iOS simulator pass (six checks in the plan). Paystack DVA deactivate tried on one staging DVA.

## Stage 1: production readiness (Task 14), nothing user-visible
| # | Do | Watch | Tick |
|---|---|---|---|
| 1.1 | PR A, PR B merged to `develop`; develop to main merged on Adebayo's word; prod deployed | CD green, `/health` | done 2026-12-17 14:52 WAT (backend #216, main `cc341361`) |
| 1.2 | Prod settings **before** the env flag: `anchor_rollout = staff`, `anchor_staff_user_ids = <N2 ids>`, `anchor_bank_out_enabled = false`, `min_app_build_ios = 0`, `min_app_build_android = 0` | `SELECT key, value FROM app_settings WHERE key LIKE 'anchor_%' OR key LIKE 'min_app_build_%';` | done 2026-12-17: `anchor_rollout=staff`, one staff id; bank out and minimum builds left unset (both mean off) |
| 1.3 | Adebayo: live Anchor API key, live webhook secret, live `ANCHOR_BASE_URL`, `ANCHOR_ENABLED=true` in the prod env file; restart | No public user sees any change (`GET /account/bank` for a non-staff user is the Paystack shape) | done 2026-12-17 (live keys, live address, switch on) |
| 1.4 | Live webhook registered to the prod URL (AtLeastOnce) | First event: signature form and sender IP logged as matched | done 2026-12-17 14:54: dashboard Test accepted through Cloudflare; no real money event yet |
| 1.5 | Anchor: customer limit ₦5M (tier 3); tier 2 balance cap answer in writing (N12) | | |
| 1.6 | Master funded for the live proof (₦20,000); Master float alert set | Master balance | |

## Stage 2: live proof, staff only (Task 15)
Record time, balances before and after (app, Anchor, Master) and scrubbed payloads in `timp/docs/research/anchor-live-proof/`.
| # | Do | Watch | Tick |
|---|---|---|---|
| 2.1 | Both staff open Anchor accounts | KYC rejection shape if any | |
| 2.2 | ₦10,000 in from Adebayo's bank | Credited once, push, reconciler `matched`; **any inbound levy?** (if yes, the migration balance check needs it modelled before Stage 4) | |
| 2.3 | ₦100 airtime, then one bill forced to fail at the provider | Refund Master to user; mirror equals Anchor | |
| 2.4 | ₦100 P2P between staff | Both instant, `matched` | |
| 2.5 | `anchor_bank_out_enabled = true`; ₦100 to Adebayo's bank | Arrival time; ₦50 from Master or user; statement text | |
| 2.6 | ₦10,000 to the same bank; set `anchor_nip_stamp_duty_mode`; then `anchor_bank_out_enabled = false` | Duty taken when; `matched` | |
| 2.7 | Capture any NIP return | Return credit not double-counted | |
| 2.8 | `tests/pg` green on CI for the merged head | | |
| 2.9 | R1 live in **both** stores, with the release note below. Do **not** raise the minimums here: Stage 2b does that, after users have been warned | `app_build_adoption.py` starts to show R1 builds | |

Done when all nine are ticked and the drift list is empty.

## Stage 2b: warn old store builds before raising the minimum (finding h)
Store builds at or before 1.2.7+10 send no `X-App-Version` header. Once a minimum is set they get a 426 that their app shows as "We are confirming your payment... do not pay again" and then blocks retries offline. No server or new build can change that screen, so those users must hear it elsewhere **before** the minimum goes up. Plan and decision (Adebayo, 2026-12-09): store release note + push + email.

The server records each user's last app build (`users.last_seen_app_build`, `last_seen_app_platform`, `last_seen_at`, updated by the auth gate at most once an hour; a missing header is a NULL build with a fresh `last_seen_at`). Two scripts use it, both counts only.

Order matters. **Never raise the minimum on the same day as the first notice.**
| # | Do | Watch | Tick |
|---|---|---|---|
| 2b.1 | Release develop to main (this is what starts the recording; it carries migration `202612110001`) | CD green, `/health`; a few minutes later `SELECT count(*) FROM users WHERE last_seen_at IS NOT NULL;` is above 0 | |
| 2b.2 | R1 (1.2.8+11) live in **both** stores, with the release note below | Both listings show R1 | |
| 2b.3 | Let adoption settle. Daily: `docker compose exec -T api python scripts/app_build_adoption.py --target-build 11` | `active_total` stops growing day over day (users only appear once they open the app after the release; compare with the known 30 day active count). `go_no_go=GO` means under 5% of active users would be blocked. The other path is **14 days after both stores carry R1**, whichever comes first (Adebayo's call on the date) | |
| 2b.4 | Pick the raise date, at least 7 days out (the script refuses less). First notice, dry run then `--apply`: `docker compose exec -T api python scripts/send_anchor_notices.py app_update --target-build 11 --raise-date <YYYY-MM-DD>` | Dry run `eligible` equals roughly `pre_r1_total + below_target_total` from the adoption script; then `sent`, `failed`; push and email delivery | |
| 2b.5 | Reminder 3 days before the raise date: same command plus `--reminder` (and `--apply`) | Fewer `eligible` than the first send: users who opened R1 since are skipped | |
| 2b.6 | Raise: `min_app_build_ios` and `min_app_build_android` = R1 build numbers (SQL above), a weekday morning | 426 counts in logs; support inbox; re-run the adoption script | |

`app_update` (kind in `send_anchor_notices.py`): audience is users seen in the last 30 days whose last build is NULL or below `--target-build` (R1 and newer are skipped), live accounts only. One push + email per user for the first send and one for the reminder, claimed in the database before sending, so reruns, a second operator or a crash never duplicate. Same `--batch` / `--pause-seconds` as the other kinds. `--dry-run` is the default (no `--apply`). `--user-id <uuid>` limits it to one user for a staging probe. Push and email always go out (category security, not switchable off). It refuses a first notice with a raise date under 7 days away, and a reminder with a date that is not in the future. The notice says the date, "update from the store now", that money actions pause after that day until the user updates, and that the money is safe. Output is counts only.

Reading `app_build_adoption.py` output: `pre_r1` is a NULL build (no header, so all of it is under platform `unknown`); `below_target` sent a build number under the target; `r1_plus` is at or above it; `blocked` is `pre_r1 + below_target`. It is read only and prints totals, never ids or emails.

### Draft R1 store release note (Adebayo uploads; no dashes, plain words)
Use the same text for the App Store "What's New" and the Google Play "What's new" (about 330 characters, under the Play limit of 500):

> Your Timpbills account number is getting an upgrade. This version works with it, so please update to keep paying bills, sending money and funding your wallet without a pause. A required update is coming soon. After it, money actions will pause on older versions until you update from the store. Your money is safe and nothing is lost.

Do not name the raise date in the store note (it can change). The push and email carry the date.

## Stage 3: gates for the public switch (Task 16, on N9's date)
- [ ] Stage 2 done
- [ ] Census dry run: `migrate_wallets_to_anchor.py` (no `--apply`); Master funded with the total plus ₦100,000 (N4)
- [ ] R1 in both stores; Stage 2b done (notices sent, minimums raised at least 7 days after the first notice)
- [ ] Anchor customer limits raised to ₦5M (N12). The double-credit question is settled by the live ₦10k inbound in Task 15 plus the `anchor_drift_overcredit` alarm (R1-p7), not by a written answer from Anchor
- [ ] No open drift; no stuck outbox rows (`anchor_book_credit_stuck` quiet)
- [ ] Adebayo and the lead on call for the day; weekday morning, not Friday

## Stage 4: public switch
| # | Do | Watch | Tick |
|---|---|---|---|
| 4.1 | Fresh census dry run | Counts, Master needed vs available | |
| 4.2 | `anchor_rollout = public` | Signups reaching `active`; `/wallet/fund` 410 counts; 426 counts; error rate | |
| 4.3 | `send_anchor_notices.py switch` dry run, then `--apply` (try it first on one user with `--user-id <uuid> --apply`, the run then prints `scope=one_user`) | Notice counts; push and email delivery | |
| 4.4 | First batch: `migrate_wallets_to_anchor.py --apply --batch 10 --max-total-kobo <small cap>` | Every row `completed`; drift list empty; mirror equals Anchor | |
| 4.5 | Batches of 100 with a 5-minute check between | `anchor_migration_stuck`, `anchor_migration_needs_ops`, `anchor_migration_balance_mismatch`; **any drift pauses the batches** | |
| 4.6 | Users needing L5 activation move when they activate (auto-migrate); the banner drives them | `anchor_migration_summary.active_unmigrated` falls daily | |

## Stage 5: watch (first hour, then daily for the window)
`anchor_drift_overcredit`, `anchor_drift_undercredit`, `anchor_mirror_above_available`, `anchor_book_credit_stuck`, `anchor_migration_stuck`, `anchor_migration_needs_ops`, Master float alert, `anchor_master_short_for_fees`, `anchor_nip_stuck`, `anchor_nip_unmatched`, `anchor_book_unmatched`, `card_funding_on_anchor_wallet`, `anchor_l5_rejected_needs_ops`, `anchor_migration_summary`, Sentry new issues, support inbox.

`needs_ops` user, after fixing the cause:
```sql
DELETE FROM anchor_wallet_migrations WHERE user_id = '<uuid>' AND status = 'needs_ops';
```
Then rerun the batch with `--user-id <uuid>`.

## Stage 6: after day 1
| # | Do | Watch | Tick |
|---|---|---|---|
| 6.1 | Day 1 clean: `anchor_bank_out_enabled = true` | NIP alerts | |
| 6.2 | Set `anchor_dva_window_end = <switch date + 30 days>` | | |
| 6.3 | Window end minus 7 days: `send_anchor_notices.py dva_reminder --window-end <date> --apply` | Counts | |
| 6.4 | Monthly: `send_anchor_notices.py frozen_reminder --apply` | Stops by itself as users verify | |
| 6.5 | Window end: `deactivate_paystack_dvas.py` dry run, then `--apply --batch 50` (one user only: `--user-id <uuid>`, counts and `remaining_active` are then that user's) | `failed` count (rerun picks them up); forwarding stays on for stragglers | |
| 6.6 | After window end | `paystack_liability_nonzero` daily until zero; frozen balances handled by support (N7) | |
| 6.7 | PR C and mobile R2 (Task 17); Paystack account closed after 90 days (N11) | | |

## Rollback
| Stage reached | Do | Notes |
|---|---|---|
| Stage 1 or 2 (staff only) | Keep `staff`, or `anchor_rollout = off`; env flag off if needed | Staff money at Anchor keeps settling (background is not gated) |
| Stage 4.2 done, no batch run | `anchor_rollout = staff` | Card top-up and Paystack spending return for everyone; new Anchor signups stay on Anchor |
| Batches started | **Forward-fix only.** Stop batches. `anchor_money_out_enabled = false` stops Anchor spends without a deploy (credits keep settling). `anchor_bank_out_enabled = false` for bank-out alone | Moving money back to Paystack re-creates the licence exposure; not built |
| Code | Revert the merges on develop then main; keep the migration and enum values; wait until no migration row is `staged` and no outbox row is `sending` | Never downgrade the migration while rows exist |
