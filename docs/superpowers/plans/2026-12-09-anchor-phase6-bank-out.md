# Anchor BaaS Phase 6: bank transfers out (NIP) Implementation Plan

## Open questions for Adebayo (short list; full wording in the N table)

1. **N1** What counts toward the 3 free bank transfers a day? (Default: only transfers that went through or are still on their way. Failed or returned ones don't count, and Timpbills accounts reached through "To bank" don't count.)
2. **N2** When does "today" reset? (Default: midnight Lagos time, the same reset as the daily sending limit.)
3. **N3** What happens to a transfer stuck on "processing"? (Default: we never cancel it ourselves. The user sees "taking longer than usual" after 30 minutes, ops get an alert after 1 hour, and ops contact Anchor after 24 hours.)
4. **N4** The ₦50 stamp duty: what if the first live ₦10,000 transfer shows Anchor takes it differently from what we expect, or not at all? (Default: we copy exactly what Anchor does. If Anchor takes nothing on outgoing transfers, we stop charging it and remove the warning, and you check with the accountant.)
5. **N5** Saved recipients? (Default: no saved list. We show a "Recent" row built from your last successful bank transfers, the same way recent meters already work.)
6. **N6** What does the recipient see on their bank statement? (Default: your note if you wrote one, otherwise "Timpbills transfer". Anchor adds the sender's account name, and we can only confirm this on live.)
7. **N7** The first live transfers: who sends them, from which account, and to which bank account? (Default: you, from your staff Timpbills account, to your own bank account: ₦100 first, then ₦10,000. That is real money, about ₦10,150 including the fee and duty.)

---

## Lead 9 review (2026-12-08), amendments to the draft below

| # | Amendment | Why |
|---|---|---|
| R1 | **L20 changes: the staging simulator is a server-side script, not an HTTP route.** `scripts/simulate_nip_outcome.py <reference> successful|failed|reversed [--apply]` (dry run by default), run with `docker compose exec -T api python ...` like `anchor_link_staging_user.py`. It calls the same `settle_nip`, refuses unless `ENVIRONMENT` is a sandbox env AND `ANCHOR_BASE_URL` is the sandbox host, and stamps `meta.simulated = true`. Task 5 drops `admin_staging.py` and its route tests; it keeps `test_simulator_refuses_in_production_config` against the script entry point. | Staging has no admin account (creating one needs Adebayo's OK), and a script has no internet-facing surface at all. It also means less code. |
| R2 | **Task 12 (live proof) moves into phase 7's live-proof stage.** Prod has no staff-only switch today (`ANCHOR_ENABLED` is all or nothing). Phase 7 already needs live inbound, bill, P2P and bank checks between staff accounts before cut-over, so a staff allow-list gets built once there for all of them. Phase 6 closes on the staging simulator pass. | Avoids building a one-off prod gate in phase 6. N7 is still asked now so the money and the bank account are agreed early. |
| R3 | **N4 stays open until the live ₦10,000 transfer.** The build ships with `anchor_deducts` as the default. | The duty mode is one settings row, so the live result changes nothing in code. |
| R4 | Everything else (L1 to L24) is accepted as drafted. | The plan reuses phase 4 and 5 paths (book debit for the fee, P2P free routing, one settle function, pointer-only webhooks, no auto-refund of stuck transfers). |
| R5 | **Build amendments (builder, 2026-12-08, from Task 0 and reviews).** (a) Sandbox NIP settles COMPLETED within ~1 s and Anchor **debits** the amount at create (no hold); money model unchanged. (b) `SYSTEM_UNAVAILABLE` maps to 422 `BANK_UNAVAILABLE`. (c) `INVALID_ACCOUNT` gives **404** `BANK_ACCOUNT_NOT_FOUND` (the copy table), not 422 as L15 said. (d) The fee refund is a separate `refund` transaction (phase 4 refund pattern); the fee tx ends `failed`, not `refunded` (L5, L16). (e) Unknown bank code: 422 `BANK_NOT_SUPPORTED` "This bank is not supported." (f) A crash between the fee and the NIP row is cleaned by a sweep step (bank tx pending over 10 minutes with no NIP row: failed, fee refunded). (g) NIP return credits are excluded from inbound crediting (risk table). Ledger rulings R1-p6 to R6-p6. | Evidence in the Task 0 README and the review files. |


> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A user with an active Anchor account can send naira to any Nigerian bank account. The flow is: pick a bank, type the account number, see the account name from name enquiry, enter the amount and an optional note, then see a preview (fee, free transfers left today, stamp duty notice when the amount is ₦10,000 or more, and the total). They approve with the money-ops PIN token and get a status page. If the typed number is a Timpbills Anchor account, the app routes it as a **free book transfer** through the phase 5 P2P path, not NIP. Bank transfers and P2P share **one** daily limit. The first 3 bank transfers per user per day are free (we absorb Anchor's ₦50 NIP fee). From the 4th, each one costs ₦10. Stamp duty of ₦50 applies to transfers of ₦10,000 and above, the user pays it, and it shows as its own `levy` row.

**Architecture:** A new outbox table `anchor_nip_transfers` (one row per bank transfer), next to phase 4's `anchor_book_transfers`. The send is synchronous under the sender's Redis money lock (`anchor:money:<user>`, the phase 4 and 5 key). Inside the lock, in order:
1. Checks: spend lock, minimum, shared limit, mirror covers amount + fee + duty.
2. The fee, when there is one, moves first as a phase 4 style book debit from the user to Master on its own `transfer_fee` transaction. If the fee does not complete, nothing else happens.
3. Counterparty is fetched from cache or created once.
4. NIP create with `max_attempts=1`.

When Anchor answers `PENDING`, which means accepted and the amount is held, ONE commit does all of this: mirror debit of the amount, bank transfer tx `processing`, levy tx `processing` with its own ₦50 mirror debit (when the amount is ₦10,000 or more and the duty mode is `anchor_deducts`), and the NIP row `pending`.

The final state comes only from Anchor:
- `nip.transfer.successful` / `.failed` / `.reversed` webhooks are pointers only. Each one triggers a fetch of the transfer by id, then the single `settle_nip`.
- A beat sweep re-verifies `pending` rows as a backstop and looks up `sending` rows by reference, never re-creating them.
- On success: tx `success`, levy `success`.
- On failed or reversed: mirror credit of the amount (Anchor already released or returned it, so no Anchor movement), levy mirror credit back, and the fee refunded through the phase 4 refund credit outbox (Master to user). Every tx ends `refunded`, and the user is notified.

Staging cannot settle (sandbox NIP stays `PENDING` forever). A **staging-only simulator** endpoint feeds a synthetic result into the same `settle_nip`. It is refused outside sandbox, like the phase 2 sandbox BVN alias.

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Celery beat, Redis, `app/integrations/anchor/` (new NIP client methods), pytest. Flutter: Riverpod, freezed, Dio, go_router, design-system components.

**Spec:** `/Users/adebayovictor/Documents/mobile/timp/docs/specs/2026-12-01-anchor-baas-design.md`, sections 3 (D8, D9, D11), 4 (NIP 201 `PENDING`, hold of exactly the amount, never settles), 5.6 (money out), 5.7 (webhooks are pointers), 8, 10 phase 6, 12 (live-only), 14 (₦10 fee, Anchor fee billed to Master, limits). Evidence:
- `timp/docs/research/2026-12-01-anchor-api-notes.md` section 6: banks, `verify-account`, counterparties, `POST /transfers` NIP, `GET /transfers/verify/{id}`, failure reasons, `reason` under 100.
- Captures `2026-12-01/`: cap 01 has 292 banks. Caps 19, 36 and 37 show the sandbox name enquiry returns a random name for any number, even invalid ones. Caps 27, 35 and 39: counterparty create works for any number, and a re-create returns the same record. Caps 86 to 113: NIP 201 `PENDING`, still `PENDING` after 8 polls. Caps 84 and 105: hold = 1,600,000 kobo for 1,000 + 15,000 naira, so **no fee and no duty were held in sandbox**. Cap 115: FAILED `INSUFFICIENT_BALANCE` with 201.
- Phase 5 probes `2026-12-08-phase5/README.md`: `reason` max 100 characters with every character accepted, stored percent-encoded. References: 64 characters fine, lowercase only.
- Format followed: phase 5 plan `docs/superpowers/plans/2026-12-08-anchor-phase5-p2p.md` (its L12 requires free routing and narration here; its L9 says to append the type to `COUNTED_TYPES`).

> **STATUS: APPROVED 2026-12-08 19:35 WAT** (Adebayo: "Approve, start build"): N1-N7 = the recommended defaults, R1-R4 accepted. Was: **DRAFT, to approve.** L1 to L24 are the lead's calls. N1 to N7 need Adebayo, and none of them blocks Tasks 0 to 5.

## How we work (rules for every task and every sub-agent brief)

- **No AI attribution anywhere** in git or GitHub: no Co-Authored-By, no session lines or links, no "Generated with" footers, in commits, PR bodies, comments or review replies.
- **No `claude/` branches.** Backend build branch is **`feature/anchor-phase6-bank-out`**, off `origin/develop` (`92efeaf` or newer), in a worktree under `timp/.worktrees/anchor-phase6`. The plan itself sits on `docs/anchor-phase6-plan`. First commit on the build branch is this plan.
- **Local checks only:** run lint (`poetry run ruff check` on touched files) and only the touched test files (`.venv/bin/pytest <files> --no-cov -q` with the CI env block). Never run the full suite, a shard, e2e, coverage or image scans locally. CI decides format and mypy. A run that has not finished in a few minutes is killed and left to CI. One heavy job at a time. Mobile: `flutter analyze` plus the touched test files only.
- Alembic: one head, then upgrade, downgrade and upgrade on a scratch Postgres container, then remove the container.
- **Backend PRs go to `develop`. Mobile commits go to `main`** in `timp/timpbills`, after the backend PR is open. Pull first. Never commit, stash or reset the unrelated `*.g.dart` churn.
- **Merge only on Adebayo's own word** ("merge #N"). Nobody else merges.
- **Device smoke = our one iOS simulator pass against staging.** Never the Android emulator. The staging APK is built only when asked.
- **Never print, log, store in Sentry or return secrets or PII.** That covers account numbers, account names, phone numbers, narrations, Anchor bodies and the API key. Logs carry ids, types, outcomes and kobo only. Captures use placeholders (names REDACTED, NUBANs last 4 only).
- Amounts: Anchor integer kobo through `_kobo`, `Decimal` only, never floats.
- Copy: design-system components only, full-width bottom sheets, label-left and value-right rows, **no em or en dashes** in any user-facing copy or new error message.
- Docs: SOP `docs/sop/2026-12-XX-anchor-phase6-bank-out.md`, ticks in `docs/checklist/master-build-checklist.md` (phase 6 section), FE guide `docs/fe-integration-guide-anchor-bank-out.md` **from live staging captures only**, with gaps labelled inline.
- Reviews: Sonnet implements and runs the per-task reviews. Opus reviews per task for Tasks 3, 4, 5 and 6 (money path, endpoint, settlement and webhooks, simulator guard). One Opus whole-diff review happens before the PR. At most 2 to 3 agents at once.

## Decisions already taken (not reopened)

| Item | Answer |
|---|---|
| Fees | First 3 bank transfers per user per day free (we absorb Anchor's ₦50). From the 4th, ₦10 per transfer. Timpbills to Timpbills always free. |
| Stamp duty | ₦50 on transfers of ₦10,000 and above, paid by the user, a warning before confirm, its own visible `levy` debit. amount + fee + duty must fit the available balance. |
| Narration | Optional, max 100 characters after cleaning, same rules as phase 5 L16 (`app/services/narration.py`). |
| Own-account numbers | A typed number that is a Timpbills Anchor account goes as a FREE book transfer (`P2PRecipientService.resolve_by_account_number`), not NIP. |
| Shared limit | `bank_transfer` is appended to `COUNTED_TYPES`, giving one daily total with P2P. Tier 2 and below ₦100k per transfer and ₦200k per day. Tier 3 ₦5M and ₦5M. Minimum ₦50. |
| Flow | bank list, account number, name enquiry, amount, preview, PIN or biometric (pin_token, one per 5-minute window), counterparty (create once, cache), NIP. |
| Settlement | Webhooks are pointers only: always fetch from Anchor. The webhook is the source of truth over verify-on-return. `.failed` / `.reversed` refund the mirror (amount + our fee) and notify. |
| Production | `ANCHOR_ENABLED` stays off in prod. |

## Needs Adebayo (plain language)

| # | Question | Options | Recommended default |
|---|---|---|---|
| N1 | **Which transfers use up the 3 free ones each day?** | (a) Only transfers that went through or are still on their way. A failed or returned transfer gives the free slot back. (b) Every attempt, even failed ones. (c) Also count "To bank" transfers that turn out to be Timpbills accounts. | **(a).** Failed or returned transfers don't count. Timpbills accounts reached through "To bank" are free and don't count either, because they are not bank transfers. |
| N2 | **When does "today" start again** for the 3 free transfers? | (a) Midnight Lagos time. (b) A rolling 24 hours from the first transfer. | **(a) Midnight Lagos time**, the same reset as the daily sending limit, so users get one simple rule. |
| N3 | **A transfer stays on "processing" for a long time.** What do we do? | (a) Never cancel it ourselves. Keep it "processing" until the bank or Anchor gives a final answer, and alert ops. (b) Cancel it automatically and return the money after X hours. | **(a).** The money is held at Anchor. If we give it back while the bank might still pay it out, the user could get the money twice and we would lose it. The user sees "This is taking longer than usual. Your money is safe and we will notify you." after 30 minutes. Ops get an alert after 1 hour and contact Anchor after 24 hours. |
| N4 | **Stamp duty that does not match what we expect.** We will only know how Anchor handles the ₦50 duty after the first live ₦10,000 transfer. | (a) Anchor takes ₦50 from the user's account: we copy it as a "Stamp duty" row (built in). (b) Anchor takes nothing on outgoing transfers: we stop charging and remove the warning (one setting, no app update). (c) Anchor takes nothing, but we collect it ourselves and pay it to the tax office. (d) Anchor takes a different amount or at a different moment: we copy what Anchor really did, and ops fix any one-off difference by hand. | **(a) if live shows it. Otherwise (b), and ask the accountant** whether we must collect it ourselves (c needs a remittance process we don't have). Also: if live shows Anchor takes ₦50 from money coming **in** (₦10,000 and above), we show that as a levy row too, as a small follow-up to phase 3. |
| N5 | **Saved recipients ("beneficiaries")?** | (a) None in v1. (b) A "Recent" row built from your own last successful bank transfers, with no saving or managing. (c) A full saved-recipients list with add and delete. | **(b)**, like recent meters today: no new table, nothing to manage. Each send still checks the account name again. |
| N6 | **What appears on the recipient's bank statement?** | (a) Your note if you wrote one, otherwise "Timpbills transfer". (b) Always "Timpbills transfer". | **(a).** Anchor shows the sender's account name by itself, and we confirm what the receiving bank really shows on the first live transfer. |
| N7 | **First live transfers before users get the feature.** | Who sends, from which account, to which bank account. | **You**, from your staff Timpbills account (prod `ANCHOR_ENABLED` on for staff only, `anchor_bank_out_enabled` on), to your own bank account: ₦100 first, then ₦10,000. That is real money: about ₦10,150 including the duty, or ₦10,160 if it is your 4th transfer that day. You confirm both arrived and tell us what your bank statement shows. |

## Lead's calls in this plan (to approve)

| # | Call | Why |
|---|---|---|
| L1 | **Gating.** Bank-out needs `wallets.provider == anchor`, `AnchorAccount.status == active`, `ANCHOR_ENABLED`, the phase 4 switch `anchor_money_out_enabled`, and a new app setting **`anchor_bank_out_enabled` that defaults to FALSE when absent** (unlike the P2P switch). Staging turns it on by SQL. Off means 503 `PAYMENTS_UNAVAILABLE`. | Prod stays dark for bank-out even after `ANCHOR_ENABLED` flips for P2P. No new env var, so Adebayo edits nothing in `.env.staging`. |
| L2 | **`GET /wallet` gains `bank_transfers_enabled`** (anchor provider AND all three switches on). The app shows "To bank" only when it is true. | Same pattern as `card_funding_enabled`. Old backends send nothing, which reads as false and hides it. |
| L3 | **Data model.** New `TransactionType.bank_transfer` (principal amount; meta: `bank_name`, `bank_code`, `account_name`, `account_number` (the user's own data, never logged), `narration`, `fee`, `stamp_duty`, `fee_reference`, `levy_reference`, `paid_from: "anchor"`), `transfer_fee` and `levy`. New `BookPurpose.fee`. New table `anchor_nip_transfers` with: `id`, `user_id`, `transaction_id` unique, `fee_transaction_id` null, `levy_transaction_id` null, `counterparty_id`, `amount_kobo`, `fee_kobo`, `levy_kobo`, `base_reference`, `last_attempt`, `anchor_transfer_id` unique null, `status` enum `sending/pending/successful/failed/reversed`, `failure_reason`, `next_check_at`, `checks`, `stuck_alerted_at`, `created_at`, `settled_at`. New table `anchor_counterparties`: `id`, `bank_code`, `account_number`, `account_name`, `anchor_counterparty_id`, `created_at`, unique `(bank_code, account_number)`. | NIP lives much longer than a book transfer (minutes to days, plus a reversal after success), so it gets its own small outbox instead of overloading the book outbox. The fee reuses the book outbox unchanged. Counterparties are org-wide at Anchor, so we cache them globally. |
| L4 | **Fee and levy are their own visible rows.** `transfer_fee` (₦10, only from the 4th) and `levy` (₦50, only when the amount is ₦10,000 or more) each carry `meta.parent_reference`. The bank transfer detail shows them as "Fee" and "Stamp duty" rows. History shows all three. | Spec says the levy is visible. Treating the fee the same way keeps one rule, and every naira that leaves has a row. |
| L5 | **Order inside the lock: fee first, then NIP.** The fee goes through the phase 4 purchase debit core (`_debit_locked` with a `purpose` parameter; fee rows behave exactly like purchase rows in every sweep branch, so a fee whose outcome is unknown and later completes is refunded, as phase 4 L6). If the fee does not complete (failed, unknown, Master unknown), the bank transfer tx becomes `failed` with "No money left your account", and **no NIP is sent**. If NIP then fails synchronously, the fee is refunded by `stage_credit(purpose=refund)` on the fee tx. | Reuses proven code for the fee with zero new movement types. The user is never sent money without the fee step being settled, and a refund is a durable, already-tested path. |
| L6 | **Fee amount is computed twice: at preview, and again inside the lock.** The send body carries `expected_fee`. If the in-lock fee differs (for example a 4th transfer finished on another device), the response is 409 `FEE_CHANGED` with the new preview and nothing moves. Free count = the user's `bank_transfer` rows since Lagos midnight (N2) in `pending/processing/success` (N1). Settings come from app settings with defaults: `anchor_bank_free_per_day` = 3, `anchor_bank_fee_naira` = 10. | The user always approves the exact fee they saw. Ops can change the numbers without a deploy. |
| L7 | **Stamp duty mode** comes from the app setting `anchor_nip_stamp_duty_mode` (`anchor_deducts`, the default per D9, or `none`). With `anchor_deducts` and amount ≥ ₦10,000: the pre-check requires amount + fee + ₦50, the preview shows the duty, and at `PENDING` a `levy` tx (`processing`) debits the mirror by ₦50 (key `anchor_nip:<row>:levy`) with **no Anchor movement**, because Anchor takes the duty itself. On success the levy becomes `success`. On failed or reversed it becomes `refunded` with a mirror credit back. With `none`: no levy and no notice. The live ₦10,000 transfer (Task 12) decides the mode. **The reconciler never writes a levy.** | The ₦50 is reserved, so the user cannot spend it on airtime while the transfer is pending, and Anchor's deduction can never find the account short. Changing the mode is one SQL row (N4), not a deploy. |
| L8 | **Limits.** `COUNTED_TYPES = (p2p_sent, bank_transfer)`. Only the principal counts: fee, levy, bills and gift cards never do. A refunded bank transfer drops out of the total because `refunded` is not a counted status. Checked inside the lock as phase 5 L9. | Decided input. The total is derived from ledger rows, so there is no second counter. |
| L9 | **Resolve endpoint `POST /api/v1/transfers/bank/resolve`** `{bank_code, account_number}`, no PIN. Order: 10-digit check, bank code must be in the cached bank list, own account number gives 422 `CANNOT_SEND_TO_SELF`. If `bank_code == "000023"` (Providus) and `resolve_by_account_number` hits, the answer is `{"route": "timpbills", "recipient_ref", "name"}` (phase 5 ref; the app continues in the P2P flow, free). Otherwise Anchor `verify-account` returns `{"route": "bank", "beneficiary_ref", "account_name", "bank_name"}`. A name enquiry failure gives 404 `BANK_ACCOUNT_NOT_FOUND`. Throttles: the phase 5 lookup counters (20 per minute, 100 per day per user), shared, so the bank route cannot be used to get around P2P enumeration limits. Logs carry outcome and route only. | One screen, one call. The free route happens before any NIP code runs. A non-active Timpbills account falls through to NIP, which is correct because it is still a real Providus account. |
| L10 | **`beneficiary_ref`** is a signed token (the phase 5 helper, scope `bank-beneficiary`, `sub` = sender, claims bank code, account number, account name, bank name, 10-minute expiry). The preview and send endpoints take only this ref. Expired or wrong sender gives 400 `BENEFICIARY_EXPIRED`, "Check the account again." | The account paid is provably the one whose name the user saw. It also keeps the account number out of later request bodies. |
| L11 | **Counterparty** is looked up in `anchor_counterparties` by `(bank_code, account_number)`. On a miss we create it at Anchor with the enquiry name and `verifyName: false` (we already did the enquiry; Anchor returns the existing record on a re-create, cap 39) and store it. This happens inside the send, after the fee step. A counterparty create failure fails the transfer and refunds the fee. | Spec says create once and cache. `verifyName: false` avoids a second enquiry and, on the sandbox, the random-name mismatch seen in caps 19, 27 and 36. |
| L12 | **NIP send:** `send_nip_transfer_safely` (the same lookup-before-create discipline as `send_book_transfer_safely`, generalised over the create call), `max_attempts=1`, reference = lowercase `<tx.reference>-n-a1` (well under 64). `reason` = cleaned narration if set (N6), otherwise `Timpbills transfer`, asserted 100 characters or fewer and never compared on read-back (it is stored percent-encoded). | Anchor rejects uppercase and reuses no reference. Narration is already capped at 100. |
| L13 | **Outcomes of the create.** `PENDING`: one commit with the mirror debit of the amount (key `anchor_nip:<row>:out`, `Payment(provider="anchor")`), the levy reservation (L7), tx `processing`, row `pending`. HTTP 200 `status: "processing"`. `COMPLETED` straight away (not seen, handled): the same commit, then `settle_nip`. `FAILED` (201): nothing moved, so tx `failed`, row `failed`, fee refunded, and the code is mapped (L15). Unknown (timeout, lookup cannot see it): row `sending`, tx `pending`, no mirror change, HTTP 200 `status: "pending"`. The sweep looks it up by reference and never re-creates. Found means the `PENDING` path. Absent after 2 minutes means `failed` with the fee refunded. | Spec 5.6: mirror debit at `PENDING`, because Anchor holds exactly the amount (cap 105). Unknown never re-sends (anti-goal: double payout). |
| L14 | **In-flight guard.** Only a NIP row in **`sending`** (unknown outcome) blocks a new bank transfer, P2P or purchase from that user (409 `TX_IN_FLIGHT`, added to `_p2p_in_flight`). A `pending` NIP (accepted, money held and mirrored) blocks nothing, so users can send several bank transfers while earlier ones settle. | An accepted transfer is not ambiguous. Blocking on it would freeze users for the whole NIP settlement time. |
| L15 | **Failure mapping** (nothing moved, fee refunded): `INSUFFICIENT_BALANCE` gives 402 plus ERROR `anchor_mirror_above_available`. `ACCOUNT_FROZEN` gives 403. `INVALID_ACCOUNT` gives 422 `BANK_ACCOUNT_NOT_FOUND`. `BENEFICIARY_BANK_NOT_AVAILABLE` (with or without the stray space) gives 422 `BANK_UNAVAILABLE`. `INSUFFICIENT_BALANCE_IN_MASTER_ACCOUNT` gives 503 `PAYMENTS_UNAVAILABLE` plus ERROR `anchor_master_short_for_fees` (our Master cannot pay Anchor's ₦50). `TRANSFER_LIMIT_EXCEEDED`, `ACCOUNT_NAME_MISMATCH`, `PROVIDER_ERROR` and anything unknown give 422 `PAYMENT_DECLINED`. Anchor unreachable before send gives 503. `FEE_CHANGED` gives 409. | One message per thing the user can act on. Phase 4 and 5 codes are reused. |
| L16 | **One settle path `settle_nip(row_id, result)`** used by the webhook, the sweep and the staging simulator. It takes a row lock (`FOR UPDATE`), then by status:<ul><li>`COMPLETED` from `pending`: tx `success`, levy `success`, row `successful`, notify.</li><li>`FAILED` from `pending`: mirror credit of the amount (`OverCapPolicy.LOCK`, key `anchor_nip:<row>:refund`), levy refunded, fee `stage_credit(refund)`, tx `refunded`, row `failed`, notify.</li><li>`REVERSED` from `pending` or `successful`: the same as `FAILED`, row `reversed`, notify with the reversal copy.</li><li>`PENDING`: reschedule.</li></ul>Any terminal-to-terminal move other than successful-to-reversed is ERROR `anchor_nip_state_conflict` and no money moves. Keys make every replay a no-op. Notifications go out after the commit. | The webhook is the source of truth, but it is only ever a reason to fetch. Every writer converges on one idempotent function. The amount refund has no Anchor movement because Anchor released or returned the hold itself. |
| L17 | **Webhooks.** `nip.transfer.successful`, `.failed` and `.reversed` are added to `EVENT_HANDLERS` and `ANCHOR_MONEY_EVENT_TYPES` (the replay sweep covers them). `nip.transfer.initiated` is stored and never handled. The handler reads the transfer id from the relationships (names confirmed from the staging `initiated` payload in Task 0; tolerate `transfer` and `nipTransfer`), calls `client.verify_transfer(id)` (`GET /transfers/verify/{id}`, which queries the provider), finds our row by `anchor_transfer_id`, otherwise by reference. An unknown transfer that touches our account gives ERROR `anchor_nip_unmatched` and no money. `PENDING` raises `InboundNotReady`, so the event is retried. | Spec 5.7 defence in depth. Reuses the phase 3 and 4 dispatcher, dedupe and replay. |
| L18 | **Sweep backstop.** New beat task `settle_anchor_nip_transfers` every 2 minutes. `sending` rows older than 2 minutes get a lookup by reference. `pending` rows get `verify_transfer` on a backoff of 2, 5, 10 and 30 minutes, then every 60 minutes. Past 1 hour pending: ERROR `anchor_nip_stuck row=<id>` once (N3), and the tx meta gets `slow: true` so the app shows the "taking longer" copy after 30 minutes. It never fails a `pending` row on time alone (N3). | Missed webhooks still settle. Stuck money is visible to ops and never auto-refunded. |
| L19 | **Reconciler.** `_has_in_flight_movement` also skips a user while any NIP row is `sending` or `pending`. During pending the mirror sits below Anchor's available by fee timing and levy, so without the skip every pending transfer would raise a false drift. A pending row older than the N3 alert stops being skipped, so a stuck one shows up as drift. The reconciler still never moves money. | Same principle as phase 5 L11a. |
| L20 | **Staging simulator.** `POST /api/v1/admin/staging/nip-transfers/{reference}/simulate` `{outcome: successful \| failed \| reversed}`, admin auth. It builds a `TransferResult` and calls `settle_nip`. **The router is mounted only when `ENVIRONMENT` is in `SANDBOX_ALIAS_ENVS` AND `ANCHOR_BASE_URL` is the sandbox host**, and every call re-checks both (404 otherwise). The tx meta records `simulated: true`. A startup test proves it is absent in a production config. Expected staging side effects: a simulated failure or reversal leaves the mirror above sandbox available by the amount, and a simulated ≥ ₦10,000 success leaves the mirror ₦50 below, because the sandbox hold never clears and the sandbox takes no duty. Both are documented, and the drift rows are acknowledged in admin. | The only way to prove the success, failure and reversal UI and money logic end to end on staging. Same refusal pattern as `DOJAH_SANDBOX_BVN_ALIASES`. |
| L21 | **Bank list** `GET /api/v1/transfers/banks` returns `[{code, name}]` sorted by name, cached in Redis for 24 hours (spec: "new banks can be added"). On an Anchor outage the last cached copy is served. With no cache and no Anchor, the answer is 503. | Cheap, and the list changes rarely. |
| L22 | **Preview** `POST /api/v1/transfers/bank/preview` `{beneficiary_ref, amount}` returns `{amount, fee, stamp_duty, total, free_transfers_left_today, daily_remaining}`. It also runs the limit and balance checks, so the app can show the error before PIN (same error codes). Send `POST /api/v1/transfers/bank` (Idempotency-Key + X-Pin-Token) takes `{beneficiary_ref, amount, narration?, expected_fee}`. The idempotency hash covers all four. A replay of a pending or processing key returns the **current** status. | Same shape as phase 5 Task 4. The preview is the "warn before confirm" of D9. |
| L23 | **Notifications.** New events `bank_transfer_successful`, `bank_transfer_failed` and `bank_transfer_reversed` (category `transaction_alerts`, push + email, spec 8), sent after the settle commit and safe to call twice (meta `notified_<state>` marker). No push at `PENDING`, because the status page covers it. A failed **synchronous** send gets no push either, because the user is looking at the error. | Matches spec 8 without double alerts. |
| L24 | **Reports.** `transfer_report_service._REPORTABLE` gains `bank_transfer` ("Report a problem" on the detail). Rules are the same as phase 5 L20, and a report never moves money. | Wrong-account mistakes are the most common bank transfer complaint, and the cost is one tuple entry. |

### Exact user-facing copy (no dashes)

| Where | Text |
|---|---|
| 404 `BANK_ACCOUNT_NOT_FOUND` | "We could not verify this account. Check the account number and bank." |
| 400 `BENEFICIARY_EXPIRED` | "Check the account again." |
| 422 `BANK_UNAVAILABLE` | "The recipient's bank is not available right now. Please try again later." |
| 409 `FEE_CHANGED` | "The fee for this transfer has changed. Check the new total and try again." |
| Resolve, Timpbills route (shown under the name) | "This is a Timpbills account. Sending is free and instant." |
| Preview rows | "To", "Bank", "Account", "Amount", "Fee" (value "Free" or "₦10"), "Stamp duty" (only when charged), "Total", "Note" (when set) |
| Free counter line | "Free transfers left today: {n}" (when 0: "You have used today's 3 free transfers. A ₦10 fee applies.") |
| Stamp duty notice (amount ≥ ₦10,000) | "A ₦50 stamp duty applies to transfers of ₦10,000 and above." |
| Processing (status page) | title "Transfer on its way", body "The bank is confirming your transfer. You do not need to send it again. We will notify you." |
| Slow (after 30 minutes, `meta.slow`) | "This is taking longer than usual. Your money is safe and we will notify you when the bank confirms." |
| Push, success | title "Transfer successful", body "₦{amount} sent to {account_name}, {bank_name}." |
| Push, failed | title "Transfer failed", body "Your transfer of ₦{amount} to {account_name} did not go through. ₦{refund} is back in your balance." |
| Push, reversed | title "Transfer returned", body "Your transfer of ₦{amount} to {account_name} was returned by the bank. ₦{refund} is back in your balance." |
| History titles | `bank_transfer` "To {account_name}", subtitle "{bank_name}". `transfer_fee` "Transfer fee". `levy` "Stamp duty". |
| Reused, unchanged | 402 `INSUFFICIENT_BALANCE`, 403 `ACCOUNT_FROZEN`, 422 `PAYMENT_DECLINED`, 503 `PAYMENTS_UNAVAILABLE`, 409 `TX_IN_FLIGHT`, 422 `TRANSFER_LIMIT_EXCEEDED`, 422 `AMOUNT_TOO_LOW`, 422 `NARRATION_TOO_LONG`, 422 `CANNOT_SEND_TO_SELF`, 409 `ACCOUNT_NOT_READY`, 429 `LOOKUP_LIMIT`, `WALLET_SPEND_LOCKED` |

## Review Focus

1. No double payout: an unknown create is looked up by reference only and never re-created. A webhook that races the synchronous response settles once (row lock and keys). (Tasks 3 and 4.)
2. No double refund: `failed` then a replayed `failed`, `reversed` after `failed`, or webhook plus sweep plus simulator on one row all move the mirror once. (Task 4.)
3. Reversal after success refunds amount + fee + levy exactly once and notifies. (Task 4.)
4. The fee is never charged without a NIP outcome, and is always refunded when NIP fails or is reversed. (Tasks 3 and 4.)
5. A number that is a Timpbills account never goes over NIP. (Task 2.)
6. The fee the user approved is the fee charged (`FEE_CHANGED`). The free count is right across midnight and across failed transfers. (Task 3.)
7. One shared daily total across P2P and bank. (Task 3.)
8. The simulator cannot run in production. (Task 5.)
9. No account numbers, names or narrations in logs, Sentry or error bodies. (All tasks.)
10. The reconciler raises no false drift while a transfer is pending, and does surface a stuck one. (Task 4.)

---

### Task 0: Sandbox probes (builder, probe accounts A and B, API key only)

**Files:** `timp/docs/research/anchor-sandbox-captures/2026-12-XX-phase6/` (`NN-*.json` + `README.md`, scrubbed).

- [ ] `GET /banks`: count, whether Providus `000023` is present, field shapes (`cbnCode` sometimes present).
- [ ] `verify-account` by bank code and by bank id: a valid-looking number, an invalid one, a bad bank code. Record the shape and whether **any** input fails in the sandbox (caps 19 and 36 suggest every number "resolves" to a random name, which the FE guide must say).
- [ ] Counterparty create with `verifyName: false`, then a re-create with the same details: same id? A different name for the same number: which name is kept?
- [ ] NIP create ₦100 from A with reference `p6probe-...-n-a1` and a reason carrying a 100-character narration: 201 `PENDING`, the hold equals the amount exactly (balance before and after). Then by-reference lookup and `GET /transfers/verify/{id}`.
- [ ] NIP ₦10,000 or more: the hold is still exactly the amount (confirms the sandbox takes no duty).
- [ ] NIP over balance: 201 `FAILED INSUFFICIENT_BALANCE`. NIP from a frozen A: `ACCOUNT_FROZEN`, then unfreeze A.
- [ ] NIP to probe B's own Providus NUBAN with bank `000023`: what the sandbox does (informational only; our code never does this).
- [ ] **Staging webhook check** (read-only `webhook_events` query, with the lead's approval once): does `nip.transfer.initiated` arrive for an API NIP? Record the payload's relationship names (this fixes L17's id parsing).
- [ ] README: facts table and consequences. Tell the lead before Task 3 freezes the parser.

### Task 1: Schema

**Files:**
- Modify: `app/db/models/_enums.py` (`TransactionType.bank_transfer`, `transfer_fee`, `levy`; `BookPurpose.fee`; new `NipStatus`), `app/db/models/__init__.py`.
- Create: `app/db/models/anchor_nip_transfer.py`, `app/db/models/anchor_counterparty.py`, `alembic/versions/202612090001_anchor_bank_out.py` (down_revision `202612080001`, or the current single head).
- Test: `tests/db/test_anchor_nip_transfer_model.py`, `tests/db/test_anchor_counterparty_model.py`.

**Migration:** the enum values go in autocommit blocks (pattern `202612080001_anchor_p2p.py`). Two new tables with the L3 columns. CHECKs: `amount_kobo > 0`, `fee_kobo >= 0`, `levy_kobo >= 0`. Unique `transaction_id`, unique `anchor_transfer_id` (partial, not null), unique `(bank_code, account_number)`. Index `(status, next_check_at)`. `notification_logs.event` values only if that column is an enum. Downgrade drops the tables and the new enum type and leaves the added values (noted).

- [ ] **Step 1:** Failing tests: `test_nip_row_one_per_transaction`; `test_nip_amount_positive_fee_levy_non_negative`; `test_anchor_transfer_id_unique_when_set`; `test_counterparty_unique_per_bank_and_number`; `test_new_enum_members_present`; `test_existing_book_rows_unchanged`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. One head. Round trip on a scratch Postgres, then remove the container. Grep `TransactionType` under `app/` for the places that enumerate it (schemas, admin filters) and list them in the ledger.
- [ ] **Step 4:** Run, plus `tests/db/test_anchor_book_transfer_p2p.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): bank transfer, fee and levy types, nip outbox and counterparty tables`.

### Task 2: Anchor client NIP methods, bank list and resolve

**Files:**
- Modify: `app/integrations/anchor/client.py` (`list_banks`, `verify_account(bank_code, account_number)`, `create_counterparty(bank_code, account_number, account_name)`, `create_nip_transfer(source_account_id, counterparty_id, amount_kobo, reference, reason)`, `verify_transfer(transfer_id)`; `_parse_transfer` also reads `relationships.counterParty`), `app/integrations/anchor/schemas.py` (`Bank`, `AccountDetail`, `Counterparty`), `app/integrations/anchor/fake.py` (the same methods, with scripted `PENDING/FAILED/COMPLETED/REVERSED` outcomes and name enquiry miss), `app/integrations/anchor/safe_send.py` (`send_nip_transfer_safely`, sharing the lookup-before-create core).
- Create: `app/services/bank_transfer_lookup_service.py` (`banks()`, `resolve()`, `issue_beneficiary_ref`, `read_beneficiary_ref`; reuses the `P2PRecipientService` throttle helpers and `resolve_by_account_number`), `app/schemas/bank_transfers.py`.
- Modify: `app/api/v1/endpoints/transfers.py` (`GET /transfers/banks`, `POST /transfers/bank/resolve`), `app/services/p2p_errors.py` (new codes and copy).
- Test: `tests/integrations/anchor/test_client_nip.py`, `tests/integrations/anchor/test_safe_send_nip.py`, `tests/services/test_bank_transfer_lookup_service.py`, `tests/api/test_bank_resolve.py`.

- [ ] **Step 1:** Failing tests:
  - `test_parse_nip_transfer_pending_and_failed_from_captures` (fixtures copied from caps 87 and 115)
  - `test_verify_account_parses_name_and_bank`
  - `test_verify_account_error_maps_not_found`
  - `test_counterparty_create_returns_id`
  - `test_nip_safe_send_looks_up_before_create`
  - `test_nip_safe_send_unknown_raises_send_unknown`
  - `test_banks_cached_24h_and_served_stale_on_outage`
  - `test_resolve_providus_timpbills_account_routes_book_with_recipient_ref`
  - `test_resolve_providus_number_not_ours_goes_to_name_enquiry`
  - `test_resolve_other_bank_returns_beneficiary_ref_and_name`
  - `test_resolve_own_account_number_422_self`
  - `test_resolve_unknown_bank_code_422`
  - `test_resolve_name_enquiry_miss_404_exact_copy`
  - `test_resolve_shares_p2p_lookup_throttles`
  - `test_beneficiary_ref_bound_to_sender_and_expires`
  - `test_resolve_never_logs_account_number_or_name` (caplog)
  - `test_resolve_no_pin_token_needed`
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/api/test_p2p_lookup.py` and `tests/integrations/anchor/test_safe_send.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(transfers): bank list, account resolve with free routing for Timpbills accounts`.

### Task 3: `AnchorMoneyService.send_bank_transfer`, fees, levy, limits

**Files:**
- Create: `app/services/bank_transfer_fee_service.py` (`free_left_today(user)`, `fee_for_next(user)`, `stamp_duty(amount)`, `quote(user, amount)`, reading the L6 and L7 app settings).
- Modify: `app/services/outbound_limit_service.py` (`COUNTED_TYPES` + `bank_transfer`), `app/services/anchor_money_service.py` (`send_bank_transfer`, `_send_bank_locked`, `_debit_locked` takes `purpose`, fee rows treated as purchase rows in `_finish` and the sweep, `_p2p_in_flight` also checks NIP `sending` rows (L14), `_counterparty_for`), `app/services/anchor_money_errors.py` (`FeeChanged`, `BankAccountNotFound`, `BankUnavailable`), `app/services/transaction_service.py` (creators for the three types, `reference_prefix` `TMPB` / `TMPF` / `TMPL`).
- Test: `tests/services/test_anchor_money_service_bank.py`, `tests/services/test_bank_transfer_fee_service.py`, extend `tests/services/test_outbound_limit_service.py`.

**Interface:** `async def send_bank_transfer(*, user_id, beneficiary: Beneficiary, amount: Decimal, narration: str | None, expected_fee: Decimal, idem_key: str | None) -> BankResult` where `BankResult(outcome: processing | pending | failed, tx_reference, code | None, quote)`.

- [ ] **Step 1:** Failing tests (FakeAnchorClient, SQLite, fakeredis):
  - Fees and quote: `test_first_three_free_fourth_costs_ten`; `test_failed_and_refunded_do_not_use_free_slots`; `test_free_count_resets_at_lagos_midnight`; `test_fee_changed_409_nothing_moves`; `test_fee_settings_override_defaults`.
  - Amount checks: `test_duty_applies_from_10000_exactly` (9,999.99 no duty, 10,000.00 duty); `test_duty_mode_none_no_levy`; `test_precheck_requires_amount_fee_duty` (mirror short by ₦1 gives 402, no Anchor call); `test_limit_shared_with_p2p` (₦150k P2P then ₦60k bank on tier 2 gives daily limit); `test_limit_counts_principal_only`; `test_min_50`.
  - Fee step: `test_fee_book_debit_before_nip`; `test_fee_failure_sends_no_nip`; `test_fee_unknown_fails_transfer_and_late_fee_refunded`.
  - NIP outcomes: `test_nip_pending_one_commit_mirror_amount_levy_processing` (balances, Payment rows, keys, statuses); `test_nip_failed_sync_refunds_fee_nothing_else_moved`; `test_nip_unknown_leaves_pending_row_sending_no_mirror_change`.
  - Counterparty and reason: `test_counterparty_created_once_then_cached`; `test_counterparty_failure_refunds_fee`; `test_reference_lowercase_and_reason_narration_or_fixed`.
  - Guards: `test_sending_row_blocks_new_sends_and_purchases_pending_row_does_not`; `test_failure_reason_mapping_table` (each L15 row); `test_master_short_for_fees_alerts`; `test_kill_switches_including_bank_out_default_off`; `test_frozen_sender`; `test_spend_locked_sender`.
  - Logging: `test_never_logs_account_number_name_narration` (caplog).
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/services/test_anchor_money_service.py`, `tests/services/test_anchor_money_service_p2p.py`, `tests/services/test_bill_service_anchor.py`. Expected: PASS (phase 4 and 5 behaviour unchanged).
- [ ] **Step 5:** Commit `feat(anchor): bank transfers out by NIP with daily free transfers, fee and stamp duty`.
- [ ] **Step 6:** Opus review (Review Focus 1, 4, 6, 7, 9).

### Task 4: `settle_nip`, webhooks, sweep, reconciler, notifications

**Files:**
- Modify: `app/services/anchor_money_service.py` (`settle_nip`, `notify_bank_transfer`), `app/services/anchor_events.py` (NIP handlers and event types, L17), `app/workers/tasks/anchor_tasks.py` + `app/workers/celery_app.py` (beat `settle-anchor-nip-transfers-every-2min`, L18), `app/services/anchor_reconcile_service.py` (L19), `app/services/notification_service.py` + email templates beside `anchor_money_received`'s (L23).
- Test: `tests/services/test_anchor_nip_settle.py`, `tests/api/test_webhooks_anchor_nip.py`, `tests/workers/test_anchor_nip_sweep.py`, `tests/services/test_anchor_reconcile_nip.py`, `tests/services/test_notification_bank_transfer.py`.

- [ ] **Step 1:** Failing tests:
  - Settle outcomes: `test_successful_marks_tx_and_levy_success_no_mirror_change`; `test_failed_refunds_amount_levy_and_fee_once`; `test_reversed_after_success_refunds_once_and_notifies`; `test_reversed_after_failed_is_noop_conflict_logged`; `test_replay_failed_twice_moves_once`; `test_refund_lands_even_over_cap` (`OverCapPolicy.LOCK`).
  - Webhooks: `test_webhook_is_pointer_fetches_verify` (the payload status is ignored and the fetched one wins); `test_webhook_pending_retries`; `test_webhook_unknown_transfer_unmatched_alert_no_money`; `test_webhook_races_sync_response_settles_once`.
  - Sweep: `test_sweep_sending_lookup_only_never_creates`; `test_sweep_sending_absent_after_2min_fails_and_refunds_fee`; `test_sweep_pending_backoff_schedule`; `test_stuck_alert_once_after_1h_never_auto_fails`; `test_slow_flag_after_30min`.
  - Reconciler: `test_reconcile_skips_pending_nip_user`; `test_reconcile_stops_skipping_stuck_row`.
  - Notifications: `test_push_copy_exact_each_state_no_dashes`; `test_notify_after_commit_and_once`; `test_notifications_never_contain_account_number`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/api/test_webhooks_anchor_book.py`, `tests/workers/test_anchor_replay.py`, `tests/services/test_anchor_reconcile_service.py`, `tests/services/test_anchor_reconcile_in_flight.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(anchor): settle bank transfers from Anchor, webhooks, sweep and notifications`.
- [ ] **Step 6:** Opus review (Review Focus 1, 2, 3, 10).

### Task 5: Endpoints (preview, send), wallet flag, admin, staging simulator, reports

**Files:**
- Modify: `app/api/v1/endpoints/transfers.py` (`POST /transfers/bank/preview`, `POST /transfers/bank`, decorators as the P2P send: `30/minute`, `require_idempotency_key`, `require_full_auth_gates`, `require_pin_token`), `app/schemas/bank_transfers.py`, `app/api/v1/endpoints/wallet.py` + `app/schemas/wallet.py` (`bank_transfers_enabled`, L2), `app/api/v1/endpoints/admin.py` + `app/services/admin_service.py` (`GET /admin/anchor/nip-transfers?status=`, with ids, amounts, status, age and no names or account numbers), `app/services/transfer_report_service.py` (L24).
- Create: `app/api/v1/endpoints/admin_staging.py` (simulator, L20), mounted conditionally in `app/api/v1/api.py`.
- Test: `tests/api/test_bank_preview.py`, `tests/api/test_bank_send.py`, `tests/api/test_wallet_bank_flag.py`, `tests/api/test_admin_nip_transfers.py`, `tests/api/test_staging_nip_simulator.py`, extend `tests/api/test_transfer_reports.py`.

- [ ] **Step 1:** Failing tests:
  - Preview: `test_preview_shape_fee_duty_total_free_left`; `test_preview_limit_and_balance_errors_same_codes`.
  - Send: `test_send_200_processing_shape`; `test_send_requires_idem_and_pin`; `test_replay_same_key_moves_once_returns_current_status`; `test_same_key_different_body_or_expected_fee_409`; `test_beneficiary_expired_400`; `test_fee_changed_409_body_has_new_quote`; `test_error_bodies_have_no_account_number_or_narration`; `test_no_dashes_in_new_copy`.
  - Wallet flag: `test_wallet_bank_flag_false_when_setting_absent`.
  - Simulator: `test_simulator_absent_in_production_config` and `test_simulator_absent_when_base_url_not_sandbox` (404 plus the route is not registered); `test_simulator_settles_through_settle_nip`; `test_simulator_requires_admin`.
  - Admin and reports: `test_admin_list_no_pii`; `test_bank_transfer_reportable`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, plus `tests/api/test_p2p_send.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(transfers): bank transfer preview and send endpoints, wallet flag, admin list, staging simulator`.
- [ ] **Step 6:** Opus review (Review Focus 6, 8, 9).

### Task 6: Backend PR, whole-diff review, SOP and checklist

- [ ] **Step 1:** Local checks (How we work). Push `feature/anchor-phase6-bank-out` and open the PR to `develop`. Body: summary, N answers, L1 to L24, test list, "prod flag stays off; `anchor_bank_out_enabled` defaults off", rollback. **No attribution.** Then one Opus whole-diff review, fixes, CI green, and a check of the head branch name. Report the PR link to the lead. Do not merge.
- [ ] **Step 2:** SOP `docs/sop/2026-12-XX-anchor-phase6-bank-out.md`. Contents:
  - What, why and how, with the decisions table and files.
  - Operate: the switches and settings (`anchor_bank_out_enabled`, `anchor_bank_free_per_day`, `anchor_bank_fee_naira`, `anchor_nip_stamp_duty_mode`, with SQL), how a transfer moves through `sending`, `pending` and a final state, reading `anchor_nip_stuck`, `anchor_nip_unmatched`, `anchor_master_short_for_fees` and `anchor_nip_state_conflict`, the stuck policy (N3), the Master float (Anchor's ₦50 per transfer is billed to Master), and the staging simulator with its expected drift.
  - Rollback.
  - Update the phase 4 SOP (fee rows) and the checklist phase 6 section.

### Task 7 (mobile): data layer, money path, flag

**Files (under `timpbills/`):**
- Create: `lib/features/transfers/data/dto/bank.dart`, `bank_resolve_request.dart`, `bank_resolve_response.dart` (sealed: timpbills or bank route), `bank_preview_request.dart`, `bank_preview_response.dart`, `bank_send_request.dart`, `bank_send_response.dart` (freezed + json), `lib/features/transfers/data/bank_transfer_repository.dart` + `http_bank_transfer_repository.dart` + `fake_bank_transfer_repository.dart` + provider, `lib/features/transfers/data/bank_transfers_enabled_provider.dart` (from `GET /wallet` `bank_transfers_enabled`, false when absent), `lib/features/transfers/domain/bank_transfer_error.dart` (new codes to server message).
- Modify: `lib/core/network/money_paths.dart` (add `'/transfers/bank'`; `endsWith` does not match `/bank/preview` or `/bank/resolve`), the wallet response DTO (new field), `lib/core/routes/routes.dart` + `app_router.dart`.
- Test: `test/features/transfers/bank_dto_test.dart`, extend `test/core/network/money_paths_test.dart` (send is a money path; resolve, preview and banks are not), `test/features/transfers/bank_transfer_repository_test.dart`.
- [ ] Steps: failing tests (DTOs from the Task 5 fixtures, swapped for Task 9 captures later and flagged in the ledger), FAIL, implement, PASS, `flutter analyze`, commit `feat(transfers): bank transfer data layer and money path`.

### Task 8 (mobile): screens

**Files:**
- Create: `lib/features/transfers/presentation/widgets/send_options_sheet.dart` (full-width sheet with "To Timpbills user" and "To bank account"; the bank option shows only when `bankTransfersEnabledProvider`), `widgets/bank_select_sheet.dart` (full-width, searchable list), `pages/bank_account_page.dart` (bank field, account number `BrandTextField`, auto-resolve at 10 digits, `recipient_card` with the account name, a "Recent" row (N5) from `lib/features/transactions/domain/recent_bank_recipients.dart` following the `recent_recipients.dart` pattern, the Timpbills-route note, and Continue going to the P2P amount page with the `recipient_ref`), `controllers/bank_flow_controller.dart`.
- Modify (reuse, no copies): `pages/p2p_amount_page.dart` and `widgets/p2p_confirm_sheet.dart` take a `TransferTarget` (timpbills or bank). For bank: the preview call on Continue, the rows from the copy table, the free counter line, the duty notice and "Send ₦{total}". `pages/p2p_status_page.dart`: bank processing and slow copy, polling `GET /transactions/{ref}` every 3 seconds for 2 minutes, then "We will notify you", never claiming failure. `FEE_CHANGED` re-opens the sheet with the new quote. `balance_card.dart`: the Send pill opens `send_options_sheet`.
- Test: `test/features/transfers/send_options_sheet_test.dart`, `bank_select_sheet_test.dart`, `bank_account_page_test.dart`, extend `p2p_amount_page_test.dart`, `p2p_confirm_sheet_test.dart`, `p2p_status_page_test.dart`.
- [ ] Steps: failing widget tests:
  - Sheets: sheet width equals screen width; bank option hidden when the flag is false.
  - Account page: resolve shows the name and each error; the Timpbills route goes to the free P2P amount page; recent row fills bank and number.
  - Confirm and status: confirm shows Fee "Free" and then "₦10", the duty row from ₦10,000, total and counter line; a double tap sends once; `FEE_CHANGED` refreshes the quote; processing polls then shows the notify copy.

  Then FAIL, implement, PASS, `flutter analyze`, eyeball on the iOS simulator, commit `feat(transfers): send to bank screens`.

### Task 9 (mobile): history, detail, receipt, report

**Files:** Modify `lib/features/transactions/domain/tx_display.dart` (the three types and titles), `tx_detail_components.dart` (rows To, Bank, Account, Fee, Stamp duty, Note, Reference; "Report a problem" also on `bank_transfer`), `shareable_receipt_card.dart`. Test: extend `tx_display_test.dart`, the detail tests and `report_sheet_test.dart`, with fixtures from the Task 10 captures.
- [ ] Steps: failing tests, FAIL, implement, PASS, commit `feat(transactions): bank transfers, fee and stamp duty rows`. Then push `main` (after the backend PR is open). App SOP `timpbills/docs/sop/2026-12-XX-anchor-bank-out-app.md`, checklist ticks, ledger `timp/docs/ledgers/2026-12-XX-anchor-phase6-bank-out/`.

### Task 10: Staging live journey, captures and FE guide (after the lead merges on Adebayo's word)

- [ ] **Step 1:** Staging is on the merge commit. `anchor_bank_out_enabled = true` by SQL. The test user is funded from probe A. No open drift.
- [ ] **Step 2:** Captures to `docs/fe-integration-captures/anchor-phase6-staging/` (placeholders, README maps `[P6-nn]`):
  - Banks list. Resolve: other bank, Providus number of test user 2 (Timpbills route), own number (422), throttle (429).
  - Preview: free; ₦10 (4th of the day); ≥ ₦10,000 with duty.
  - Send ₦100 with a note: 200 `processing`, tx, `GET /wallet` before and after, NIP row, Anchor balance showing the hold.
  - Errors and replays: replay with the same key; same key with a different `expected_fee` (409); `FEE_CHANGED`; 402 short by the duty; limit errors (shared with a P2P earlier the same day).
  - Simulator: `successful` (tx `success`, push, levy `success` for the ₦10,000 one), `failed` (refunds and the fee refund outbox row `completed`), `reversed` after success.
  - Bookkeeping: `notification_logs` rows; admin NIP list; the expected staging drift rows (L20), acknowledged.
  - Webhook: the real `nip.transfer.initiated` payload, if one arrives.
- [ ] **Step 3:** `docs/fe-integration-guide-anchor-bank-out.md` from those captures only.
  - Contents: endpoints, every error string, field traps (`route` decides the flow; `expected_fee` must echo the preview; `status: "processing"` and `"pending"` are both HTTP 200; fee and levy are separate rows linked by `parent_reference`; a replay returns the current status), state machine and polling, and the UX rules (never retry a processing transfer, never claim failure on timeout).
  - Mark **NOT verified live**, with reasons: real settlement timing, real webhook payloads for successful, failed and reversed (simulated only), Anchor's ₦50 fee source, stamp duty deduction, what the recipient's statement shows, name enquiry misses (the sandbox resolves every number), Anchor per-account NIP limits.
  - PR on `docs/anchor-phase6-fe-guide` to `develop`.

### Task 11: Staging APK and the iOS simulator pass (lead; APK only when Adebayo asks)

On the one iOS simulator against staging, as the funded test user:
1. Send opens the options sheet. "To bank account" is there when the flag is on, and gone after switching it off by SQL.
2. Pick a bank by search, type 10 digits: the name appears. Type test user 2's Providus number: the "Timpbills account, free" note appears and the flow becomes the free P2P send.
3. ₦100 with a note: the preview shows Fee "Free" and "Free transfers left today: 2". Send (PIN only if the window expired). The status page shows "Transfer on its way".
4. Lead simulates `successful`: the status updates and a push arrives (on the simulator if push works there, otherwise in `notification_logs`).
5. Send 3 more: the 4th preview shows Fee ₦10 and the counter line. History shows the "Transfer fee" row.
6. ₦10,000: the duty notice and the "Stamp duty" row. Total = amount + fee + 50.
7. Simulate `failed` on one transfer: the balance comes back including the fee, with the "Transfer failed" push. Simulate `reversed` on a successful one: the balance comes back, with the "Transfer returned" push.
8. Tap Send twice fast: one transfer only. Try more than the balance by less than ₦50 on a ₦10,000 transfer: the insufficient message. Try past the daily limit: the limit message.
9. The detail page shows To, Bank, Account, Fee, Stamp duty, Note. "Report a problem" works.

Pass = all nine. Production stays off.

### Task 12: Live proof before users (Adebayo, production, N7)

Needs: prod `ANCHOR_ENABLED` on for staff accounts only, `anchor_bank_out_enabled` true, Master funded for Anchor fees.
1. ₦100 to Adebayo's own bank account. Check: arrival time; whether Anchor's ₦50 came from **Master** and not the user account (Master balance before and after); the real `nip.transfer.successful` payload (scrubbed into captures); what the bank statement shows (N6).
2. ₦10,000 to the same account. Check: whether and when ₦50 stamp duty left the user's Anchor account (balance and transaction list). That sets `anchor_nip_stamp_duty_mode` (N4). Reconciler `matched` afterwards.
3. Anchor's per-account NIP limits are raised to match the tier table (Adebayo with Anchor, as phase 4 L16).
4. The app release with Tasks 7 to 9 is live in both stores.

Then Adebayo opens bank-out to users by setting `anchor_bank_out_enabled`.

## Migrations

One: `202612090001_anchor_bank_out.py`, adding:
- `tx_type_enum` + `bank_transfer`, `transfer_fee`, `levy`, and `book_purpose_enum` + `fee` (autocommit, irreversible, noted).
- The `nip_status_enum`.
- The tables `anchor_nip_transfers` and `anchor_counterparties`.

No data migration. No env change.

## Rollout

PR to `develop`, CD to staging, Task 10, Task 11, mobile release, Task 12, then `anchor_bank_out_enabled` on in prod (Adebayo).

## Rollback

- **Stop bank-out without a deploy:** `anchor_bank_out_enabled = false`. Preview and send return 503, and the app hides "To bank" on the next `GET /wallet`. Settling `pending` transfers continues (the webhook and sweep must keep running so held money resolves). P2P, bills and reports are untouched.
- **Code rollback:** first wait until no NIP row is `sending` and, ideally, none is `pending`. Keep the enum members and the tables (old code must still load `bank_transfer` rows in history). Never downgrade the migration while rows exist.

## Risks and reconciliation story

**Hold vs mirror.**

| When | Anchor holds | Our mirror |
|---|---|---|
| At `PENDING` | exactly the amount (cap 105) | debits amount + fee (the fee really moved by book) + duty reserve |

Anchor's available is then above the mirror by the duty reserve (when that applies). The reconciler skips the user while the transfer is pending (L19), and a stuck row becomes visible after the N3 alert. On success: Anchor's hold becomes a debit and Anchor takes any duty, so the mirror equals Anchor. On failed or reversed: Anchor releases or returns the amount; we credit amount + duty reserve back in the mirror and refund the fee by book transfer (Master to user), so the mirror equals Anchor again.

| Risk | Mitigation |
|---|---|
| Double payout after a timeout | Lookup by reference before any action; `max_attempts=1`; never re-create; a `sending` row blocks new sends (L13, L14); idempotent endpoint |
| Double debit (fee or amount) | Fee through the proven phase 4 keyed debit; amount on key `anchor_nip:<row>:out`; one commit at `PENDING`; row lock in `settle_nip` |
| Double refund | One `settle_nip` with refund keys, row lock and a terminal-state guard; webhook, sweep and simulator all converge there |
| Reversal after success (days later) | `successful` to `reversed` is the one allowed terminal-to-terminal move: amount, fee and duty refunded once, push "Transfer returned". The refund lands even over the cap (spend-locked) |
| Webhook payload is forged or stale | Pointer only: always `verify_transfer` with our key; IP allow-list and signature already in place |
| Stamp duty handled differently on live | Duty mode setting (L7, N4) decided by the live ₦10,000 transfer; the reconciler flags any mismatch as a ₦50 drift; never auto-corrected |
| Anchor's ₦50 fee drains Master | Master float alert (phase 4); `INSUFFICIENT_BALANCE_IN_MASTER_ACCOUNT` maps to 503 plus ERROR (L15); SOP says to fund Master |
| A Timpbills account paid over NIP (fees, slower) | Resolve checks Providus numbers first (L9) |
| Wrong account (user typo) | Name enquiry shown before PIN; signed `beneficiary_ref`; "Report a problem" (L24); no automatic recall |
| Sandbox cannot settle, so staging proof is partial | Staging-only simulator through the real settle code (L20); live-only items listed in the FE guide and proved in Task 12 |
| Simulator leaks into prod | Mounted only for the sandbox env and the sandbox host, re-checked per call, startup test (L20) |
| Name enquiry abuse or cost | Shares the phase 5 lookup throttles (L9) |
| NIP return credit (failed-after-pending or reversed: Anchor debited at create, so a return is a real credit) counted again as inbound "money received" | Phase 3 allow-lists credit only `InboundNIPTransfer` and `NIPTransaction`/`Settlement`/`Credit` with a payment; Task 4 adds an explicit guard that ignores any credit tied to an `anchor_nip_transfers` row (`anchor_nip_return_ignored`), pinned by `test_nip_return_credit_not_treated_as_inbound`; the return shape is live-only (not reproducible in sandbox); a stray double credit shows as reconciler drift (lead 9, 2026-12-08) |
| Stuck `PENDING` for days | Never auto-refunded (N3); alert at 1 hour; "taking longer" copy; ops contact Anchor |

## Sandbox unknowns, stated honestly

1. NIP never settles in the sandbox, so every success, failure and reversal on staging goes through the simulator. Real `nip.transfer.*` payloads arrive only on live (`initiated` may show up on staging; Task 0 checks).
2. The sandbox name enquiry resolves every number to a random name, so "account not found" is unit tested only.
3. Anchor's ₦50 fee source and stamp duty are seen only on live (Task 12). The sandbox held neither (cap 105).
4. Anchor per-account NIP limits read as zeros in the sandbox (phase 5 probe 33), so they cannot be probed.
5. What the recipient's bank statement shows (narration, sender name) is live only.

## Follow-ups (out of phase 6)

- An inbound levy row for credits of ₦10,000 and above, if live shows Anchor takes it (N4).
- Saved beneficiaries management (N5 option c), bulk or scheduled transfers (spec non-goals).
- Moving the fee into the REVENUE account instead of Master (spec 5.6 mentions REVENUE; Master was chosen here to reuse the phase 4 debit unchanged).
- Phase 7: minimum app version gate before advertising bank-out widely.

### Critical Files for Implementation
- /Users/adebayovictor/Documents/mobile/timp/.worktrees/anchor-phase6-plan/app/services/anchor_money_service.py
- /Users/adebayovictor/Documents/mobile/timp/.worktrees/anchor-phase6-plan/app/integrations/anchor/client.py (plus safe_send.py and fake.py)
- /Users/adebayovictor/Documents/mobile/timp/.worktrees/anchor-phase6-plan/app/services/anchor_events.py
- /Users/adebayovictor/Documents/mobile/timp/.worktrees/anchor-phase6-plan/app/services/outbound_limit_service.py
- /Users/adebayovictor/Documents/mobile/timp/timpbills/lib/features/transfers/presentation/widgets/p2p_confirm_sheet.dart (with p2p_amount_page.dart and p2p_status_page.dart)
