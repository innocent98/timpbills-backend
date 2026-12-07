# Anchor BaaS Phase 5: Timpbills-to-Timpbills transfers (free P2P by book transfer) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A user with an active Anchor account can send naira to another Timpbills user, free and instant, by finding them with their phone number or Timpbills account number, seeing a masked name, approving with the money-ops PIN token, and watching both balances move. Money moves at Anchor first (one book transfer, sender deposit account to recipient deposit account); `wallets.balance` for both users changes only after Anchor says `COMPLETED`, in ONE database transaction. Both people get a push and an email.

**Architecture:** Phase 4's outbox `anchor_book_transfers` and `AnchorMoneyService` carry it, with one new direction (`transfer`, user to user) and one new purpose (`p2p`). The send is **synchronous under the sender's Redis money lock** (exactly the purchase debit shape): checks, outbox row `sending` committed, `send_book_transfer_safely(max_attempts=1)`, on `COMPLETED` one commit that debits the sender mirror, credits the recipient mirror, creates the recipient's transaction row and marks both transactions `success`. An unknown outcome leaves the sender transaction `pending` and the existing one-minute sweep resolves it by looking the reference up (never re-sending). Staging gets no `book.transfer.*` webhook for API-initiated book transfers, so confirmation = the synchronous response + the sweep (same as phase 4). Recipient lookup is a separate, rate-limited, PIN-less endpoint that returns a short-lived signed `recipient_ref`; the send endpoint takes only that ref, so the sender can never pay someone other than the person whose masked name they saw.

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery beat (existing `settle_anchor_book_transfers`), Redis (lock, lookup counters), `app/integrations/anchor/` (no client change expected), pytest. Flutter: Riverpod, freezed, Dio, go_router, design-system components.

**Spec:** `/Users/adebayovictor/Documents/mobile/timp/docs/specs/2026-12-01-anchor-baas-design.md` sections 2 (anti-goals), 3 (D4, D8, D11), 5.1, 5.5, 5.6 (the one shared daily total), 7 (no PII in logs), 8 (notifications), 10 phase 5, 12. Spec 5.9 and 5.10 card bits are superseded by phase 4 (L2). Evidence: `timp/docs/research/2026-12-01-anchor-api-notes.md` section 7 (book transfer, free, limits apply, `TRANSFER_LIMIT_EXCEEDED`); phase 4 probes `timp/docs/research/anchor-sandbox-captures/2026-12-04-phase4/README.md` (POST returns 201 even when `FAILED`; unknown transfer 404; **references must be lowercase**; frozen source gives `FAILED ACCOUNT_FROZEN`); phase 4 SOP `docs/sop/2026-12-04-anchor-phase4-money-out.md`; phase 4 FE guide (real shapes, error envelope, 402 `INSUFFICIENT_BALANCE`) `docs/fe-integration-guide-anchor-money-out.md` (on branch `docs/anchor-phase4-fe-guide`); phase 4 plan `docs/superpowers/plans/2026-12-04-anchor-phase4-money-out.md` (format and L-numbering style followed here).

> **STATUS: REVISING (2026-12-07 21:20 WAT).** Adebayo approved the defaults, then changed N1, N4, N5, N10 (DECIDED rows below) and asked for N7, N8, N9 to be explained before answering. Not approved for build until those three are answered and the tasks below are updated to match.

## Decisions needed from Adebayo (NEEDS ADEBAYO)

Each has a recommended default. If he answers "defaults", the plan is built as written. None blocks Task 0 to Task 3.

| # | Decision | Recommended default | Why |
|---|---|---|---|
| N1 | **P2P limits** | **DECIDED (Adebayo 2026-12-07):** tier 2 ₦100,000 per transfer, ₦200,000 per day; tier 3 ₦5,000,000 and ₦5,000,000; minimum ₦50. | Changed from the tier page's ₦200k per transaction. The tier page copy in the app must show ₦100k per transfer for tier 2. |
| N2 | **Does P2P count toward the one shared daily total** (with bank transfers in phase 6)? | **Yes**, one shared daily total across P2P and bank transfers; bills and gift cards do not count. | Spec 5.6, and it is the safer AML posture. Phase 5 builds the counter so phase 6 only adds its own transaction type to the list. |
| N3 | **Recipient identifier types** | **Phone number and Timpbills account number** (the Providus NUBAN). **No "Timpbills tag"**: the `users` table has no tag or username column, and adding one is its own feature (uniqueness, reserved words, change rules). | Spec 5.5 says "phone number or Timpbills account number". The brief's "tag" does not exist in the data model. Say if you want tags and it becomes a separate phase. |
| N4 | **Name shown** | **DECIDED (Adebayo 2026-12-07): the full name is shown** (from the BVN-verified name), to the sender before PIN and to the recipient on the receipt. | Matches OPay. Enumeration risk (a stranger typing phone numbers sees full names) is carried by the lookup throttles and the identical 404 (L4), which stay. `mask_name` becomes `display_name`; tests that assert masking change to assert the full verified name and still no phone, account number or id. |
| N5 | **Narration** | **DECIDED (Adebayo 2026-12-07): optional narration on every transfer** (P2P now, bank transfers in phase 6). Proposed rules (lead): optional, max 100 characters, plain text, trimmed, control characters stripped, shown to both sides in history, receipt and the recipient's push; stored in tx `meta.narration`. Sent to Anchor as part of the book transfer `reason` only if Task 0 shows the length fits; otherwise kept on our side only. Never logged. | Abuse channel is handled by N10 reporting. |
| N6 | **Receiving without an Anchor account** (no BVN, or still on Paystack mode before the phase 7 migration) | Cannot receive. The sender sees one neutral message: "We could not find a Timpbills account that can receive money with these details." No "pending claim", no "this user has not activated their account" (which would confirm that a phone number belongs to a Timpbills user). | Spec D4 says no BVN means no receiving. Spec 5.5 wanted a clear "not activated yet" message; that leaks membership of an arbitrary phone number, so I propose the neutral one for all not-reachable cases. Your call if you prefer the spec wording during migration only. |
| N7 | **Request money** ("ask a friend to pay me") | **Out of scope.** | Needs its own inbox, states, notifications and abuse rules; spec lists no such feature. |
| N8 | **Recipient already at their balance cap** (tier 2 holds at most ₦500,000) | **Refuse the send before any money moves** with the neutral "This account cannot receive that amount right now." The mirror credit still uses `OverCapPolicy.LOCK` for the race where the cap is crossed after the check. | Anchor cannot refuse a landed book transfer, and landing money on a capped user spend-locks their wallet (phase 3 behaviour). Refusing up front is kinder than locking a stranger's wallet. Alternative: allow and lock (matches inbound bank transfers). |
| N9 | **Can people find me by phone?** (discoverability setting) | **Always findable by phone and account number, no setting**, masked name only, rate limited. | Same as every Nigerian wallet; a toggle is a settings screen plus a support burden. A per-user "hide me" switch can follow. |
| N11 | **A second active Anchor user on staging** (needed by Task 0, 11 and 12) | **One-off, staging-only DB link of test user 2 to sandbox probe B's existing Anchor customer and deposit account** (`wallets.provider = anchor`, an `AnchorAccount` row `active` pointing at probe B), done by a dry-run-first script, `--apply` only on Adebayo's own yes. | Found by the lead 2026-12-07: Dojah's sandbox returns one fixed identity for every BVN typed, and the alias SOP (`docs/sop/2026-12-03-dojah-sandbox-bvn-alias.md`) stores that returned BVN, so a second user through the real BVN flow fails `bvn_in_use` (by design, as in prod). Alternatives: ask Dojah for a second sandbox identity (slow, may not exist); a staging-only bypass of the uniqueness check (rejected: code path that must never ship). |
| N10 | **Mistaken or suspicious transfers** | **DECIDED (Adebayo 2026-12-07): no automatic recall, but the sender can report a transfer** from its detail page ("Report a problem": reason wrong person / wrong amount / other, optional note). Creates a `transfer_reports` row and an admin alert; ops follow up and any reversal needs the recipient's consent (manual book transfer). Recipient can also report a received transfer (e.g. abusive narration). Proposed new task: backend model + `POST /transactions/{reference}/report` + admin list; mobile button + sheet. | A report does not freeze or move money. |

## Lead's calls in this plan (proposals, to approve)

| # | Call | Why |
|---|---|---|
| L1 | **Gating.** P2P needs the sender AND the recipient to have `wallets.provider == anchor` and an `AnchorAccount.status == active`. It honours the global `ANCHOR_ENABLED` and the phase 4 app setting `anchor_money_out_enabled`, plus its own app setting `anchor_p2p_enabled` (default true when absent, set with SQL like phase 4's switch). Off means 503 `PAYMENTS_UNAVAILABLE` (existing code and copy), no money moves. Paystack wallets cannot use P2P (the endpoints answer 409 `ACCOUNT_NOT_READY`). | One more switch so ops can stop P2P without stopping bills. Spec 5.5 forbids a cross-mode path. |
| L2 | **Data model: reuse the phase 4 outbox, two transaction rows.** `BookDirection.transfer` (user to user) and `BookPurpose.p2p` are added. `anchor_book_transfers` gains `counterparty_user_id` (FK users, nullable) and `recipient_transaction_id` (FK transactions, nullable, set at completion). One outbox row per P2P, keyed on the **sender's** transaction (`unique(transaction_id, direction)` still holds). New `TransactionType.p2p_sent` (sender, debit, created `pending` with the request) and `p2p_received` (recipient, credit, **created only when Anchor says `COMPLETED`**, directly `success`, in the same commit as the mirror moves, so a recipient never sees a half-done row). Sender tx `meta`: `recipient_name` (masked), `counterparty_reference`, `paid_from: "anchor"`. Recipient tx `meta`: `sender_name` (masked), `counterparty_reference`. | One outbox, one sweep, one `settle` path: no second reconciliation machinery. The recipient row appearing only on success means no recipient-side refunds, ever. |
| L3 | **References.** Sender tx reference from `new_transaction_reference(user_id, prefix="TMPT")`; recipient tx reference prefix `TMPI`. Anchor base reference is `book_reference(tx.reference, transfer)` = lowercased `<ref>-t`, then `-a<n>` from the safe sender (Anchor rejects uppercase, probe 13; column is 64 chars, ours is about 33). The reason sent to Anchor is the fixed text `Timpbills transfer <ref>`: no user text, no names. | Same reference discipline as phase 4. Names never leave our system. |
| L4 | **Lookup is `POST /api/v1/transfers/p2p/lookup`** (POST so the phone number or account number is not in a URL or access log), auth `require_full_auth_gates`, **no PIN token**, body `{"type": "phone" \| "account_number", "value": "..."}`. Success returns the masked name and a signed `recipient_ref`. **Every failure that is not the caller's own mistake returns the same 404 `RECIPIENT_NOT_FOUND`** (no such user, deleted or inactive, no Anchor account, not active, Paystack wallet, the caller's own number). Throttles (Redis, per sender): 20 lookups per minute, 100 per day, and a hard lock for one hour after 10 misses in an hour (429 `LOOKUP_LIMIT`). Logs record outcome and sender id only, never the searched value or the recipient. | Anti-enumeration (spec anti-goal 7 spirit: no PII leaks). The caller's own number returns the same 404 so the endpoint is not an oracle for "is this mine". The send endpoint adds its own explicit self check as the real guard. |
| L5 | **`recipient_ref`** is a short-lived signed token (existing `app.core.security` JWT helpers, scope `p2p-recipient`, `sub` = sender id, claim `rid` = recipient user id, 10 minute expiry, bound to the sender so it cannot be forwarded). The send endpoint resolves the recipient only from it. Expired or wrong sender: 400 `RECIPIENT_EXPIRED` "Search for the person again." | The user the app showed is provably the user paid; the send endpoint never takes a phone number, so it cannot be used to probe numbers without the lookup throttles. Stateless: no Redis row to clean up. |
| L6 | **Send flow (synchronous, mirrors the purchase debit).** `POST /api/v1/transfers/p2p`, headers `Idempotency-Key` + `X-Pin-Token`, body `{recipient_ref, amount}`. Order: auth gates, kill switches, idempotency acquire, resolve ref, self refusal, recipient re-validation (still active, still on Anchor, N8 cap check), then **inside the sender's Redis lock** `anchor:money:<sender>` (the phase 4 key, so a purchase and a P2P from one user never race): spend-lock check, amount bounds, N1 limit check (L9), mirror pre-check (`balance >= amount`, else 402 `INSUFFICIENT_BALANCE`, no Anchor call), create sender tx `pending` + outbox row `sending` committed, `send_book_transfer_safely(sender deposit, recipient deposit, max_attempts=1)`. `COMPLETED`: ONE commit (see L7). | Same proven shape as `debit_for_purchase`; the lock makes the balance and limit checks meaningful. |
| L7 | **One DB transaction after `COMPLETED`.** Lock both wallet rows `SELECT ... FOR UPDATE` in ascending `user_id` order (no deadlock between two people paying each other), `WalletService.debit(sender, key="anchor_bk:<id>:out", commit=False)`, `WalletService.credit(recipient, OverCapPolicy.LOCK, key="anchor_bk:<id>:in", commit=False)`, create the recipient tx `success`, two `Payment(provider="anchor")` rows (`anchor_bk:<id>:out` on the sender tx, `:in` on the recipient tx), sender tx `success`, outbox `completed` with `recipient_transaction_id`, commit. Either everything lands or nothing does; the keys make a replay (sweep, webhook) a no-op. Pushes and emails go out after the commit. | Spec 5.5 literally: mirror debit and credit in one DB transaction after `COMPLETED`. Suffixed keys because phase 4's key space is one per transfer id. |
| L8 | **Unknown outcome, and the "one unresolved send" guard.** Create timed out and the lookup cannot see it, or Anchor says `PENDING`: sender tx stays `pending`, row `sending`, response is the pending placeholder (HTTP 200, `status: "pending"`), nothing mirrored. The sweep looks the reference up (never creates): `COMPLETED` -> **finish the P2P** (L7 commit), because the money already sits with the recipient at Anchor and the mirror must follow, so unlike a purchase (phase 4 L6) it is **not** refunded; absent or `FAILED` after 2 minutes -> sender tx `failed`, nothing moved. While a sender has a P2P outbox row in `sending` (or an unresolved purchase row), a **new** send or purchase from that sender returns 409 `TX_IN_FLIGHT`. | Prevents the nightmare: user sees "pending", taps again with a new Idempotency-Key, both land (double payout, an anti-goal). Completing a late P2P is the only outcome that matches Anchor's books without a second user-to-user transfer. |
| L9 | **Shared daily limit service** `app/services/outbound_limit_service.py`: `check(user, amount) -> None \| raises LimitExceeded(kind)`. Per-transaction and daily caps from a tier table (N1). The daily total is the sum of `amount` of the user's transactions of the types in `COUNTED_TYPES = (p2p_sent,)` (phase 6 appends `bank_transfer`) in status `pending`, `processing` or `success` since local midnight Africa/Lagos. Called inside the money lock, so two simultaneous sends cannot both pass. Errors: 422 `TRANSFER_LIMIT_EXCEEDED` with `details {"limit": "per_transaction" \| "daily", "remaining": "<naira>"}` and copy below. Failed sends do not count. | Spec 5.6: "One shared daily total", enforced server side (today display-only). The counter is derived from ledger rows, so there is no second number to drift. |
| L10 | **Failure mapping** (sender side, nothing moved in every row): own account frozen (`AnchorAccount.status == frozen` or Anchor `ACCOUNT_FROZEN`) -> 403 `ACCOUNT_FROZEN` (existing copy); Anchor `ACCOUNT_FROZEN_DESTINATION` or the recipient failing re-validation -> 422 `RECIPIENT_UNAVAILABLE` (neutral copy); Anchor `INSUFFICIENT_BALANCE` while the mirror said enough -> 402 `INSUFFICIENT_BALANCE` + ERROR `anchor_mirror_above_available`; `TRANSFER_LIMIT_EXCEEDED` from Anchor (its own per-account limit) or any other `FAILED` reason -> 422 `PAYMENT_DECLINED` (existing copy), reason logged; Anchor unreachable before anything was sent -> 503 `PAYMENTS_UNAVAILABLE`; send to self -> 422 `CANNOT_SEND_TO_SELF`. | One message per thing the user can act on; reuses phase 4's codes and copy where they exist, so the app's error mapper already knows them. |
| L11 | **Reconciliation and webhooks.** (a) The reconciler's in-flight skip (phase 4 L13, a `sending` row) now applies to **both** `user_id` and `counterparty_user_id`, otherwise a recipient mid-transfer shows Anchor above the mirror and the sender shows the mirror above Anchor (false `anchor_drift_overcredit`). (b) `anchor_book_events._matches_row` gets a `transfer` branch: parties must be exactly (sender deposit, recipient deposit); anything else stays ERROR `anchor_book_unmatched`, no money. (c) A `book.transfer.*` webhook (if one ever arrives) only prompts the fetch, then `settle(row)`, as phase 4. (d) The sweep treats `transfer` rows as **lookup-only** (never creates), like a purchase debit, and the sweep's "too young" grace applies. (e) The reconciler still never debits or credits a difference. | Without (a) and (b) phase 4's safety nets would raise false alarms on, or refuse to settle, every P2P. |
| L12 | **"Send to a bank account number that is a Timpbills account" is PHASE 6, not phase 5.** The bank flow (bank list, name enquiry, preview with fee and free-left counter) is phase 6's whole screen set; building a half of it here would duplicate it. Phase 5 delivers the reusable piece: `P2PRecipientService.resolve_by_account_number(account_number)` (active Anchor deposit account of ours, used by lookup type `account_number`). Phase 6 calls it first: if the typed bank account number (any bank code Anchor uses for Providus, 000023) is one of ours, route as a free book transfer through `AnchorMoneyService.send_p2p` instead of NIP. Until then a user who types a Timpbills number into a bank flow cannot, because there is no bank flow yet. | Avoids two UIs for one concept; phase 6 plan gets this as a stated requirement (put in the checklist under phase 6). |
| L13 | **Notifications.** New `NotificationEvent.p2p_sent` and `p2p_received`, category `transaction_alerts`, push + email for both sides (spec section 8), templates registered next to `anchor_money_received` (`_EMAIL_TEMPLATES` / `_PushCopy` in `notification_service.py`). Sent by the one code path that commits the L7 transaction, after the commit, via `dispatch_delay` (a failed send never undoes money). Names are the masked names; amounts are naira strings; **no dashes** in any copy. Exact copy below. A late completion (L8) sends the same pushes at completion time. | Reuses the phase 3 and 4 pattern ("sent after the commit that makes it true"). |
| L14 | **Mobile.** Entry: a "Send" action on the balance card (next to "+ Fund") and a "Send to Timpbills" tile at the top of All services, **shown only when `GET /wallet` says `provider == "anchor"`** (absent means paystack, hidden). Flow: recipient page -> amount page -> full-width confirm sheet -> existing PIN prompt (the PIN-token interceptor handles it; `/transfers/p2p` is added to `kMoneyPathSuffixes`, `/transfers/p2p/lookup` is not) -> status page (success, processing, failed). Feature folder `lib/features/transfers/`. No contacts picker, no recent recipients list in v1 (follow-up). | Smallest flow that matches the OPay-influenced style; the PIN window means most sends need no extra prompt. |
| L15 | **Production stays off** (`ANCHOR_ENABLED`) until: device smoke passes on staging; a live ₦100 P2P between two staff Anchor accounts is verified against Anchor's own transaction list; Anchor's per-account book transfer limits are confirmed to match N1 (Adebayo arranges them with Anchor, as phase 4's L16); and the app release carrying this phase is live in both stores (an old app has no Send button, which is safe, but the FE guide's error codes must exist in the release before it is advertised). | Carries the phase 4 gate forward. |

### Exact user-facing copy (no dashes)

| Where | Text |
|---|---|
| 404 `RECIPIENT_NOT_FOUND` | "We could not find a Timpbills account that can receive money with these details." |
| 422 `RECIPIENT_UNAVAILABLE` | "This account cannot receive that amount right now." |
| 400 `RECIPIENT_EXPIRED` | "Search for the person again." |
| 429 `LOOKUP_LIMIT` | "Too many searches. Please try again later." |
| 422 `CANNOT_SEND_TO_SELF` | "You cannot send money to yourself." |
| 422 `TRANSFER_LIMIT_EXCEEDED` per transaction | "The most you can send at once is ₦{limit}." |
| 422 `TRANSFER_LIMIT_EXCEEDED` daily | "You can send ₦{remaining} more today." (and when 0: "You have reached your daily sending limit.") |
| 422 `AMOUNT_TOO_LOW` | "The least you can send is ₦50." |
| 409 `ACCOUNT_NOT_READY` | "Sending is not available on your account yet." |
| Reused, unchanged | 402 `INSUFFICIENT_BALANCE`, 403 `ACCOUNT_FROZEN`, 422 `PAYMENT_DECLINED`, 503 `PAYMENTS_UNAVAILABLE`, 409 `TX_IN_FLIGHT` (phase 4 copy) |
| Sender push | title "Money sent", body "₦{amount} sent to {recipient}. New balance ₦{balance}." |
| Recipient push | title "Money received", body "₦{amount} from {sender}. New balance ₦{balance}." |
| Pending (status page) | title "Sending", body "Your transfer is being confirmed. You do not need to send it again." |
| Confirm sheet | rows "To", "Amount", "Fee" value "Free"; button "Send ₦{amount}" |
| Recipient page helper | "Enter a phone number or a Timpbills account number." |

## Global Constraints

- Backend branch **`feature/anchor-phase5-p2p`** off `origin/develop` (`4bf8d4f` or newer), worktree under `timp/.worktrees/anchor-phase5`; one PR to `develop`; **never merge** (the lead merges only on Adebayo's own "merge #N"). First commit on the branch: this plan. No `claude/` branch names anywhere. The plan itself currently sits on `docs/anchor-phase5-plan` (uncommitted; the lead commits it).
- Mobile: commits to `main` in `/Users/adebayovictor/Documents/mobile/timp/timpbills`, after the backend PR is open. Pull `main` first; the tree carries uncommitted `*.g.dart` churn that is not ours: never commit, stash or reset it.
- **No AI attribution anywhere**: no Co-Authored-By, no "Generated with", no session lines or links, in commits, PR bodies, comments. Every sub-agent brief says so.
- **Local checks only, never the full suite:** backend `poetry run ruff check app tests`, `poetry run ruff format --check` on touched files, `poetry run mypy app`, plus only the touched test files (`.venv/bin/pytest <files> --no-cov -q` with the CI env block); Alembic single head + upgrade/downgrade/upgrade round trip on a scratch Postgres (remove the container). Mobile `flutter analyze`, `dart format --set-exit-if-changed` on touched files, touched test files. **Never** the full suite, a shard, e2e, coverage or image scans on this Mac; CI runs them. A test run not finished in a few minutes is killed and left to CI. One heavy job at a time.
- Backend PRs target `develop`; mobile pushes to `main`. **Adebayo edits `.env.staging` himself** (no new env var is planned; switches are DB app-setting rows).
- Never the Android emulator. UI is eyeballed via headless PNG renders or ONE iOS simulator; the device smoke is on Adebayo's Android phone with the staging APK.
- Design-system components only (`AppText`, `AppButton`, `BrandTextField`, `context.semantic`); full-width bottom sheets; label-left, value-right rows; **no em or en dashes in any user-facing copy** (app, push, email) and none in new backend error messages.
- Never print, log, store or return secrets or PII: no phone numbers, account numbers, full names or searched values in logs, Sentry or error bodies; the masked name is the only name that leaves the server. Anchor bodies are never logged (type, ids, outcome, kobo only). Captures use placeholders.
- Amounts: Anchor integer kobo; `_kobo` helper and `Decimal` only, never floats.
- Docs: SOP `docs/sop/2026-12-08-anchor-phase5-p2p.md` (and update the phase 4 SOP where the sweep and reconciler rules change), ticks in `docs/checklist/master-build-checklist.md` (new phase 5 section; add the L12 note under phase 6), FE guide `docs/fe-integration-guide-anchor-p2p.md` **from live staging captures only**, gaps labelled inline.
- Reviews: Sonnet implements and runs per-task reviews; **per-task Opus review for Tasks 2, 3, 4 and 5** (lookup privacy, money, endpoint, sweep; Task 6 is Sonnet only); one Opus whole-diff review before the PR. At most 2 to 3 agents at once.

## Review Focus

1. Anchor `COMPLETED` but the process dies before the mirror commit: the sweep finds the row `sending`, looks it up, and finishes the P2P once (both mirrors, both pushes, no refund). (Task 3 `test_crash_after_anchor_completed_finishes_once`.)
2. Two sends between the same two users in opposite directions at the same moment: no deadlock, both complete or one cleanly fails (ordered wallet row locks). (Task 3.)
3. Sender double-taps with a different Idempotency-Key while the first is unresolved: second gets 409, one transfer at Anchor. (Task 3, Task 4.)
4. A stranger scripting lookups cannot learn who is on Timpbills beyond the throttles, and every non-hit is byte-identical. (Task 2.)
5. A Paystack wallet, a frozen account, a deleted user, the sender's own number: all refused with no Anchor call. (Tasks 2 and 3.)
6. The reconciler raises no false overcredit alarm for either party mid-transfer, and phase 4's purchase and refund paths are unchanged (touched test files green). (Task 5.)

---

### Task 0: Sandbox probes (builder, sandbox probe accounts and two staging test users; API key only)

**Files:** `timp/docs/research/anchor-sandbox-captures/2026-12-08-phase5/` (`NN-*.json` + `README.md`, scrubbed: no names, NUBANs last 4 only). Settles unknowns ourselves (spec D11), no asking Anchor.

Using probe accounts A and B (phase 4) and, where noted, two **staging test users** with active Anchor accounts (user 1 exists; the second is test user 2 linked to probe B per **N11**, NOT created through the BVN flow, which fails `bvn_in_use` on staging because the sandbox alias gives every user the same returned BVN). Until N11 is approved, run only the probe A to B bullets:
- [ ] Book transfer between two real user deposit accounts (not the probes), ₦100: same response shape as probe A to B? `reason` length limit and allowed characters (try our `Timpbills transfer <ref>`); reference length limit (try 64 chars).
- [ ] **Does either user's `transaction.created` or any `book.transfer.*` webhook reach staging for a user-to-user book transfer?** (read-only `webhook_events` query, lead's approval once, as phase 3 and 4). Expected from phase 4: no. If any arrive, record the payload; the plan does not depend on them either way.
- [ ] Per-account book transfer limits in the sandbox: read the account's limit fields if the API exposes them; try a ₦1,000,000 send only if a probe holds it without touching real money (phase 4 could not), to see whether `TRANSFER_LIMIT_EXCEEDED` is reproducible. If not, record "not probeable; parser treats unknown `failureReason` as `PAYMENT_DECLINED`" (already true).
- [ ] Frozen recipient: freeze B, send A to B: expect `FAILED ACCOUNT_FROZEN_DESTINATION` (cap 114-133 saw it); unfreeze B.
- [ ] Recipient balance effect: A's available drops and B's rises by exactly the amount, no fee, both read with `GET /accounts/balance/{id}`; and the transfer is visible in `GET /transfers?accountId=` for both accounts (feeds the reconciler follow-up).
- [ ] Concurrency: two simultaneous 100 kobo sends A to B with different references: both `COMPLETED` (shows Anchor does not serialise for us; the Redis lock must).
- [ ] README: facts table and consequences, as phase 4's. Tell the lead before Task 3 freezes the parser or the limit failure mapping.

### Task 1: Schema: transfer direction, p2p purpose, counterparty columns, tx types

**Files:**
- Modify: `app/db/models/_enums.py` (`TransactionType.p2p_sent`, `p2p_received`; `BookDirection.transfer`; `BookPurpose.p2p`), `app/db/models/anchor_book_transfer.py` (columns `counterparty_user_id`, `recipient_transaction_id`)
- Create: `alembic/versions/202612080001_anchor_p2p.py` (down_revision = current single head, `202612040001` unless develop moved)
- Test: `tests/db/test_anchor_book_transfer_p2p.py`

**Migration:** `ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'p2p_sent'` / `'p2p_received'`, `ALTER TYPE book_direction_enum ADD VALUE IF NOT EXISTS 'transfer'`, `ALTER TYPE book_purpose_enum ADD VALUE IF NOT EXISTS 'p2p'`, each in an autocommit block (pattern `202611270100_add_gift_card_tx_type.py:21`, as `202612040001_anchor_money_out.py`); `ALTER TABLE anchor_book_transfers ADD COLUMN counterparty_user_id uuid REFERENCES users(id) ON DELETE RESTRICT`, `recipient_transaction_id uuid REFERENCES transactions(id) ON DELETE RESTRICT`, index on `counterparty_user_id`, CHECK `(direction <> 'transfer') OR (counterparty_user_id IS NOT NULL AND counterparty_user_id <> user_id)`. Downgrade drops the columns and the check and leaves the enum values (noted, as phase 4).

- [ ] **Step 1:** Failing tests: `test_transfer_row_requires_counterparty`; `test_counterparty_cannot_equal_user`; `test_one_transfer_row_per_sender_tx`; `test_non_transfer_rows_unchanged` (phase 4 rows still insert with no counterparty); `test_new_enum_members_present`.
- [ ] **Step 2:** `.venv/bin/pytest tests/db/test_anchor_book_transfer_p2p.py --no-cov -q`. Expected: FAIL.
- [ ] **Step 3:** Implement; `poetry run alembic heads` shows one head; upgrade, downgrade, upgrade on a scratch Postgres; remove the container. Also check that every place that enumerates `TransactionType` (admin lists, `transaction.py` schemas, tx filters) still serialises the new members: grep `TransactionType` under `app/` and list the touched ones in the ledger.
- [ ] **Step 4:** Run, plus `tests/db/test_anchor_book_transfer_model.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): transfer direction and p2p transaction types`.

### Task 2: Recipient lookup (privacy first)

**Files:**
- Create: `app/services/p2p_recipient_service.py` (`resolve_by_phone`, `resolve_by_account_number`, `mask_name`, `issue_ref`, `read_ref`, throttle helpers), `app/schemas/transfers.py` (`P2PLookupRequest`, `P2PLookupResponse`), `app/api/v1/endpoints/transfers.py` (router prefix `/transfers`, lookup route; Task 4 adds the send route), register in `app/api/v1/api.py` next to `gift_cards`
- Modify: `app/api/deps.py` (`get_p2p_recipient_service`), `app/core/security.py` only if a scoped short-lived token helper is missing (reuse `create_access_token(subject, extra, expires_in)` with `extra={"scope": "p2p-recipient", "rid": ...}`; decode with `decode_token` and check scope and sub)
- Test: `tests/services/test_p2p_recipient_service.py`, `tests/api/test_p2p_lookup.py`

**Interfaces (produces):**
- `P2PLookupRequest`: `type: Literal["phone", "account_number"]`, `value: str` (phone normalised with `app.utils.phone.normalize_to_e164`; account number exactly 10 digits).
- Response 200: `{"recipient_ref": "<signed token>", "name": "Ade O.", "expires_in": 600}`. Nothing else: no phone, no account number, no user id, no bank.
- `mask_name(full_name) -> str`: first token title-cased, plus last token initial and a full stop (`Ade O.`); a single-token name shows the token only; empty falls back to "Timpbills user".
- A candidate is reachable only if: user `is_active`, `deleted_at IS NULL`, `anonymized_at IS NULL`, wallet `provider == anchor`, `AnchorAccount.status == active`, and it is not the caller. Everything else collapses to the one 404 (L4).
- Throttles (Redis counters, as other limiters in the repo; on a Redis outage the lookup fails closed with the existing generic 503, because failing open would defeat the throttle): per sender 20 per minute (slowapi `per_user_or_ip` plus a Redis counter), 100 per day, 10 misses per rolling hour then 429 `LOOKUP_LIMIT` for one hour. A hit does not reset the miss counter.

- [ ] **Step 1:** Failing tests: `test_lookup_by_phone_returns_masked_name_and_ref`; `test_lookup_by_account_number`; `test_response_has_no_phone_account_or_ids`; `test_all_not_reachable_cases_identical_404` (unknown number, deleted user, inactive, no anchor account, account not active, paystack wallet, own number: same status, same body bytes); `test_phone_normalisation_variants_same_user`; `test_mask_name_variants` (one name, three names, lowercase, unicode); `test_ref_is_bound_to_sender_and_expires` (other sender: rejected; after expiry: rejected); `test_lookup_rate_limits_per_minute_and_day`; `test_ten_misses_locks_for_an_hour_and_hit_does_not_reset`; `test_redis_down_fails_closed`; `test_lookup_never_logs_value_or_recipient` (caplog); `test_lookup_requires_full_auth_gates`; `test_no_pin_token_needed`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/api/test_anchor_account_endpoints.py` (router registration untouched). Expected: PASS.
- [ ] **Step 5:** Commit `feat(transfers): recipient lookup by phone or account number with masked name and throttles`.
- [ ] **Step 6:** Opus review (privacy: enumeration, oracle behaviour, log hygiene).

### Task 3: `AnchorMoneyService.send_p2p`, shared limits, late completion

**Files:**
- Create: `app/services/outbound_limit_service.py` (L9, N1 tier table, `COUNTED_TYPES`)
- Modify: `app/services/anchor_money_service.py` (`send_p2p`, `_complete_p2p`, `_finish` and `_settle_claimed` transfer branches, `book_reference` suffix `t`, `PURCHASE_GRACE` grace and lookup-only for `transfer`), `app/services/transaction_service.py` (`create_p2p_pair` helpers or two small creators: sender `pending`, recipient `success`), `app/services/wallet_service.py` only if a "lock two wallets in order" helper is needed (`lock_wallets(user_ids)`), `app/services/anchor_money_errors.py` (`LimitExceeded`, `RecipientUnavailable`, `SelfTransfer`)
- Test: `tests/services/test_anchor_money_service_p2p.py`, `tests/services/test_outbound_limit_service.py`

**Interfaces:**
- `async def send_p2p(self, *, sender_id: UUID, recipient_id: UUID, amount: Decimal, idem_key: str | None) -> P2PResult` where `P2PResult(outcome: completed | pending | failed, tx_reference, code | None)`. Implements L6 to L8 and L10 inside the lock: spend-lock check, `OutboundLimitService.check`, mirror pre-check, both deposit account ids (missing or not `active` -> `RECIPIENT_UNAVAILABLE` / `ACCOUNT_NOT_READY`), in-flight guard (L8), then create tx + outbox row, send, complete.
- `_complete_p2p(row_id, sender_tx_id, result)`: the single L7 commit; raises `BookRaceLost` / returns `already_applied` exactly like `_complete_purchase_debit`; on `InsufficientBalance` at the sender mirror (mirror stale after Anchor completed) mark the row with `last_error="mirror_short"`, ERROR `anchor_mirror_debit_short`, outcome pending (ops, same as phase 4); never credits the recipient without the sender debit, never the reverse.
- The sweep's `settle` for a `transfer` row: lookup only; `COMPLETED` -> `_complete_p2p` (late completion, outcome `late_completed` is NOT used: it finishes as `completed`); absent or `FAILED` after 2 minutes -> row `failed`, sender tx `failed` reason `anchor_p2p_not_sent`; still `PENDING` -> leave and re-check.
- Notification calls are made by the caller of the commit after it returns (Task 6 wires them), via a helper `notify_p2p_completed(sender_tx_id)` that is safe to call twice (it only sends when the outbox row carries no `notified` marker; implement the marker in `meta` of the recipient tx, set in the same commit).

- [ ] **Step 1:** Failing tests (FakeAnchorClient, SQLite, fakeredis): `test_send_completes_moves_both_mirrors_once`; `test_sender_and_recipient_rows_and_payments` (types `p2p_sent` / `p2p_received`, meta masked names, two Payment rows with the `:out` / `:in` keys, outbox `completed` with `recipient_transaction_id`); `test_references_lowercase_and_no_names_in_reason`; `test_insufficient_mirror_no_anchor_call`; `test_per_transaction_limit_by_tier`; `test_daily_limit_counts_pending_and_success_not_failed`; `test_daily_total_resets_at_lagos_midnight`; `test_limit_checked_inside_lock_two_sends_cannot_both_pass`; `test_amount_below_minimum`; `test_self_transfer_refused`; `test_recipient_not_active_refused_no_anchor_call`; `test_recipient_over_cap_refused_n8`; `test_recipient_cap_crossed_in_race_locks_not_rejects` (mirror credit LOCK); `test_frozen_sender_failed_account_frozen`; `test_frozen_destination_maps_recipient_unavailable`; `test_anchor_insufficient_but_mirror_enough_logs_error`; `test_unknown_outcome_pending_no_mirror_change`; `test_second_send_while_unresolved_is_tx_in_flight`; `test_sweep_completed_late_finishes_p2p_not_refund`; `test_sweep_absent_after_two_minutes_fails_sender_tx`; `test_crash_after_anchor_completed_finishes_once` (fake `after_record`); `test_opposite_direction_sends_no_deadlock` (ordered locks, assert lock order by user id); `test_key_collision_no_double_move` (replay of `_complete_p2p`); `test_kill_switches` (`ANCHOR_ENABLED`, `anchor_money_out_enabled`, `anchor_p2p_enabled`); `test_paystack_sender_or_recipient_refused`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/services/test_anchor_money_service.py`, `tests/services/test_wallet_service*.py`, `tests/services/test_transaction_service*.py`, `tests/services/test_bill_service_anchor.py` (named files only; phase 4 behaviour must not change). Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): free user to user transfers by book transfer with shared daily limits`.
- [ ] **Step 6:** Opus review (money path; Review Focus 1, 2, 3).

### Task 4: Send endpoint (idempotency, PIN token, errors)

**Files:**
- Modify: `app/api/v1/endpoints/transfers.py` (route `POST /transfers/p2p`), `app/schemas/transfers.py` (`P2PSendRequest {recipient_ref: str, amount: Decimal}`, `P2PSendResponse {reference, status, amount, recipient_name, created_at}`), `app/api/deps.py` (inject `AnchorMoneyService` via the phase 4 getter)
- Test: `tests/api/test_p2p_send.py`

**Behaviour:** Decorators as `purchase_gift_card`: `@limiter.limit("30/minute", key_func=per_user_or_ip)`, `Depends(require_idempotency_key)`, `Depends(require_full_auth_gates)`, `Depends(require_pin_token)`, `IdempotencyService.lookup_or_acquire` with a hash of `{recipient_ref, amount}` (a replay with the same key returns the cached response; a different body is 409 `IDEMPOTENCY_CONFLICT`; in flight returns 409 `TX_IN_FLIGHT`). The amount is a naira string with at most 2 decimals, `> 0`. Error mapping is the L10 table, using the exact copy above. 200 body on success: `{"reference": "...", "status": "success", "amount": "100.00", "recipient_name": "Ade O.", "created_at": "..."}`; on unknown outcome `"status": "pending"`. The idempotent cache never stores a `pending` that later resolves differently without the replay re-reading the tx: replay of a pending key returns the **current** tx status (read the sender tx), documented in the FE guide.

- [ ] **Step 1:** Failing tests: `test_send_success_200_shape`; `test_send_requires_idempotency_key_and_pin_token` (400 `IDEMPOTENCY_KEY_REQUIRED`, 401 `PIN_TOKEN_REQUIRED`); `test_replay_same_key_returns_same_and_moves_once`; `test_same_key_different_body_409_conflict`; `test_expired_recipient_ref_400`; `test_ref_from_other_sender_400`; `test_self_422`; `test_not_anchor_sender_409_account_not_ready`; `test_limit_errors_exact_copy_and_details`; `test_insufficient_402`; `test_frozen_403`; `test_unknown_returns_pending_200_and_replay_reads_current_status`; `test_kill_switch_503`; `test_error_bodies_never_contain_phone_account_or_full_name`; `test_no_dashes_in_new_copy`.
- [ ] **Step 2 to 4:** Run (FAIL), implement, run (PASS) plus `tests/api/test_gift_cards_anchor.py`, `tests/api/test_bills_anchor.py`.
- [ ] **Step 5:** Commit `feat(transfers): send money to a Timpbills user endpoint`.
- [ ] **Step 6:** Opus review (Review Focus 3, 5).

### Task 5: Reconciler, book webhook and admin awareness

**Files:**
- Modify: `app/services/anchor_reconcile_service.py` (L11a: skip an account while any `sending` row has it as `user_id` OR `counterparty_user_id`), `app/services/anchor_book_events.py` (`_matches_row` transfer branch; reference-matched transfer settled through `settle`), `app/services/anchor_events.py` (nothing new if the handler already dispatches by reference; confirm), `app/workers/tasks/anchor_tasks.py` (sweep includes `transfer` rows; no new task), `app/api/v1/endpoints/admin.py` and `app/services/admin_service.py` (outbox list shows `direction="transfer"`, `purpose="p2p"`, the masked counterparty id only; retry stays 409 `BOOK_TRANSFER_NOT_RETRYABLE` for transfer rows since the sweep only looks up; admin user detail `anchor.in_flight_transfers` counts both roles)
- Test: `tests/services/test_anchor_reconcile_p2p.py`, `tests/api/test_webhooks_anchor_book_p2p.py`, extend `tests/workers/test_anchor_book_sweep.py`, `tests/api/test_admin_anchor_book_transfers.py`

- [ ] **Step 1:** Failing tests: `test_reconcile_skips_recipient_while_row_sending`; `test_reconcile_skips_sender_while_row_sending`; `test_reconcile_no_false_overcredit_mid_p2p`; `test_book_event_matches_p2p_row_and_settles`; `test_book_event_wrong_parties_alerts_no_money` (a transfer with the right reference but swapped or foreign accounts: ERROR `anchor_book_unmatched`); `test_user_to_user_without_row_still_unmatched` (a dashboard user-to-user is still not credited, phase 4 L11c); `test_sweep_handles_transfer_rows_lookup_only` (never calls create); `test_admin_list_shows_transfer_rows_without_pii`; `test_admin_retry_transfer_row_409`.
- [ ] **Step 2 to 4:** Run (FAIL), implement, run (PASS) plus `tests/services/test_anchor_reconcile_service.py`, `tests/services/test_anchor_reconcile_in_flight.py`, `tests/api/test_webhooks_anchor_book.py`, `tests/workers/test_anchor_replay.py`.
- [ ] **Step 5:** Commit `feat(anchor): reconciler, book events and admin cover user to user transfers`.
- [ ] **Step 6:** Opus review (Review Focus 6).

### Task 6: Notifications (push and email, both sides) and receipts data

**Files:**
- Modify: `app/services/notification_service.py` (`NotificationEvent.p2p_sent`, `p2p_received`; category map; `_EMAIL_TEMPLATES`; `_PushCopy` copy; context builders), the email template files beside `anchor_money_received`'s (find with `grep -rn anchor_money_received app`; one template per event, text with the masked name, amount, new balance, reference), `app/services/anchor_money_service.py` (`notify_p2p_completed` called after the L7 commit by `send_p2p` and by the sweep)
- Test: `tests/services/test_notification_p2p.py`

- [ ] **Step 1:** Failing tests: `test_sender_push_copy_exact`; `test_recipient_push_copy_exact`; `test_both_get_email_events_queued`; `test_notify_after_commit_only` (a rolled back send sends nothing); `test_notify_twice_sends_once` (late completion by the sweep after the request path already notified); `test_notify_failure_does_not_undo_money`; `test_copy_has_no_dashes`; `test_notification_logs_rows_for_both_users`.
- [ ] **Step 2 to 4:** Run (FAIL), implement, run (PASS) plus the existing `tests/services/test_notification_service*.py` touched by the category map.
- [ ] **Step 5:** Commit `feat(notifications): push and email for money sent and received`.
- [ ] **Step 6:** Sonnet review only (copy and templating); Opus covers it in the whole-diff review.

### Task 7: Backend PR, Opus whole-diff review, SOP and checklist

- [ ] **Step 1:** Local checks (Global Constraints). Push `feature/anchor-phase5-p2p`, open the PR to `develop` (body: summary, N-answers as decided, L1 to L15, test list, "prod flag stays off", rollback; **no attribution**). One Opus review of the whole diff (Review Focus 1 to 6); fix; CI green on the pushed head; check the head branch name. Report to the lead with the PR link; do not merge.
- [ ] **Step 2:** SOP `docs/sop/2026-12-08-anchor-phase5-p2p.md` (what/why/how with the decisions table, files, verification, operate: the three switches, the throttles and how to read `LOOKUP_LIMIT`, the in-flight guard, what an unresolved `pending` P2P means and how the sweep settles it, the alerts reused from phase 4 plus the new log keys; roll back: set `anchor_p2p_enabled=false`, drain `sending` transfer rows before reverting, keep the enum values; follow-ups). Update the phase 4 SOP (sweep and reconciler rules now cover `transfer` rows) and the checklist (new phase 5 section with every task as a sub-item, the L12 requirement under phase 6).

### Task 8 (mobile): data layer, routes, money path, flag gating

**Files (under `timpbills/`):**
- Create: `lib/features/transfers/data/dto/p2p_lookup_request.dart`, `p2p_lookup_response.dart`, `p2p_send_request.dart`, `p2p_send_response.dart` (freezed + json), `lib/features/transfers/data/p2p_repository.dart` + `http_p2p_repository.dart` + `fake_p2p_repository.dart` + provider (the wallet feature's repository, fake and provider layout is the pattern), `lib/features/transfers/domain/p2p_error.dart` (maps `RECIPIENT_NOT_FOUND`, `RECIPIENT_UNAVAILABLE`, `RECIPIENT_EXPIRED`, `LOOKUP_LIMIT`, `CANNOT_SEND_TO_SELF`, `TRANSFER_LIMIT_EXCEEDED`, `AMOUNT_TOO_LOW`, `ACCOUNT_NOT_READY` to the server message; the phase 4 codes already map)
- Modify: `lib/core/network/money_paths.dart` (add `'/transfers/p2p'`; **not** the lookup path: `endsWith('/transfers/p2p')` does not match `/transfers/p2p/lookup`), `lib/core/routes/routes.dart` and `app_router.dart` (+ regenerated `.g.dart` only if the project regenerates it for this file: do not commit unrelated churn)
- Test: `test/features/transfers/p2p_dto_test.dart`, `test/core/network/money_paths_test.dart` (extend: send is a money path, lookup is not), `test/features/transfers/p2p_repository_test.dart`

- [ ] Steps: failing tests (DTO parse from the **captured** shapes once Task 11 exists; until then from the Task 4 test fixtures, flagged in the ledger) -> FAIL -> implement -> PASS -> `flutter analyze` -> commit `feat(transfers): p2p data layer and money path`.

### Task 9 (mobile): recipient, amount, confirm and status screens

**Files:** `lib/features/transfers/presentation/pages/p2p_recipient_page.dart`, `p2p_amount_page.dart`, `p2p_status_page.dart`, `widgets/p2p_confirm_sheet.dart`, `widgets/recipient_card.dart`, `controllers/p2p_flow_controller.dart` (Riverpod notifier: lookup, hold `recipient_ref` and masked name, send with one Idempotency-Key generated per attempt by the existing interceptor); Modify: `lib/features/dashboard/presentation/widgets/balance_card.dart` (a "Send" pill beside "+ Fund", only when the wallet `provider == 'anchor'`), `lib/features/dashboard/presentation/widgets/services_catalog.dart` (a "Send to Timpbills" entry, hidden unless anchor); Test: `test/features/transfers/p2p_recipient_page_test.dart`, `p2p_amount_page_test.dart`, `p2p_confirm_sheet_test.dart`, `p2p_status_page_test.dart`, `test/features/dashboard/balance_card_send_test.dart`.

**Behaviour (design-system only):**
- Recipient page: `BrandTextField` with a two-option segmented choice (Phone or Account number, using the existing segmented control), helper copy, `AppButton` "Continue". Lookup result appears as a `recipient_card` (masked name, label-left/value-right rows: "Name" / `Ade O.`). Errors show the server message under the field (404 neutral copy, 429 lock). No contacts access.
- Amount page: `AmountInput`, "Balance" row (value-right), the limit line when the server rejects (`TRANSFER_LIMIT_EXCEEDED` message verbatim), Continue disabled below ₦50 or above the balance (client hints; the server is the authority).
- Confirm sheet: full-width bottom sheet; rows "To", "Amount", "Fee" / "Free"; button "Send ₦{amount}"; tapping starts the send (the PIN interceptor shows the PIN prompt only when no valid pin_token is cached; **never add a per-transaction PIN**). Double taps are ignored while in flight.
- Status page: success (amount, masked name, reference, time, "Done" and "Share receipt"), **processing** ("Sending", exact copy above; polls `GET /transactions/{reference}` every 3 s for up to 2 minutes, then shows "Check history" without claiming failure), failed (server message; says "No money left your account" only for the codes whose copy already says so). Never offer a retry button that creates a second send while the first is `pending`.
- No dashes in any new string; eyeball headless renders or one iOS simulator.

- [ ] Steps: failing widget tests (segmented switch, lookup success and each error, confirm sheet width equals screen width, double tap sends once, pending polls then resolves, hidden for paystack provider) -> FAIL -> implement -> PASS -> `flutter analyze` -> eyeball -> commit `feat(transfers): send money to a Timpbills user screens`.

### Task 10 (mobile): history, receipts

**Files:** Modify `lib/features/transactions/domain/tx_display.dart` (`p2p_sent`: debit, title "Sent to {meta.recipient_name}"; `p2p_received`: credit, title "Received from {meta.sender_name}"; `pending` sender row shows "Sending"), `lib/features/transactions/presentation/widgets/shared/tx_detail_components.dart` (rows "To" / "From", method "Timpbills balance"), `lib/features/transactions/presentation/widgets/shareable_receipt_card.dart` (key fields for the two types); Test: extend `test/features/transactions/tx_display_test.dart` and the detail and receipt tests with fixtures copied from Task 11 captures.

- [ ] Steps: failing tests -> FAIL -> implement -> PASS -> commit `feat(transactions): sent and received transfers in history and receipts`.
- [ ] Final: push `main` after the backend PR is open; SOP `timpbills/docs/sop/2026-12-08-anchor-p2p-app.md` + checklist ticks; ledger `timp/docs/ledgers/2026-12-08-anchor-phase5-p2p/`.

### Task 11: Staging live journey, captures and FE guide (after the lead merges on Adebayo's word)

Needs two staging users with active Anchor accounts and balances (user 2 linked per N11; fund each with a sandbox dashboard transfer from probe A as phase 3 and 4 did).

- [ ] **Step 1:** Confirm staging is on the merge commit; both users `anchor`, mirror equals Anchor for each (no open drift).
- [ ] **Step 2:** Captures to `docs/fe-integration-captures/anchor-phase5-staging/` (placeholders for names, phones, NUBANs, tokens, scrubbed; README maps `[P5-nn]`): lookup by phone (200), lookup by account number (200), lookup miss (404, and the same body for an unknown number, a Paystack user and the caller's own number), lookup throttle (429 `LOOKUP_LIMIT`), send ₦100 success (request, response, both `GET /transactions/{ref}`, `GET /wallet` before and after for both users, outbox row, Anchor balances both sides), replay with the same Idempotency-Key (same body, one movement), 402 insufficient, 422 per-transaction and daily limit (set the test user's tier or send past the limit; capture `details`), 422 self send, 400 expired ref (wait 10 minutes or mint a short one in a test environment variable-free way: use a stale ref from earlier in the day), `notification_logs` rows for both users (push + email status), the reconcile pass `matched` for both accounts.
- [ ] **Step 3:** `docs/fe-integration-guide-anchor-p2p.md` from those captures only: what the feature is in app terms, every endpoint with real bodies and status codes, every error with exact strings, **field traps** (`name` is masked and is the only identity field; sender tx has `recipient_name` in `meta`, recipient tx has `sender_name`; `recipient_ref` expires in 10 minutes and is bound to the sender; the idempotent replay of a `pending` send returns the current status; `status: "pending"` is HTTP 200), state machine and polling cadence for `pending`, UX rules (never retry a pending send; never claim failure on timeout; hide Send unless `provider == "anchor"`; show the server message verbatim for limit errors), verification table. Mark **NOT verified live** with reasons: unknown-outcome/pending path (needs Anchor timing out; unit tested, optionally forced with the kill switch off for 503 only), `ACCOUNT_FROZEN` (needs freezing a real test user, only with Adebayo's yes), `RECIPIENT_UNAVAILABLE` for a frozen recipient (same), Anchor's own `TRANSFER_LIMIT_EXCEEDED` (Task 0 says whether probeable), recipient over cap (needs a tier 2 recipient near ₦500,000), any `book.transfer.*` webhook for P2P (none expected). PR on `docs/anchor-phase5-fe-guide` to `develop`.

### Task 12: Staging APK and device smoke (Adebayo, staging APK, Android phone)

The lead builds the staging APK only when asked (backend deployed to staging first). Needs two phones or two accounts: Adebayo's phone as user 1 and a second test account (second phone, or a second login on the same phone after signing out). Steps for Adebayo:
1. Sign in as user 1. Home shows "Send" next to "+ Fund". Sign in as a Paystack-mode user (if one exists): no Send button.
2. Tap Send, choose Phone, enter the second user's number, Continue. You see a masked name like `Ade O.` and nothing else. Try a made-up number: you see "We could not find a Timpbills account that can receive money with these details."
3. Enter your own number: same message as the made-up one.
4. Enter ₦100, Continue, confirm sheet shows To, Amount, Fee "Free", button "Send ₦100". Send (PIN only if the 5-minute window expired). Success screen with the masked name and a reference.
5. Your balance dropped ₦100; history says "Sent to Ade O." The second user's balance rose ₦100, history says "Received from ...", and their phone got a "Money received" push (and email) while yours got "Money sent".
6. Repeat with their Timpbills account number instead of the phone.
7. Try ₦10: "The least you can send is ₦50." Try more than your balance: the insufficient message, no money moves.
8. Tap Send twice quickly on the confirm sheet: only one transfer in history.
9. Lead checks: no open drift for either user, no `sending` rows in the admin outbox list.
Pass = all nine. Production stays off (L15).

## Migrations

One: `202612080001_anchor_p2p.py` (Task 1): `tx_type_enum` + `p2p_sent`, `p2p_received`; `book_direction_enum` + `transfer`; `book_purpose_enum` + `p2p` (all autocommit, irreversible on downgrade, noted); `anchor_book_transfers` + `counterparty_user_id`, `recipient_transaction_id` and the check. No data migration. No env changes (the new switch is an app setting row, default true when absent).

## Rollout

1. PR to `develop` -> CD deploys staging -> Task 11 -> Task 12.
2. Mobile release carrying Tasks 8 to 10 to both stores.
3. Production gate (L15): live ₦100 P2P between two staff accounts verified in Anchor's list, Anchor per-account book limits match N1 (Adebayo), the app release live. Then Adebayo flips `ANCHOR_ENABLED` in prod himself; the P2P switch `anchor_p2p_enabled` lets ops turn this one feature off without a deploy.

## Rollback

- **Stop P2P without a deploy:** app setting `anchor_p2p_enabled = false` (`INSERT INTO app_settings (key, value) VALUES ('anchor_p2p_enabled','false') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;`, effective within 60 s). Send returns 503 `PAYMENTS_UNAVAILABLE`; lookup keeps working (harmless) or can be left on; bills, refunds and rewards are untouched.
- **Code rollback:** first drain: admin outbox list shows zero `sending` transfer rows (the sweep resolves them within minutes while `ANCHOR_ENABLED` is on). Keep the new enum members in a forward-fix revert or the old code cannot load `p2p_*` rows and history or admin lists 500. Do not downgrade the migration while rows exist. Completed transfers are correct, uniquely keyed ledger entries and stay.
- Paystack wallets and phase 4 behaviour are untouched by every step.

## Risks

| Risk | Mitigation |
|---|---|
| Phone enumeration through lookup | Identical 404 for every non-hit, per-minute, per-day and miss-lock throttles, masked name only, no logging of values (Task 2, Opus review) |
| Double payout after a timeout | Lookup before any re-send (phase 4 primitive), `max_attempts=1`, one unresolved row blocks the sender (L8), idempotent endpoint |
| Mirror and Anchor disagree briefly for the recipient | Reconciler skip for both parties (L11a); one DB transaction for both mirrors (L7) |
| Anchor per-account book limits reject a legitimate send with an undocumented reason | Mapped to `PAYMENT_DECLINED`, reason logged; Task 0 probes what it can; Adebayo raises limits before prod (L15) |
| Recipient crosses their balance cap | Pre-check refusal (N8); `LOCK` fallback for the race, never a rejected landed credit |
| Wrong recipient (typo) | Masked name check before PIN; bound `recipient_ref`; no recall in v1 (N10) |
| Staging gets no `book.transfer.*` for API transfers | Not needed: sync response + sweep confirm; webhook only speeds settlement |
| One shared daily total drifts from the bank flow later | Derived from ledger rows by transaction type; phase 6 only appends its type to `COUNTED_TYPES` |
| Old app versions | They have no Send entry; nothing breaks. New error codes ship with the release (L15) |

## Sandbox unknowns, stated honestly

1. Anchor's per-account book transfer limits and their failure string in sandbox: probably not probeable (phase 4 could not); parser maps any unknown reason to `PAYMENT_DECLINED`. Settled only on live with Adebayo's limit arrangement.
2. Whether a user-to-user book transfer emits webhooks to staging: expected none (phase 4); Task 0 checks once. Correctness does not depend on it.
3. `reason` and `reference` length or charset limits beyond lowercase: Task 0 tries our exact strings; the 64 char reference column and fixed reason text keep us inside any plausible limit.
4. Late `COMPLETED` after an unknown outcome cannot be forced in the real sandbox; it is proved with the fake client (`after_record`) in Task 3 and labelled NOT verified live in the FE guide.
5. Real name and phone data in staging are sandbox identities; masking behaviour on real-world names (hyphens, single names, non-Latin) is unit tested only.

## Follow-ups (out of phase 5)

- Phase 6: route a typed bank account number that is one of ours as a free book transfer (L12), append `bank_transfer` to `COUNTED_TYPES`, fees and stamp duty.
- Recent recipients and contacts matching, payment notes (N5), request money (N7), Timpbills tags (N3), discoverability toggle (N9), in-app dispute or recall (N10).
- Reconciler backstop that lists book transfers per account (`GET /transfers?accountId=`, probe 7 of phase 4), now covering user-to-user as well.
- Admin console UI for P2P history per user (marketing repo).
- Phase 7: after the Paystack migration there are no `paystack` wallets to refuse; N6 wording then needs no migration exception.
