# SOP: Anchor BaaS phase 4, money out (bills, gift cards, refunds, rewards on book transfers) (2026-12-04)

> Status: MERGED to `develop` (PR #71, merge `4bf8d4f`, 2026-12-03, on Adebayo's own "Merge #71 when green") and live on staging. Production stays off (`ANCHOR_ENABLED`) until the L16 gate. Staging captures and the FE guide: `docs/fe-integration-guide-anchor-money-out.md` (Task 11). Device smoke (Task 12) is next.

## What shipped
For a user whose wallet provider is `anchor`, every naira that leaves or returns to their wallet now moves at Anchor first, by book transfer between the user's deposit account and our Master account. `wallets.balance` changes only after Anchor says `COMPLETED`.
- **Purchases** (airtime, data, electricity, cable, Showmax, intl airtime, education, gift cards): a synchronous user -> Master book transfer, then the VTPass or Sogo call.
- **Refunds and referral rewards**: a Master -> user book transfer staged in the caller's DB commit, sent after commit, retried until it lands. Refund rows stay `processing` until then.
- **Card top up is off** for `anchor` wallets: `POST /wallet/fund` returns 409 `CARD_FUNDING_UNAVAILABLE`; `GET /wallet` carries `provider` and `card_funding_enabled`.
- **`book.transfer.*` webhooks**, a one-minute outbox sweep, a 24 h revisit of failed purchase debits, an admin outbox list with retry, and a script that applies a confirmed Master -> user transfer we did not start.
- Paystack-provider wallets keep today's code path.

References: spec `timp/docs/specs/2026-12-01-anchor-baas-design.md`; plan `docs/superpowers/plans/2026-12-04-anchor-phase4-money-out.md` (L1 to L16, approved 2026-12-03 21:12 WAT, "Approve, A + L12 yes"); sandbox probes `timp/docs/research/anchor-sandbox-captures/2026-12-04-phase4/README.md`; ledger `timp/docs/ledgers/2026-12-04-anchor-phase4-money-out/progress.md` (every ruling, review round and deferred minor). Mobile: timpbills `main` `57df5bf`, `cf21c6e`, `6c199f1`.

## Why
Phase 3 brought money in. Purchases and refunds still moved only the local mirror, so for an `anchor` wallet every bill created drift and the money never left the user's Anchor account. Adebayo also ruled that a fintech does not take card top ups into a stored balance (L2).

## How
| Decision | Why / alternative rejected |
|---|---|
| L1 route by `wallets.provider`; `anchor` takes the Anchor path for every debit and credit | Any credit to an `anchor` mirror that Anchor did not make is drift by definition |
| L4 outbox table `anchor_book_transfers`, one row per movement, deterministic reference `<tx.reference lowercased>-d` or `-c`, plus `-a<n>` per attempt | A credit must survive a crash between staged and sent. **Anchor rejects any uppercase character in a reference** (probe 13), so references are lowercased |
| L5 purchase debit is synchronous under a per-user Redis lock `anchor:money:<user_id>` (TTL 180 s, raised from the plan's 90 s because the worst-case send is about 104 s). Mirror pre-check first; the outbox row is committed before the send; `max_attempts=1` | A debit is never retried behind the user's back. No DB row lock is held across any Anchor call |
| L6 unknown outcome: tx stays `pending`, the app gets the pending placeholder, VTPass is never called. The sweep looks the reference up: absent or `FAILED` after 2 minutes -> tx `failed`; `COMPLETED` late -> mirror debit, tx `failed` reason `anchor_debit_late`, refund staged | Delivering airtime minutes later is surprising; a refund is not |
| A purchase debit that completes **after** its row was failed is found by a 24 h revisit in the sweep (lookup only, every 10 min per row), not only by the webhook | Staging receives no `book.transfer.*` for API transfers; without the revisit money could sit at Master with no refund |
| L7/L8 credits: refund or reward tx `processing` + outbox row `queued` in the caller's commit, `after_commit` enqueue, one-minute sweep backstop. A definite `FAILED` retries with the next attempt reference (30 s, 1, 2, 5 min, then every 15 min, forever). A `PENDING` or unknown answer re-checks the same attempt (never opens attempt n+1 while n is live) | "Never lose the money", never pay twice |
| `settle(row)` is the only place that finishes a row; webhook, sweep and script all go through it. Mirror moves are keyed `wallet_credit_keys.key = "anchor_bk:<transfer id>"`; `WalletService.debit` with a key raises `WalletKeyAlreadyApplied` | One movement, one mirror change, whichever path sees it first |
| L9 Anchor credits always `OverCapPolicy.LOCK` | Money that landed at Anchor cannot be refused |
| L10 rewards and clawbacks get tx rows (`reward`, `reward_clawback`) for `anchor` wallets. Clawback sends take the per-user lock | Today's referral credits have no tx row, so no reference to tie a transfer to |
| Refund push: sent by `settle`, only for the refund reasons that push for Paystack wallets today (provider failure codes, permanent failure, Sogo, `anchor_debit_late`); partial shortfall and admin refunds send none, as today | "Back in your wallet" must be true when sent |
| Every refund site goes through `app/services/refund_router.py` (bill failure and partial branches, gift card finaliser, admin manual refund, Paystack `charge.failed`, reconcile refund branches). Admin refund: refund, outbox row and the original's `refund_pending` move in ONE commit | Task 5 review I1: a fast settle could skip the walk to `refunded` |
| L11 `book.transfer.successful/failed` fetch `GET /transfers/{id}`; a matched row is checked for kind BOOK, amount and parties before anything moves; mismatch -> ERROR `anchor_book_unmatched`, no money | Task 6 review I1: a reference-matched foreign transfer could have sent a real refund for a debit that never happened |
| L12 STRICT (Adebayo, "(a) Master only"): an unmatched transfer is credited only when `COMPLETED`, source is our Master and the destination is an active Anchor account of ours | Dashboard transfers from Master (ops compensation) become visible to the user; nothing else does |
| L13 reconciler skips an account only while it has an outbox row in `sending` (final review: the plan's "queued older than 30 s" clause was dropped) | A queued row has no movement in flight; skipping it blinded the reconciler for every user owed a refund while Master is short |
| L14 Master id from `list_org_accounts("MASTER")`, cached in Redis 1 h, exactly one required | No env var |
| L15 mapped errors: 402 `INSUFFICIENT_BALANCE` (unchanged), 403 `ACCOUNT_FROZEN`, 422 `PAYMENT_DECLINED`, 503 `PAYMENTS_UNAVAILABLE`, 409 `TX_IN_FLIGHT` (no reference when the Anchor lock is busy) | One message per thing the user can act on. Sandbox: POST returns 201 even when `FAILED`, so decisions use `status` |
| L2 card guard (`app/services/card_funding_guard.py`): a Paystack card `charge.success` for an `anchor` wallet (webhook, reconcile verify, admin requery) is never credited: Payment success, tx `failed` with `meta.needs_ops_review`, ERROR `card_funding_on_anchor_wallet` | Spec 5.9 and the card floor in 5.10 are superseded by L2 |

## What's involved
| Area | Files |
|---|---|
| Schema | `alembic/versions/202612040001_anchor_money_out.py` (table `anchor_book_transfers`; `tx_type_enum` + `reward`, `reward_clawback`, irreversible on downgrade), `app/db/models/anchor_book_transfer.py`, `_enums.py` |
| Anchor client | `app/integrations/anchor/client.py` (`get_transfer`, parties on `TransferResult`, 404 -> None), `safe_send.py` (`start_attempt`, `attempt`, `AnchorSendUnknown`), `errors.py`, `fake.py` (freeze, uppercase reference rejected) |
| Money core | `app/services/anchor_money_service.py`, `anchor_money_errors.py`, `anchor_master.py`, `anchor_book_events.py`, `refund_router.py`, `card_funding_guard.py`; `wallet_service.py` (`debit` key + `commit`, `ensure_wallet`, `projected_cap_headroom`), `transaction_service.py` (`create_refund(status=)`) |
| Purchases | `app/services/bill_service.py` (`_execute_bill`), `app/api/v1/endpoints/bills.py`, `gift_cards.py`, `app/api/deps.py` (`get_anchor_money_service`) |
| Refunds / rewards | `bill_service.py`, `gift_card_service.py`, `admin.py`, `webhooks.py`, `reconcile_tasks.py`, `referral_service.py`, `referral_tasks.py`, `notification_service.py` (`referral_reward_credited`) |
| Webhook, sweep | `app/services/anchor_events.py`, `app/workers/tasks/anchor_tasks.py` (`send_anchor_book_transfer`, `settle_anchor_book_transfers`), `app/workers/celery_app.py` (beat every minute) |
| Wallet, reconcile, admin | `app/api/v1/endpoints/wallet.py`, `app/schemas/wallet.py`, `app/services/anchor_reconcile_service.py`, `admin_service.py`; `GET /api/v1/admin/anchor/book-transfers`, `POST /api/v1/admin/anchor/book-transfers/{id}/retry`, user detail `anchor.in_flight_transfers` |
| Ops script | `scripts/apply_anchor_book_transfer.py` |

## Verification
- Per task TDD with the plan's named tests; per-task Sonnet reviews; Opus reviews for Tasks 3 to 7 (Task 3: 1 Critical + 4 Important fixed in two rounds; Tasks 5 and 6: 2 and 1 Important fixed); one Opus whole-branch review (Review Focus 1 to 5 hold) and one fix wave.
- Locally: `ruff check app tests`, `ruff format --check` on new files, the touched test files only, Alembic single head plus upgrade, downgrade, upgrade on a scratch Postgres 16 (container removed). CI runs the full suite.
- Sandbox probes (Task 0): 31 captures.
- **Live on staging (2026-12-03, image `4bf8d4f`), captures [P-01] to [P-20] in `docs/fe-integration-captures/anchor-phase4-staging/`:** `GET /wallet` returns `provider: "anchor"`, `card_funding_enabled: false`; card top up 409 `CARD_FUNDING_UNAVAILABLE`; a ₦100 airtime purchase debited user 1 -> Master (`-d`, completed about 0.8 s after the request, mirror ₦400 -> ₦300); a forced VTPass failure was refunded Master -> user (`-c`, completed 0.9 s after staging), push and email `sent`; 402 `INSUFFICIENT_BALANCE` unchanged; the drift `ecf375be` diff stayed at 50,000 kobo (Anchor and mirror moved together); no `book.transfer.*` webhooks (the one-minute sweep ran); the ops script dry run refused the ₦500 (exit 2).

## Operate
- **Kill switch (purchases only):** app setting `anchor_money_out_enabled`. There is no seeded row and no admin UI; set it with SQL on the target DB:
  `INSERT INTO app_settings (key, value) VALUES ('anchor_money_out_enabled', 'false') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;`
  Takes effect within 60 s (per-instance cache). `anchor` wallets get 503 `PAYMENTS_UNAVAILABLE`; the credit outbox keeps draining. Set `'true'` (or delete the row) to resume.
- **`ANCHOR_ENABLED=false` is the big switch:** it also pauses ALL owed credits (send task and sweep return early). The sweep then logs ERROR `anchor_outbox_paused` with the open row count. Prefer the app setting.
- **Outbox:** `GET /api/v1/admin/anchor/book-transfers?status=queued|sending|failed|completed&min_attempts=N`; `POST .../{id}/retry` makes a `queued`/`sending` credit row due now (409 `BOOK_TRANSFER_NOT_RETRYABLE` otherwise).
- **Alerts:** `anchor_book_credit_stuck` (5th consecutive failure or deferral of a credit, then hourly), `anchor_book_debit_stuck`, `anchor_book_unmatched`, `anchor_book_reversed`, `anchor_mirror_above_available` (Anchor says insufficient while the mirror said enough), `anchor_mirror_debit_short`, `card_funding_on_anchor_wallet`, `anchor_outbox_paused`, plus phase 3's `anchor_drift_open` and `anchor_master_low`.
- **Master float:** refunds and rewards queue (and alert) while Master is short; fund Master and they complete on the next pass.
- **Card charge on an `anchor` wallet** (checkout opened before the flip): tx `failed` + `needs_ops_review`; refund the card in the Paystack dashboard. The user sees a failed top up with no message (open UX decision for Adebayo: add a push or not).
- **Script:** on a server run `docker exec -e PYTHONPATH=/app <api container> python scripts/apply_anchor_book_transfer.py <transfer id>` (without `PYTHONPATH` it fails at import, exit 1; locally `poetry run python scripts/...`). It is a dry run by default; `--apply` writes, only for a `COMPLETED` Master -> active-account transfer with no outbox row. Exit codes: 0 dry run, applied or already applied; 1 not found; 2 refused; 3 an outbox row already matches; 4 race lost (run again); 5 `--apply` ran but did not apply (outcome printed).
- **Test user 1's ₦500 (staging):** transfer `17963092402241539-anc_trsf`, 50,000 kobo, source = our sandbox probe deposit account (the dashboard "Simulate Transfer" button), not Master. Under strict L12 the script refuses it. Decision (Adebayo 2026-12-03, "(a) Master only"): acknowledged staging-only drift (drift `ecf375be`); no exception.

## Phase 5 updates (2026-12-08, see `2026-12-08-anchor-phase5-p2p.md`)
- The one minute sweep also covers user to user `transfer` rows, lookup only (it never creates a transfer), and revisits failed `transfer` rows for 24 h like failed purchase debits; a late `COMPLETED` is booked through the P2P commit.
- The reconciler's in-flight skip (L13) now applies to the counterparty as well as the row's user: an account is skipped while it is either party of a `sending` row.
- A purchase is refused while the user has a P2P row in `sending` (purchase after purchase is unchanged; "Anchor's real-balance debit bounds it").
- The per-user money lock moved into a shared `_money_lock` used by purchases, clawbacks and P2P. On an unexpected exception it now rolls the DB session back before awaiting the Redis release.
- `anchor_money_out_enabled` also stops P2P send and request payment.

## Roll back
- **Stop purchases without a deploy:** the app setting above.
- **Code revert:** first drain: the admin list shows zero `queued`/`sending` rows, AND no purchase-debit row failed in the last 24 h is still unresolved (the revisit window). Then:
  - keep the `reward` / `reward_clawback` members of `TransactionType` (forward fix) or the reverted code cannot load those rows and history/admin lists 500;
  - a revert returns `anchor` wallets to phase 3 behaviour (mirror-only debits = drift, card top up open again), so pair it with `ANCHOR_ENABLED=false` or ship a hotfix;
  - do not downgrade the migration while rows exist. Completed movements stay: they are correct, uniquely keyed ledger entries.
- Paystack wallets are untouched by every step.

## Known gaps and follow-ups
- Found live (Task 11): the ops script shortens Anchor ids to their last 4 characters, so every account prints as `..._acc`; show more of the id (for example the last 8 digits before the suffix). The script also needs `PYTHONPATH=/app` in the container; a `sys.path` line or `python -m` would remove the footgun.
- Found live (Task 11): a purchase refused before money moves (402, and by code the 503/403/422/409 Anchor errors) still leaves a `failed` row in history without `paid_from`. Pre-existing behaviour (`_execute_bill` at `3be2fa8` marks it failed with reason `insufficient_balance_before_provider`), now documented in the FE guide; consider hiding these rows.
- ~~Paystack DVA inflows into an `anchor` wallet still credit the mirror.~~ Superseded by phase 7 (L11): a late DVA credit on a moved wallet is forwarded through Master to the user's Anchor account (`processing` tx plus a `dva_forward` book credit; the mirror is credited only on Anchor `COMPLETED`). See `docs/sop/2026-12-10-anchor-phase7-cutover.md`.
- Clawbacks: no code sets `clawback_pending` today, so the path is dormant. When live: an `anchor` referrer clawed back while the Paystack referee is short is recovered on a later sweep; a broke anchor referee makes one failed clawback tx per daily sweep.
- No DB unique constraint on refund-per-original (callers' row lock + final-state check is the guarantee). Add a partial unique index before prod.
- Pre-existing: on a provider permanent failure `transition(failed)` commits before the refund is staged; a crash in between leaves a failed tx with no refund. Follow-up.
- Race tests for webhook vs sweep vs script are sequential (stale sessions); the unique credit key and `SKIP LOCKED` claim are the guard.
- `GET /transfers?accountId=` exists (probe 7): add book transfers to the reconciler backstop.
- Production gate L16 unchanged: device smoke, live ₦10,000 inbound, one live ₦100 bill and one forced refund on a staff account, Anchor per-account limit raised, Master float, app release hiding card funding live in both stores.
- Deferred minors and their triage: ledger, "Final whole-branch Opus review" entry.

## Update 2026-12-09 (phase 6): fee rows
Phase 6 bank transfers charge a ₦10 fee (from the 4th bank transfer of the day) as a phase 4 purchase-style book debit, user to Master, with `BookPurpose.fee` on its own `transfer_fee` transaction. `_debit_locked` takes a `purpose`, and fee rows behave exactly like purchase rows in every sweep branch (`PURCHASE_LIKE`), including the late-debit refund. A fee is refunded by a separate `refund` transaction. The purchase in-flight guard also blocks while a NIP row is `sending`. See `docs/sop/2026-12-09-anchor-phase6-bank-out.md`.
