# SOP: Anchor BaaS phase 5, Timpbills to Timpbills transfers (send, request money, report a problem) (2026-12-08)

> Status: DONE on staging (2026-12-08). Backend PR #73 (merge `641e32f`), link script backfill PR #74, FE guide PR #75 and push channel fix PR #76 are merged to `develop`; staging runs `92efeaf`. Mobile Tasks 10 to 14 are on timpbills `main` (`31c3eda..4cbbdb3`, sim pass on `64c7e7e`). Task 16 simulator pass done (see Verification); the phase is closed. Production stays off (`ANCHOR_ENABLED`) until the L15 gate. FE guide: `docs/fe-integration-guide-anchor-p2p.md`.

## What shipped
A user whose wallet provider is `anchor` can send naira to another Timpbills user, free and instant, as ONE Anchor book transfer (sender deposit account to recipient deposit account). `wallets.balance` of both users moves only after Anchor says `COMPLETED`, in ONE database transaction. Also: request money (create, list, pay, decline, cancel, 7 day expiry) and "report a problem" on a transfer or request (a queue for ops; a report never moves money).
- Endpoints (`app/api/v1/endpoints/transfers.py`): `POST /api/v1/transfers/p2p/lookup`, `POST /api/v1/transfers/p2p`, `POST|GET /api/v1/transfers/requests`, `POST /api/v1/transfers/requests/{id}/pay|decline|cancel|report`; `POST /api/v1/transactions/{reference}/report`; admin `GET /api/v1/admin/transfer-reports`, `POST /api/v1/admin/transfer-reports/{id}/resolve`.
- A staging-only script that links a test user to an existing sandbox Anchor account (N11).
- Paystack wallets cannot use P2P (409 `ACCOUNT_NOT_READY`). Phase 4 behaviour for them and for purchases is unchanged except the rules listed in the phase 4 SOP update.

Commits (`git log --oneline a25c626..HEAD`, oldest first):
`0e8c333` schema; `91e8881` + `a889669` lookup and throttles; `318467a` staging link script; `7ab3b1d` + `994b510` + `da6346b` send core, review fixes; `9d36300` + `312a1dc` + `cc58816` send endpoint; `538dce6` + `6ab2366` reports; `748d026` + `152c860` notifications; `3ca5280` reconciler, book events, admin; `d3730e7` + `5ed96d3` request money; final fix wave `684e3a1` (F1, F2).

References: plan `docs/superpowers/plans/2026-12-08-anchor-phase5-p2p.md` (N1 to N12, L1 to L20; approved 2026-12-08 13:27 WAT "Approve, start build"); sandbox probes `timp/docs/research/anchor-sandbox-captures/2026-12-08-phase5/README.md`; ledger `timp/docs/ledgers/2026-12-08-anchor-phase5-p2p/progress.md` (rulings R1 to R12, every review round); final review `.superpowers/sdd/2026-12-08-anchor-phase5-p2p/final-review.md`; phase 4 SOP `docs/sop/2026-12-04-anchor-phase4-money-out.md`.

## Why
Phase 4 moved money out to bills. Users still could not pay each other. A Timpbills to Timpbills payment should be free, instant, and cost nothing at NIP, which a book transfer gives us. Request money and reports were added by Adebayo (N7, N10) so the feature is usable and abuse has an ops path.

## How
Owner decisions (Adebayo, 2026-12-07):
| # | Decision |
|---|---|
| N1 | Tier 2 and below: N100,000 per transfer, N200,000 per day. Tier 3: N5,000,000 and N5,000,000. Minimum N50. **Superseded 2026-12-09** for tiers 0 and 1 (N50,000 per transfer and per day): see `docs/sop/2026-12-09-tier-limits.md` |
| N2 | P2P counts toward the one shared daily total (phase 6 bank transfers join it); bills and gift cards do not |
| N3 | Find a person by phone number or Timpbills account number (the Providus NUBAN). No tags (no column) |
| N4 | The FULL BVN-verified name is shown (lookup, confirm sheet, receipts, push). No phone, account number or user id is returned |
| N5 | Optional narration on every transfer; phase 6 bank transfers must carry it too |
| N6 | A person without an active Anchor account cannot receive; one neutral 404 for every not-reachable case |
| N7 | Request money is in phase 5, simple: pending, paid, declined, cancelled, expired; no reminders, partial pay or editing |
| N8 | Recipient at their balance cap: never refuse. The money lands, the wallet is spend-locked (`OverCapPolicy.LOCK`), push and email carry the upgrade copy; the sender never learns of it |
| N9 | No discoverability switch: always findable when Anchor-active |
| N10 | No automatic recall; both sides can report; a report never freezes or moves money; any reversal is manual ops with the recipient's consent |
| N11 | Staging second user by a dry-run-first link script; `--apply` only on Adebayo's own yes |
| N12 | Request amount cap N5,000,000 (default; Adebayo can ask for lower) |

Lead's calls (L1 to L20, all accepted) that matter operationally, and those changed or clarified during the build:
| Call | Substance | Changed or clarified |
|---|---|---|
| L1 | Gated by `ANCHOR_ENABLED`, `anchor_money_out_enabled` and its own `anchor_p2p_enabled` (default true when absent) | Lookup, list, decline, cancel and reports keep working with `anchor_p2p_enabled` off |
| L2 | Reuse the outbox table: `BookDirection.transfer`, `BookPurpose.p2p`, `counterparty_user_id`, `recipient_transaction_id`. Two tx rows: `p2p_sent` (pending at request) and `p2p_received` (created only on `COMPLETED`, already `success`) | |
| L3 | Anchor reason is `Timpbills transfer <tx.reference>: <narration>` | **Changed by Task 0 and R4:** Anchor takes our narration, hard cap 100 characters, so the reason is cut to at most 100 UTF-8 BYTES (conservative), narration trimmed never the prefix or reference, no trailing space; nothing narration-only is rejected. Anchor stores the reason percent-encoded, so never compare it |
| L4, L5 | Lookup is POST (no value in a URL), throttled, one byte-identical 404 for every non-hit; `recipient_ref` is a signed 10 minute token bound to the sender | **R5:** the recipient id inside the JWT is Fernet-encrypted (key from SECRET_KEY plus a domain label), so N4 (no user id returned) is honoured |
| L6, L7 | Send is synchronous under the sender's `anchor:money:<user>` lock; one DB transaction after `COMPLETED` locks both wallets in ascending user id order, sender then recipient mirror, recipient tx, two `Payment` rows, request marked paid | Keys `anchor_bk:<id>:out` and `:in` make any replay a no-op |
| L8 | One unresolved send blocks the sender | **Lead's clarification, verbatim:** "L8's purchase-after-purchase case is out of scope; phase 4 behaviour kept, because Anchor's real-balance debit bounds it". **R7:** new sends and request pays are refused while ANY P2P or purchase-debit row is `sending`; a purchase is refused only while a P2P row is `sending`; purchase after purchase is unchanged from phase 4 |
| L9 | One shared daily limit service `outbound_limit_service.py`, `COUNTED_TYPES = (p2p_sent,)`, checked inside the money lock | Day window is a rolling 24 h (T2 M5), not Lagos midnight at the lookup throttle; the daily SEND total is Lagos midnight. The per-transaction error's `remaining` equals the limit (T4) |
| L11 | Reconciler skip covers sender and recipient; `anchor_book_events` has a `transfer` branch requiring exactly (sender deposit, recipient deposit); sweep treats transfer rows as lookup only | **R8:** the sweep also revisits failed transfer rows for 24 h and books a late `COMPLETED` (see Operate) |
| L12 | A typed bank account number that is a Timpbills account is phase 6 | Phase 5 ships `P2PRecipientService.resolve_by_account_number` |
| L13 | Push and email for sent and received; push only for request events | Over-cap recipient gets the upgrade copy |
| L15 | Production off until device smoke, a live N100 P2P between two staff accounts, Anchor per-account book limits matched to N1, app release live | |
| L17 to L19 | Request money: caps 10 open, 3 per payee, 20 new per day; expire after 7 days; paying calls the same `send_p2p` | **R12:** pay commits after its checks before awaiting `send_p2p` (no row lock held across an await), which re-validates under its own lock; create bumps Redis before locking |
| L20 | Reports: `transfer_reports`, one open report per reporter and transaction or request | **R10:** no ops email channel exists, so the ERROR log `transfer_report_opened` is the alert |

Controller rulings R1 to R12 (ledger). The user visible ones:
| Ruling | Effect users or ops see |
|---|---|
| R4 | The recipient and the sender see the narration; Anchor sees it inside `reason` cut to 100 bytes |
| R5 | `recipient_ref` is opaque; the recipient id is not readable from it |
| R6 | A generic slowapi backstop of 30 per minute sits behind the 20 per minute lookup throttle; the day count is rolling 24 h; account number digits are ASCII only; names are title-cased per word |
| R7 | A send or request payment is refused (409 `TX_IN_FLIGHT`) while any send or purchase of theirs is unresolved |
| R8 | A "failed" P2P can turn into a success within 24 h if Anchor completed it late; both balances then move and both parties are notified |
| R9 | A narration over 100 characters is always `NARRATION_TOO_LONG` (422), even over 2,000 raw characters; narration, note, value and `recipient_ref` inputs are scrubbed from 422 bodies |
| R10 | Report alerts are an ERROR log line only |
| R11 | The 2,000 raw character guard covers report notes too |

## What's involved
| Area | Files |
|---|---|
| Schema | `alembic/versions/202612080001_anchor_p2p.py` (`tx_type_enum` + `p2p_sent`, `p2p_received`; `book_direction_enum` + `transfer`; `book_purpose_enum` + `p2p`, all irreversible on downgrade; `anchor_book_transfers` + `counterparty_user_id`, `recipient_transaction_id`; tables `money_requests`, `transfer_reports` with partial unique indexes), `app/db/models/money_request.py`, `transfer_report.py`, `anchor_book_transfer.py`, `_enums.py` |
| Money core | `app/services/anchor_money_service.py` (`send_p2p`, `_complete_p2p`, `_money_lock`, `_p2p_in_flight`, `revisit_failed_transfer`, settle of transfer rows), `anchor_money_errors.py`, `p2p_errors.py`, `outbound_limit_service.py`, `narration.py` |
| Recipient lookup | `app/services/p2p_recipient_service.py` (throttles, `recipient_ref`, `ensure_ready`, `resolve_by_id`, `resolve_by_account_number`) |
| Requests, reports | `app/services/money_request_service.py`, `transfer_report_service.py`, `app/schemas/transfers.py`, `money_requests.py`, `transfer_reports.py` |
| Endpoints | `app/api/v1/endpoints/transfers.py`, `transactions.py` (report), `admin.py` + `admin_service.py` (report queue; `admin_service.py` also carries ruff format churn only), `bills.py` (copy helper moved), `app/api/deps.py`, `app/middleware/error_handler.py` (422 scrubber) |
| Reconcile, events, sweep | `anchor_reconcile_service.py`, `anchor_book_events.py`, `app/workers/tasks/anchor_tasks.py`, `transaction_service.py`, `wallet_service.py` |
| Notifications | `notification_service.py` (`p2p_sent`, `p2p_received`, `money_request_received|paid|declined`), `app/integrations/email/templates/files/p2p_*.html|txt` |
| Test fake | `app/integrations/anchor/fake.py` |
| Ops script | `scripts/anchor_link_staging_user.py` |

## Verification
| Area | Tests |
|---|---|
| Schema, models | `tests/db/test_anchor_book_transfer_p2p.py`, `test_money_request_model.py`, `test_transfer_report_model.py`, `test_anchor_book_transfer_model.py` |
| Lookup | `tests/services/test_p2p_recipient_service.py`, `tests/api/test_p2p_lookup.py` |
| Send core | `tests/services/test_anchor_money_service_p2p.py` (crash after `COMPLETED` finishes once, lock order, limits, narration, late completion, `_money_lock` rollback) |
| Send endpoint | `tests/api/test_p2p_send.py`, `tests/services/test_narration.py`, `test_outbound_limit_service.py` |
| Requests | `tests/api/test_money_requests.py`, `tests/services/test_money_request_service.py` |
| Reports | `tests/api/test_transfer_reports.py`, `tests/api/test_admin_transfer_reports.py`, `tests/services/test_transfer_report_service.py` |
| Notifications | `tests/services/test_notification_p2p.py`, `test_notification_money_request.py` |
| Reconcile, sweep, webhook | `tests/services/test_anchor_reconcile_p2p.py`, `tests/workers/test_anchor_book_sweep.py`, `tests/api/test_webhooks_anchor_book_p2p.py`, `tests/api/test_admin_anchor_book_transfers.py` |
| Script | `tests/scripts/test_anchor_link_staging_user.py` (includes the sandbox host refusal) |
| Phase 4 regression | `tests/services/test_anchor_money_service.py`, `test_bill_service_anchor.py` |

Final Opus review: no Critical, no Important; F1 and F2 fixed in `684e3a1` (F1 test fails RED with `in_transaction()` True at release, GREEN after; F2 test fails RED with exit 0, GREEN with exit 2). Final review proof runs: 160 passed and 61 passed on named files; fix wave: 155 passed on the four covering files. Locally only lint, format check and the touched test files; CI runs the full suite. Alembic: single head `202612080001`.

Task 0 sandbox facts (live, 32 transfers, README above):
- `reason` max 100 characters; 101 or more is HTTP 400 and the reference is not consumed. Every character tried was accepted. Anchor stores `reason` percent-encoded (never compare).
- References of 64 and 100 lowercase characters accepted.
- Book transfer is fee free and exact (balance moves by the amount). Two parallel sends both complete: serialisation is ours (the Redis lock).
- Destination frozen: HTTP 201 with `FAILED` and `failureReason: ACCOUNT_FROZEN_DESTINATION` (mapped to 422 `RECIPIENT_UNAVAILABLE`).
- Sandbox account limits are all 0; `TRANSFER_LIMIT_EXCEEDED` is NOT probeable. Unknown failure reasons map to 422 `PAYMENT_DECLINED`.
- `GET /transfers?accountId=` filters on the SOURCE account only (a correction to phase 4).
- NOT verified live: a late `COMPLETED` after an unknown outcome (fake client only), request expiry by waiting, Anchor's real per-account book limits, staging book webhooks.
- **Live on staging (2026-12-08, image `641e32f`), captures [P5-01] to [P5-86] in `docs/fe-integration-captures/anchor-phase5-staging/`:**
  - Lookup by phone and by account number returns 200. An unknown number and the caller's own number return the same 404.
  - Two ₦100 sends between test users 1 and 2 succeeded, each outbox row completed in under a second, and a replay moved nothing.
  - The idempotency conflict (409) and the note, minimum, per transfer limit and balance errors (422, 402) returned as designed.
  - Requests: create, the 4th open request (429), lists (incoming defaults to open only, outgoing to all), pay (200, `meta.request_id` on both rows), second pay (409), decline and cancel.
  - Reports by sender and recipient (201), a second report (409), balances unchanged, and the ERROR `transfer_report_opened` alert.
  - Notifications: sender and requester push and email sent; user 2 has no push token.
  - The reconciler says `matched`, and user 1's known phase 4 drift did not change (diff 50,000 kobo).
  - A read-only `webhook_events` look shows ZERO `book.transfer.*` events ever, so P2P settles by the sweep.
  - Not live: lookup throttle and the third user report (no third account), the daily limit, over cap, expiry, the stale `recipient_ref`, admin list/resolve and the pending path (see the guide's table).

**Task 16 simulator pass (2026-12-08, 19:25 to 19:40 WAT)**, one iOS simulator against staging, signed in as test user 1. Notes (text only, no screenshots committed): `docs/fe-integration-captures/anchor-phase5-staging/sim-pass-2026-12-08.md`.

| Step | Result |
|------|--------|
| Send pill on Home; lookup by phone (name shown; unknown and own number give the same neutral text) | PASS |
| ₦100 with a note through the confirm sheet (To, Amount, Fee Free, Note) and the success page; history "Sent to" with the note; balance down ₦100 | PASS |
| Send by account number (no PIN prompt inside the 5 minute window) | PASS |
| Double tap on Send | PASS (one success page; DB: exactly one `p2p_sent` in that minute) |
| Report a problem (sheet, note, "Report sent" copy) | PASS (DB: report row, reason `other`) |
| Request created then cancelled from Outgoing | PASS (DB: `cancelled`) |
| Tier page: Tier 2, "Per transfer ₦100,000" | PASS |
| ₦10 and above balance | PARTIAL: above balance is blocked inline ("That is more than your balance."), so the 402 is not reachable from the app; ₦10 disables Continue with no message |
| User 2 "Received from" with the note; request paid once; request declined | NOT on the sim: user 2 cannot sign in on the app (sign in applies the sign up password rules, see follow-ups). DB confirms user 2 got both transfers with their notes; pay and decline were captured live in Task 15 |
| Push popup and sound | Needs a real device (optional check for Adebayo) |

Backend after the pass (read only): zero `sending` outbox rows; user 1 only has the known phase 4 drift (50,000 kobo, unchanged); user 2 no drift.

## Operate
**Three switches.**
| Switch | Effect | How |
|---|---|---|
| `ANCHOR_ENABLED=false` (env) | Big switch: everything Anchor, including owed credits and the P2P sweep | env + redeploy |
| `anchor_money_out_enabled` (app setting) | Stops purchases (phase 4) and P2P send and request payment | SQL below |
| `anchor_p2p_enabled` (app setting) | Stops P2P send, request create and request pay with 503 `PAYMENTS_UNAVAILABLE`; lookup, list, decline, cancel and reports keep working | SQL below |

```sql
INSERT INTO app_settings (key, value) VALUES ('anchor_p2p_enabled', 'false')
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
-- same shape for anchor_money_out_enabled; 'true' (or delete the row) resumes
```
Takes effect within 60 s (per-instance cache). Absent row means on.

**Lookup throttles.** Per sender: 20 per minute and 100 per rolling 24 hours (not Lagos midnight), plus a one hour lock after 10 misses in an hour (a miss is any non-hit, including the caller's own number). A throttle hit returns 429 `LOOKUP_LIMIT` "Too many searches. Please try again later." A slowapi backstop of 30 per minute sits in front. A Redis outage returns 503 `PAYMENTS_UNAVAILABLE` (the copy mentions payments; a known nit).

**In-flight guard (L8 / R7).** While a sender has a P2P row, or a purchase debit row, in `sending`, new sends and request payments are refused (409 `TX_IN_FLIGHT`). A purchase is refused only while a P2P row is `sending`. L8 clarification: "L8's purchase-after-purchase case is out of scope; phase 4 behaviour kept, because Anchor's real-balance debit bounds it". The reconciler skips an account while it is either party of a `sending` row, so a stuck `sending` row pauses both people's reconcile (follow-up).

**An unresolved pending P2P** means the sender saw "Sending" (HTTP 200 `status: "pending"`): the create timed out and the lookup could not see the transfer, or Anchor said `PENDING`. Nothing is mirrored. The one minute sweep (`settle_anchor_book_transfers`) looks the reference up and never creates: `COMPLETED` finishes the P2P through the same single transaction (the money is already with the recipient, so it is NOT refunded as a purchase would be); absent or `FAILED` after the 2 minute grace marks the sender tx `failed`, nothing moved, a linked request returns to `pending`. Admin: `GET /api/v1/admin/anchor/book-transfers?status=sending` (transfer rows appear there).

**24 h late revisit (R8).** A failed transfer row is looked up again every 10 minutes for 24 h. If Anchor then says `COMPLETED`, both mirrors move, both parties are notified and the row becomes `completed` with ERROR `anchor_p2p_completed_after_close` (ops should tell the sender). So a declined P2P (422 `PAYMENT_DECLINED` "No money left your account") can turn success within 24 h; the FE guide must say so (F4). Mismatching revisits log an ERROR every 10 minutes for 24 h (alert noise; counter is a follow-up).

**Sender drift alarm.** If Anchor completed a transfer the sweep has not yet booked, the sender's Anchor balance is lower than the mirror and the reconciler can raise an over-credit alarm for up to 10 minutes before the late booking lands. Wait for the revisit before acting.

**Requests.** 10 open per requester, 3 open per payee, 20 new per day; 7 day life; expiry is lazy (flipped when listed or acted on, no beat job); amount cap N5,000,000 (N12). Declining or cancelling is refused while a pay transaction is pending. Create replay in flight answers 409 `TX_IN_FLIGHT` (odd copy, F8).

**Reports queue.** `GET /api/v1/admin/transfer-reports` lists reports; `POST /api/v1/admin/transfer-reports/{id}/resolve` closes one with a note. A report never moves money. A reversal is a manual book transfer from the recipient back to the sender, only with the recipient's consent. R10: there is no ops email; the ERROR log `transfer_report_opened` (ids and reason only, no note) is the alert, so watch Sentry.

**Alert log keys (all ERROR unless noted).** `transfer_report_opened`; `anchor_p2p_completed_after_close`; `anchor_p2p_late_request_conflict` (late completion could not mark its request paid because another transaction claimed it, ops decide); `anchor_mirror_debit_short` (the sender mirror was lower than the amount at booking); `anchor_book_unmatched` (a book event whose parties or amount do not match, no money moved); `anchor_mirror_above_available` (Anchor said insufficient while the mirror said enough). Plus the phase 4 keys.

**N11 staging link script.** Run inside the staging api container:
`docker compose exec -T api python scripts/anchor_link_staging_user.py --user-id <uuid> --customer-id <anchor customer id> --deposit-account-id <anchor deposit account id> --verify` is the dry run (read only GET at Anchor). Add `--apply` ONLY after Adebayo's own yes; `--apply` requires `--verify`. It refuses unless ENVIRONMENT is staging, development or test AND `ANCHOR_BASE_URL` is the sandbox host (F2), the user is active, the wallet holds zero, no live Paystack DVA, no conflicting Anchor row, and neither Anchor id is linked to another user. Exit codes: 0 dry run, applied or already linked; 2 refused; 3 Anchor check failed. Mirror backfill (PR #74): `--apply` links the row with the wallet still on paystack, runs the inbound backstop once (it would otherwise credit the account's old payments by itself), then locks the wallet and books the remainder (Anchor available minus mirror) as ONE `wallet_funding` row with `credit_source = staging_link_backfill`, and switches the provider. It stops on paystack if any completed inflow is not yet booked, if a transfer is `sending`, or if the mirror ends above Anchor; a rerun resumes. A user with no wallet gets one.

**Run on staging 2026-12-08 15:25 WAT** (Adebayo's yes, dry run first): test user 2 (`...edcd`) was linked to probe B. The backstop booked 3 payments of 10,000 kobo, and the backfill booked 1,083,400 kobo. The mirror is 1,113,400 kobo, equal to Anchor, with no drift, and the 14:30 reconcile pass says `matched`. User 2 is tier 1 on an Anchor account: staging only.

## Roll back
- **Stop P2P without a deploy:** `anchor_p2p_enabled = false` (SQL above). Bills, refunds and rewards are untouched.
- **Code rollback:** first drain: the admin outbox list shows zero `sending` transfer rows (the sweep resolves them within minutes while `ANCHOR_ENABLED` is on) and no transfer row failed in the last 24 h is unresolved. Keep the new enum members and both new tables in a forward-fix revert, or the old code cannot load `p2p_*` rows and history or admin lists 500. Do not downgrade the migration while rows exist (downgrade drops `money_requests` and `transfer_reports`; export open reports first; added enum values stay). Completed transfers are correct, uniquely keyed ledger entries and stay.
- Paystack wallets and phase 4 behaviour are untouched by every step.

## Known gaps and follow-ups
- **F10, gate before prod:** the opposite-direction lock order (no deadlock) is proved only by an ordering spy on SQLite. Run a Postgres two-session concurrency test (CI or staging) before prod; same for the two-session request pay test.
- **Ops email** for new reports (R10); until then Sentry is the only alert.
- `GET /transfers?accountId=` is source only (Task 0), so a reconciler backstop for user to user transfers can list outgoing transfers only; the recipient side must be found by reference lookup or webhooks.
- F3: a crash between the L7 commit and the notification claim loses the push and email (money is correct).
- F5: `counterparty_reference` embeds the first 6 hex characters of the counterparty's user id. F6: a recipient who requests account deletion while a P2P to them is `sending` can receive after the balance guard. F7: user visible tx `meta` carries internal keys (`idempotency_key`, `notified`); the FE must ignore them. F9: the sweep lookup path checks the amount but not the parties.
- Split P2P out of the 1.9k line `anchor_money_service.py`.
- Deferred minors per task (no unique on `recipient_transaction_id`, no NOT VALID check, no alembic round trip in CI, kill switch checked after idempotency acquire, 402 copy still says "purchase", `_tx_in_flight_error` duplicates the bills helper): see the ledger.
- Plan follow-ups: phase 6 routes a typed bank account number that is ours as a free book transfer (L12), carries the narration and appends `bank_transfer` to `COUNTED_TYPES`; recent recipients, tags, request reminders and editing; admin console UI for the report queue (marketing repo); phase 7 removes the Paystack wallets.
- Task 16 done as a simulator pass (2026-12-08). New follow-ups from it:
  - **Sign in applies the sign up password rules** (`login_page.dart:174` uses `Validators.password`): a user whose password lacks a digit, an upper or a lower case letter is blocked client side and can never sign in from the app. Check "not empty" only on sign in.
  - **Dead end after "Send request"**: `money_request_create_page.dart:103` uses `context.go`, so Requests has no back arrow and no edge swipe; push deep links into Requests do the same. Use `pushReplacement` or a Home fallback when the page cannot pop.
  - **Two report buttons on P2P tx detail**: the in-card "Report a problem" opens the real report sheet; the footer "Report issue" (`showTxReportSheet`) only shows "Our support team will reach out within 24 hours" and sends nothing. Recommendation: on P2P rows make the footer button open the real report sheet and drop the in-card row (one entry point); on other rows keep the footer as is until bill reports exist.
  - The 402 copy says "purchase" on transfers (already listed above); no message below the ₦50 minimum; no "Transfers" history filter chip; no foreground push banner; user 2 has no push token; cancel request has no confirm prompt; the Home tier pill shows "Tier —" while loading.
  - Gate before prod: the Postgres two-session concurrency test (F10) and the ops email for reports (R10), both above.
- A third staging account would let the lookup throttle and third-party report be verified live. Production gate L15 stays.
