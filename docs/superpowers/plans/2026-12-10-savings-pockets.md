# Savings Pockets on Our Own Ledger (Implementation Plan)

> **STATUS: APPROVED 2026-12-10 09:56 WAT by Adebayo ("approve all", "for P1, lets make it no interest as you default it"): P1 to P15 = the recommended defaults, plan as written.** P1: no interest. Open items that do not block the build: Anchor's answers S1 to S3, AML Q17, and AML Task 6b merging before Task P2. Nothing here changes production; everything is built and proven on staging behind the `pockets_enabled` setting.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task by task. Steps use checkbox (`- [ ]`) syntax. Every task follows the same loop (write the failing test, see it fail, write the code, see it pass, commit); it is stated once here and not repeated per task.

**Goal:** Let a user set money aside in named pockets with a target and a colour, add money to a pocket and move it back to their balance, and see their progress, without any money leaving their Anchor account and without weakening a single limit, hold or AML control.

**Architecture:** Option A of the feasibility note: **a pocket is an earmark in our database, not an account at Anchor.** Each user keeps the one Anchor deposit account they have today, and `wallets.balance` stays the mirror of that account's whole balance, pockets included, so phase 4 to 7 reconciliation, the tier balance cap and every Anchor call are untouched. What changes is what the user may spend: **spendable = balance minus active wallet holds minus money in pockets**, computed in one helper (`WalletService.available_balance`, introduced by AML Task 6b) and checked by every outbound path under the user's money lock. Moving money into or out of a pocket is a database write under the wallet row lock: instant, free, no Anchor call. Pockets get an append-only entries ledger and history rows so the app can show "Saved to Rent".

**Tech Stack:** FastAPI, sync SQLAlchemy, Alembic, Redis money lock, Celery beat (one nightly check), pytest. Mobile: Flutter (`timpbills` repo), screens from the 2026-12-09 handoff.

**Inputs this plan argues from:**
- Feasibility note `docs/specs/2026-12-10-anchor-cards-savings-feasibility.md` (sections 3, 4 option A, 5, 6, 9.1): Anchor has no savings product with interest, lock or goal on its API; sub-accounts are live only and need Anchor's team.
- AML plan `docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`: wallet holds and `available_balance` (4.2, Task 6b), access states (4.1), the transaction facts table (Task 6a), the follow-up "pocket rails" (section 7), and Anchor question **Q17** (are savings pockets allowed on our account; section 2).
- Tier table decided 2026-12-09: tiers 0 and 1 ₦50,000 a day and ₦200,000 balance; tier 2 ₦200,000 a day and ₦500,000 balance; tier 3 ₦5,000,000 a day and no balance cap (`outbound_limit_service.py`, `wallet_service.py`).
- UI handoff `docs/UI-handoff/Timpbills App.html` (screens Pockets, New pocket, Pocket; Home tile and "Saved" figure; Earn teaser and weekly task) and `SCREEN-INVENTORY-2026-12-09.md` row "Pockets" and flag 2.

## Global Constraints

- **No AI attribution anywhere in git or GitHub.** No branch name containing `claude`. Branch names are given per task.
- **Backend PRs go to `develop`; mobile to `timpbills` `main` by PR.** Builders open PRs and never merge; the lead merges on Adebayo's own "merge #N".
- **Local checks only:** `poetry run ruff check` on touched files, the touched test files, and the migration round trip on a scratch Postgres (remove the container after). Never the full suite, a shard, e2e, coverage or image scans on this Mac; CI runs them. A run not finished in a few minutes is killed. One heavy job at a time. Every sub-session brief repeats this rule.
- **Money never leaves the user's Anchor account for a pocket.** No Anchor call in any pocket path. A pocket move never changes `wallets.balance`.
- **Pockets never make money spendable that is not.** Every outbound path checks `available_balance`, which subtracts holds and pockets, inside the user's money lock.
- **No interest claim anywhere** unless decision P1 changes: copy says "set aside" and "save", never "earn", "interest", "yield" or a rate.
- **Never log** names of pockets together with user ids in ops alerts (pocket names are user text); ids and kobo only.
- **Money is `Decimal` naira (`NUMERIC(14,2)`).** Never floats.
- **Copy for users:** no em dashes, en dashes or hyphens in any user-facing string; design-system components; full-width bottom sheets.
- **Alembic:** chain from the develop head at build time (`202612200002` on 2026-12-10; re-check), filename `YYYYMMDDNNNN_<desc>.py`, one head, upgrade, downgrade, upgrade on a scratch Postgres.
- **Docs per PR:** SOP in `docs/sop/`, FE guide `docs/fe-integration-guide-pockets.md` from **live staging captures only** (gaps labelled inline). The lead ticks `docs/checklist/master-build-checklist.md`; builders do not edit it.

## Review Focus

Easy-to-miss failure modes; each has a pinning test in the owning task.

1. **A send races a pocket deposit.** A bank transfer whose Anchor call is in flight (the mirror not yet debited) and a pocket deposit at the same moment can together promise more money than exists. Pocket moves take the same per-user money lock as sends and count in-flight debits (Task P2).
2. **A path that still checks `balance`.** Any outbound pre-check that reads `wallets.balance` instead of `available_balance` lets the user spend pocket money. A test sweeps every outbound service (Task P2).
3. **A pocket used to dodge a hold.** Compliance holds come before pockets: a deposit into a pocket must never succeed when it would leave the held amount uncovered (Task P2).
4. **Balance falls below the pockets.** A debit we cannot refuse (a reconcile correction, a reward clawback, an Anchor fee or dispute debit) can push the balance below the pocket total. The shortfall is taken from pockets by a fixed rule, recorded and alerted, never left as a negative spendable (Task P2).
5. **A statement that shows money leaving.** `statement_service` treats every non credit type as a debit; pocket rows must not appear there at all, and "spent this week", cashback and limits must ignore them (Task P4).

---

## 1. Decisions (all approved at the defaults, 2026-12-10)

Plain words, one line each.

| # | The question in plain words | Recommended default |
|---|---|---|
| P1 | **Interest.** The handoff promises 15% a year paid daily. Anchor pays us nothing on balances, so Timpbills would pay it out of its own money (₦150,000 a year for every ₦1,000,000 saved), and paying interest on wallet money may count as taking deposits, which needs a licence or a licensed partner. | **No interest.** Pockets are for setting money aside for a goal. Every "15%" and "+₦X today" is removed from the app. We revisit only with a lawyer's yes and a partner who pays the rate, or a capped promotion you budget for. |
| P2 | Can people **take money out of a pocket at any time**? | Yes, any time, instantly, with no fee. No locked pockets in this build. |
| P3 | Does taking money out need the **PIN**? | No. The money only moves back to the user's own balance, and every way of spending it still needs the PIN. Adding money to a pocket needs the PIN, as the handoff shows. |
| P4 | Take out **part** of a pocket, or only everything (the handoff shows only "Take out everything")? | The server supports both; the app ships "Move to balance" for everything first, as the handoff shows. |
| P5 | **How many pockets** per person? | Up to 10 open pockets. |
| P6 | **Smallest amounts** | Add at least ₦100 at a time; target at least ₦1,000 (both from the handoff). |
| P7 | Can a pocket go **past its target**? | Yes. The progress shows 100% and "Goal reached"; the user keeps saving if they want. |
| P8 | **Deleting a pocket** (not in the handoff) | Allowed from a small menu on the pocket. Any money in it goes back to the balance first, in the same step. |
| P9 | Do pockets count toward the **tier balance limit** (₦200,000 for tiers 0 and 1, ₦500,000 for tier 2)? | Yes, automatically: the money is still in the user's account, so balance plus pockets is the same total the limit already covers. Moving money into a pocket does not make room for more. |
| P10 | Do pocket moves use the **daily sending limit**? | No. Nothing leaves the account. |
| P11 | When an account is **restricted** (can receive but not send), can the user still move money between balance and pockets? | Yes, both ways. Nothing leaves the account. When **suspended**, nothing at all (they cannot sign in). |
| P12 | When the balance falls below what is in pockets because of a correction we cannot refuse (rare), what do we take first? | Take from the pocket created most recently first, then the next, record it on each pocket, tell the user in neutral words, and alert our team. |
| P13 | Pockets for users still on the **old Paystack wallet**? | No. Anchor wallets only (everyone moves there in the phase 7 cutover). |
| P14 | The **"Create a savings pocket" weekly task** (₦100 reward on Earn) | Not in this build. Pocket creation records an event the tasks and rewards work can read later. |
| P15 | Do pocket moves show in **History** and in the **account statement**? | History: yes, as "Saved to Rent" and "Moved from Rent". Statement: no, because no money moved in or out of the account. |

## 2. Questions for Anchor (Adebayo sends; the pockets part of AML question Q17)

The AML plan's **Q17** asks whether betting funding, escrow, virtual cards and **savings pockets** are allowed on our account and with what extra controls. Option A needs nothing from Anchor to build; these only matter for the wording and for a later move to a real savings product.

| # | Ask Anchor | Why |
|---|---|---|
| S1 | Are in-app savings pockets kept in our own records (money stays in the customer's deposit account) acceptable under our agreement, and is there wording you require us to use or avoid? | Q17; the copy in 4.7 |
| S2 | Do you offer, or plan, an interest bearing or target savings product on the API, at what rate, and who holds the money? Do you share any revenue on balances? | P1, if it is ever reopened |
| S3 | Can a customer hold more than one `SAVINGS` deposit account, and are sub-accounts available in sandbox? | A later move from option A to a real account per pocket |

## 3. Scope

**In:** create, rename, recolour, retarget and delete pockets; add money (PIN); move money back (all or part); list with total saved and per pocket progress; history rows; `available_balance` across every outbound path; the shortfall rule; AML facts and admin read; feature flag and app version gate; staging proof and FE guide.

**Out (this build):** interest of any kind (P1); locked or fixed term pockets (P2); automatic saving rules (round ups, scheduled saves); shared pockets; the Earn weekly task reward (P14); moving pockets to Anchor sub-accounts or extra accounts (option B or C of the feasibility note).

## 4. Design

### 4.1 The balance model

| Figure | Meaning | Where it comes from |
|---|---|---|
| `balance` | Everything in the user's Anchor account | `wallets.balance` (the mirror), unchanged |
| `pockets_total` | Money set aside in open pockets | `wallets.pockets_total`, kept by the pocket service under the wallet lock |
| `held` | Money under a compliance hold | `wallet_holds` (AML Task 6b) |
| `available_balance` | What the user can spend | `max(balance - held - pockets_total, 0)` |

- **Invariant:** `pockets_total = sum(open pocket balances)` and `pockets_total <= balance`. The first is kept by every write and checked nightly. The second is kept by every outbound path (they check `available_balance`) and, for debits we cannot refuse, by the shortfall rule (P12).
- **Holds before pockets.** `available_balance` subtracts both, so a pocket deposit needs `available_balance >= amount`: if compliance holds ₦50,000 of a ₦60,000 balance, at most ₦10,000 can go into pockets. Moving money out of a pocket is always allowed; it simply becomes spendable only beyond the hold.
- **The tier cap** applies to `balance` as today (P9). Pocket moves never change `balance`, so they never trip or clear the over cap lock.
- **Why one Anchor account and not sub-accounts:** sub-accounts are live only, need Anchor's team and leave us reconciling a shared ledger; extra accounts per customer are not documented (feasibility note 4). The pocket API is kept small so either can replace the storage later without an app change.

### 4.2 Data model (migration `YYYYMMDDNNNN_savings_pockets.py`)

- `savings_pockets`: `id uuid pk`, `user_id fk` (index), `name varchar(30)` (trimmed, 2 to 30 characters), `target_amount numeric(14,2)` (≥ ₦1,000, ≤ ₦100,000,000), `colour` enum of the five handoff colours (`#5B3FE6`, `#067647`, `#B54708`, `#C11574`, `#1D2939`, stored as names `violet, green, amber, pink, ink`), `balance numeric(14,2)` with `CHECK (balance >= 0)`, `status open|closed`, `goal_reached_at null`, `created_at`, `updated_at`, `closed_at`. Index `(user_id, status)`.
- `savings_pocket_entries` (append only; a trigger refuses update and delete, as the audit log does): `id`, `pocket_id`, `user_id`, `kind deposit|withdrawal|close|shortfall`, `amount numeric(14,2) > 0`, `pocket_balance_after`, `transaction_id fk null`, `idempotency_key text unique null`, `created_at`.
- `wallets.pockets_total numeric(14,2) not null default 0` with `CHECK (pockets_total >= 0)`. No database check against `balance`: a debit we cannot refuse must still land; the shortfall rule restores the invariant in the same transaction.
- `transactions` gets two types: `pocket_deposit` and `pocket_withdrawal`, status `success` at once, `meta = {pocket_id, pocket_name}`, amount the moved amount. They do **not** change `wallets.balance` and are not counted types for limits.
- Settings (bounded, changed through the AML approval flow): `pockets_enabled` (bool, staging first), `pockets_max_open` (10), `pocket_min_deposit` (₦100), `pocket_min_target` (₦1,000).

### 4.3 Money paths

All pocket writes run inside `AnchorMoneyService.money_lock(user_id)` (the Redis lock every send already takes), then lock the wallet row (`SELECT ... FOR UPDATE`) and then the pocket row, in that order everywhere (no deadlock).

**1. Add money to a pocket (deposit).**
1. Checks: `pockets_enabled`, Anchor wallet (P13), access state `active` or `restricted` (P11), pocket `open`, amount ≥ `pocket_min_deposit`, PIN verified, idempotency key not used.
2. Under the locks: `available_balance(user)` minus any in-flight outbound money (`_p2p_in_flight` counts the user's pending Anchor debits; for pockets we need the amount, so a new `in_flight_outbound_total(user_id)` sums open outbox rows) must be ≥ amount, else 422 `INSUFFICIENT_BALANCE` (the existing code and message).
3. Write: pocket `balance += amount`, `wallets.pockets_total += amount`, entry `deposit`, transaction `pocket_deposit` `success`, `goal_reached_at` set the first time balance reaches target. Commit. No notification (the user is looking at it).

**2. Move money back to balance (withdrawal).**
1. Checks: `pockets_enabled`, access state `active` or `restricted`, pocket `open`, `0 < amount <= pocket balance` (amount omitted means all, P4). No PIN (P3). Idempotency key.
2. Under the locks: pocket `balance -= amount`, `wallets.pockets_total -= amount`, entry `withdrawal`, transaction `pocket_withdrawal` `success`. Commit.

**3. Delete a pocket (close).** Same as a withdrawal of everything plus `status = closed`, entry `close`, in one transaction (P8). A closed pocket is read only and drops out of the list.

**4. Every outbound path (bills, gift cards, betting, ePIN, P2P, bank transfer, later card funding).** Their pre-check already moves from `balance` to `available_balance` in AML Task 6b; this plan only makes `available_balance` subtract `pockets_total` too. Because they all run under the same money lock, a send and a pocket deposit cannot interleave.

**5. Debits we cannot refuse (the shortfall rule, P12).** Called inside `WalletService.debit` and the reconcile correction after the mirror is lowered: if `balance < pockets_total`, take `pockets_total - balance` from open pockets, newest first, each with a `shortfall` entry and a `pocket_withdrawal` transaction marked `meta.reason = "balance_correction"`; send the user one neutral notice ("We moved ₦{amount} from your pockets back to your balance to cover a balance correction."); raise an ops alert with ids and kobo only.

**6. Account deletion.** Deletion already refuses a non zero balance (`WALLET_NOT_EMPTY`); with pockets inside the balance, an empty balance means empty pockets. The deletion step closes any open pockets (all zero) in the same transaction. A suspended or restricted user cannot start deletion (existing rule).

**7. Nightly check.** A beat job compares `wallets.pockets_total` with the sum of open pockets, each pocket with the sum of its entries, and `pockets_total <= balance`, and alerts on any mismatch.

### 4.4 Endpoints

All under `/api/v1`, user auth, 403 `FEATURE_DISABLED` while `pockets_enabled` is off, 426 `APP_UPDATE_REQUIRED` from the existing version gate for builds without pockets.

| Method and path | Body | Answer |
|---|---|---|
| `GET /pockets` | none | `{total_saved, available_balance, pocket_count, max_pockets, min_deposit, min_target, pockets: [{id, name, colour, balance, target_amount, progress_percent, left_to_save, goal_reached, created_at}]}` (one call feeds the list, the split bar and the Home "Saved" figure) |
| `POST /pockets` | `{name, target_amount, colour}`, `Idempotency-Key` | 201 with the pocket |
| `GET /pockets/{id}` | none | the pocket plus its last 20 entries |
| `PATCH /pockets/{id}` | any of `{name, target_amount, colour}` | the pocket |
| `POST /pockets/{id}/deposits` | `{amount, pin}`, `Idempotency-Key` | 201 `{pocket, available_balance, transaction}` |
| `POST /pockets/{id}/withdrawals` | `{amount?}`, `Idempotency-Key` | 201 `{pocket, available_balance, transaction}` |
| `DELETE /pockets/{id}` | none | 200 `{moved_to_balance, available_balance}` |
| `GET /wallet` (changed) | none | adds `available_balance`, `pockets_total` and `held` (if Task 6b has not added them already); **`balance` keeps meaning the whole account** so older app builds do not break |
| Admin `GET /admin/users/{id}/pockets` | none | pockets and entries, read only, permission `users.view`; pocket names shown to admins (support may need them) |

Errors the app must handle (exact strings fixed by the captures): 400 `POCKET_NAME_INVALID`, 400 `POCKET_TARGET_TOO_LOW`, 400 `POCKET_AMOUNT_TOO_LOW`, 409 `POCKET_LIMIT_REACHED`, 404 `POCKET_NOT_FOUND`, 409 `POCKET_CLOSED`, 422 `INSUFFICIENT_BALANCE` (existing), 422 `POCKET_AMOUNT_ABOVE_BALANCE` (withdrawal larger than the pocket), PIN errors (existing codes and lockout), 403 `POCKETS_NOT_AVAILABLE` (Paystack wallet, P13), 423 `ACCOUNT_RESTRICTED` only for suspended or closed (restricted users may move money, P11).

**Field nesting trap for the FE guide:** `GET /wallet` `balance` is the whole account and includes pockets; the Home screen must show `available_balance` as the spendable figure and `pockets_total` as "Saved". The prototype subtracts pocket deposits from the shown balance; the server does the same through `available_balance`, not by changing `balance`.

### 4.5 Tier caps interaction (tier table of 2026-12-09)

| Tier | Daily sending | Balance limit | What pockets change |
|---|---|---|---|
| 0 and 1 | ₦50,000 | ₦200,000 | Nothing. Balance plus pockets together stay within ₦200,000 because pockets are inside the balance. Pocket moves use no daily limit. |
| 2 | ₦200,000 (₦100,000 a transfer) | ₦500,000 | Same, within ₦500,000. |
| 3 | ₦5,000,000 | none | Same, no cap. |

An over cap lock (money landed above the cap) blocks sending as today; pocket moves stay allowed because nothing leaves (P11). A tier upgrade that clears the lock is unaffected.

### 4.6 AML and account freeze interaction (the AML plan follow-up "pocket rails")

| Situation | Effect on pockets |
|---|---|
| Restricted (receive only) | Moves both ways allowed; no money can leave the account through any path, so pockets cannot be used to move money out. |
| Suspended or closed | No sign in, so no moves. The Anchor freeze (AML Task 5b) freezes the whole account, pockets included; nothing to do at Anchor for pockets. |
| Wallet hold | Holds come first (4.1): money cannot be moved into a pocket if that would leave the hold uncovered. A hold can cover money that is in pockets; it shows on the admin view, and the user can still move it back to the balance, where it stays unspendable. |
| Transaction gate | Not called for pocket moves: they are not a rail (nothing leaves). The gate keeps running on every send. |
| Monitoring | Pocket moves write `transaction_facts` rows with direction `internal` and counterparty `pocket:<uuid>`; AML rules ignore `internal` by default. One new alert only rule seeded off: many pocket deposits and full withdrawals within an hour, as a signal only (cheap to add, may help spot automation on stolen sessions). |
| Admin | Pockets appear on the user detail and the timeline (AML Task 6a) as internal moves. No admin action can move money between pockets and balance. |
| Tipping off | Pocket screens never mention holds or reviews; a held amount shows only through `available_balance`. |

### 4.7 Screens and every state (handoff Pockets, New pocket, Pocket; with decisions applied)

| Screen | States the app must show | Data |
|---|---|---|
| **Home** | Pockets button in the quick actions; "Saved" figure on the balance card (`total_saved`); spendable figure is `available_balance` | `GET /wallet`, `GET /pockets` |
| **Earn** | The dark "15% Yearly interest on Pockets" tile is replaced (P1) by "Pockets. Set money aside for rent, school fees or a new phone." opening Pockets. The weekly task "Create a savings pocket" stays out (P14). | none |
| **Pockets list** | Loading; **empty** ("Save for what matters", button "Create a pocket"); **list** with TOTAL SAVED, the colour split bar (pockets with money only), "N pockets", one tile per pocket (initial, name, saved, percent, "of target"), dashed "New pocket" tile; "+ New" in the header; **at the limit** (10 pockets: "+ New" and the dashed tile disabled, line "You can have up to 10 pockets"); feature off (screen hidden). The green "15% a year" badge and "+₦X today" are removed (P1). | `GET /pockets` |
| **New pocket** | Preview card in the chosen colour; "What are you saving for?" (2 to 30 characters); "Target amount" (at least ₦1,000); five colours; Create disabled until valid; server errors inline (name, target, limit reached); the line "Interest is added to your pocket every day at 15% a year." is removed (P1). | `POST /pockets` |
| **Pocket** | Percent "of target"; "saved of target"; "Left to save" (zero when reached); **goal reached** (100%, "Goal reached"); the "Interest 15% a year" row removed (P1); Add money card with "Balance {available_balance}", amount field, quick chips ₦1k, ₦5k, ₦10k, ₦20k; Add money disabled below ₦100 or above `available_balance`; PIN sheet; **success** (receipt "Saved to {name}"); **empty pocket** (Move to balance disabled); Move to balance ("Take out everything in this pocket") with a confirm sheet; a menu with Rename, Change target, Change colour, Delete pocket (P8) and a delete confirm that says the money goes back to the balance. | `GET/PATCH/DELETE /pockets/{id}`, deposits, withdrawals |
| **History and transaction detail** | Rows "Saved to {name}" and "Moved from {name}" with the pockets icon; detail without "Send again", "Redo" or "Report issue" (the prototype already excludes pocket rows from send again). | `GET /transactions` |
| **States the handoff does not draw** | Not enough balance (inline under the amount); account restricted (moves still work; no special state); shortfall notice in the inbox (P12); Paystack wallet ("Pockets will be ready after your account upgrade"); app too old (existing update prompt). | as above |

Proposed copy (no dashes): "Save for what matters"; "Rent, school fees or a new phone. Give each goal its own pocket."; "Create a pocket"; "What are you saving for?"; "Target amount"; "Goal reached"; "Left to save"; "Move to balance"; "Take out everything in this pocket"; "Delete this pocket? ₦{amount} will go back to your balance."; "You can have up to 10 pockets"; "Saved to {name}"; "Moved from {name}".

## 5. File structure (new and changed)

| Kind | Files |
|---|---|
| Models | `app/db/models/savings_pocket.py`, `savings_pocket_entry.py`; `wallet.py` (`pockets_total`); `_enums.py` (two transaction types, pocket enums) |
| Services | `app/services/pocket_service.py` (create, update, deposit, withdraw, close, shortfall); changed `wallet_service.py` (`available_balance` subtracts pockets; shortfall hook in `debit`), `anchor_money_service.py` (`in_flight_outbound_total`), `anchor_reconcile_service.py` (shortfall after a correction), `statement_service.py`, `spend_summary_service.py`, `spend_categories.py`, `transfer_report_service.py` (refuse pocket rows), `account_deletion_service.py` (close pockets), `notification_service.py` (shortfall notice), `transaction_facts_service.py` (internal direction; the service comes with AML Task 6a) |
| API | `app/api/v1/endpoints/pockets.py`; `wallet.py` (new fields); admin read route |
| Workers | nightly consistency check in an existing beat module |
| Tests | `tests/services/test_pocket_service.py`, `tests/services/test_available_balance_paths.py`, `tests/api/test_pockets.py`, `tests/pg/test_pocket_entries_append_only.py` |

## 6. Tasks (ordered, small PRs)

| Task | Branch | Size | Opus review |
|---|---|---|---|
| P1 Models, migration, settings, flag | `feature/pockets-models` | M | no |
| P2 Pocket service, locks, `available_balance`, shortfall | `feature/pockets-ledger` | L | **yes** (money, locks, invariant) |
| P3 Endpoints and wallet fields | `feature/pockets-api` | M | no |
| P4 History, statement, spend, reports, deletion, facts | `feature/pockets-integrations` | S | no |
| P5 Admin read and nightly check | `feature/pockets-admin` | S | no |
| P6 Mobile screens | `timpbills` `feature/pockets-screens` | L | no (routine review) |
| P7 Staging proof, captures, FE guide, SOP | `docs/pockets-guide` | M | no |

**Dependency:** P2 builds on AML Task 6b (`wallet_holds`, `available_balance`, branch `feature/aml-transaction-holds`). If 6b has not merged when P2 starts, P2 waits for it rather than adding a second helper.

### Task P1: Models, migration, settings, flag (size M)

- [ ] Tables, columns and enums from 4.2; append only trigger on entries; settings with bounds in `setting_bounds.py`.
- [ ] Tests: `test_pocket_balance_non_negative`, `test_entries_append_only` (Postgres), `test_pocket_types_not_counted_for_limits`, migration round trip on a scratch Postgres.

### Task P2: Pocket service, locks, available balance, shortfall (size L, Opus)

**Interfaces:** `PocketService.create(user, name, target, colour, key) -> Pocket`; `.update(user, pocket_id, **fields)`; `.deposit(user, pocket_id, amount, key) -> MoveResult`; `.withdraw(user, pocket_id, amount | None, key) -> MoveResult`; `.close(user, pocket_id) -> MoveResult`; `.cover_shortfall(db, user_id) -> Decimal` (called with the wallet row already locked). `WalletService.available_balance` subtracts `pockets_total`. `AnchorMoneyService.in_flight_outbound_total(user_id) -> Decimal`.

- [ ] Tests (**Review Focus 1 to 4**): `test_deposit_moves_no_anchor_money_and_keeps_balance`, `test_deposit_refused_above_available`, `test_deposit_counts_in_flight_bank_transfer`, `test_concurrent_send_and_deposit_cannot_overspend` (Postgres, two threads), `test_every_outbound_path_uses_available_balance` (bills, gift cards, betting, ePIN, P2P, bank transfer: each refuses spending pocket money), `test_deposit_cannot_leave_hold_uncovered`, `test_withdraw_allowed_under_hold`, `test_withdraw_all_when_amount_omitted`, `test_restricted_user_can_move_both_ways`, `test_suspended_user_refused`, `test_paystack_wallet_refused`, `test_max_open_pockets`, `test_idempotent_deposit_same_key`, `test_goal_reached_set_once`, `test_close_moves_money_back_then_closes`, `test_shortfall_takes_newest_pocket_first_and_alerts`, `test_shortfall_after_reconcile_correction`, `test_pocket_moves_never_touch_over_cap_lock`.
- [ ] Implement 4.3 paths 1 to 5 with the lock order money lock, wallet row, pocket row.

### Task P3: Endpoints and wallet fields (size M)

- [ ] Tests: one per endpoint and error code in 4.4, `test_wallet_balance_still_whole_account`, `test_wallet_returns_available_and_pockets_total`, `test_feature_flag_off_returns_403`, `test_old_build_gets_426`, `test_pin_required_for_deposit_not_withdrawal`, `test_other_users_pocket_is_404`.

### Task P4: History, statement, spend, reports, deletion, facts (size S)

- [ ] Tests (**Review Focus 5**): `test_statement_excludes_pocket_rows`, `test_spent_this_week_excludes_pocket_rows`, `test_report_issue_refused_on_pocket_row`, `test_history_labels_saved_to_and_moved_from`, `test_deletion_closes_empty_pockets`, `test_facts_row_internal_direction`.

### Task P5: Admin read and nightly check (size S)

- [ ] Tests: `test_admin_pockets_needs_users_view`, `test_admin_pockets_read_audited`, `test_nightly_check_alerts_on_mismatch_ids_only`.

### Task P6: Mobile screens (timpbills, size L)

Every state in 4.7, copy from 4.7, the Home "Saved" and spendable figures from `GET /wallet`, the flag and version gate. Remove every interest mention (P1) from Pockets, New pocket, Pocket and Earn.

### Task P7: Staging proof, captures, FE guide, SOP (size M)

Run the pockets journey on staging with `pockets_enabled` on: create, invalid name and target, deposit with PIN, deposit above available, deposit with a compliance hold in place, partial and full withdrawal, delete with money, tenth and eleventh pocket, restricted user, statement and history after. Captures to `docs/captures/pockets/`, FE guide `docs/fe-integration-guide-pockets.md` from them (placeholders obviously fake), SOP `docs/sop/2026-12-xx-savings-pockets.md`. The shortfall path is proved by test and an admin triggered staging correction; if that cannot be run live it is labelled so in the guide.

### Build order and parallelism

```
P1 -> P2 (after AML 6b) -> P3 -> P4 -> P5
                          P3 on staging -> P6 mobile
P7 last
```

One backend builder for P1 to P5 (they share files), one mobile builder for P6 once P3 is on staging.

## 7. Test and capture plan

| Layer | What proves it |
|---|---|
| Unit and service | The test names in each task. |
| Concurrency | `test_concurrent_send_and_deposit_cannot_overspend` on Postgres with real row locks and the money lock. |
| Path sweep | `test_every_outbound_path_uses_available_balance` fails if any outbound service still checks `balance`. |
| Migration | One head, upgrade, downgrade, upgrade on a scratch Postgres, container removed. |
| Staging | Task P7 journey, live captures only, gaps labelled. |
| CI | Full suite, e2e and scans run in CI only. |

## 8. What is still unknown

- Anchor's view of in-app pockets (S1, the pockets part of AML Q17). Not a build blocker; a wording and launch question.
- The interest economics and licence question (P1). Out of this build by default; reopening it needs a lawyer and a funding source first.
- AML Task 6b's final names for `available_balance` and `wallet_holds`: this plan uses the names on `feature/aml-transaction-holds` today; P2 adopts whatever merges.

## 9. Rollout and rollback

Staging only, behind `pockets_enabled` and the app version gate. Production needs Adebayo's go and AML Task 6b live. Rollback: switch `pockets_enabled` off (pockets stay visible with "Move to balance" working, so nobody's money is stuck; creation and deposits stop), revert the PRs, and only after every pocket is empty and closed, run the migration downgrade.

## 10. Self-review

- **Brief coverage:** sub-balances inside the wallet 4.1 and 4.3; move in and out 4.3; goals (target, progress, goal reached) 4.2 and 4.7; interest decision P1 (default out); tier caps 4.5; AML and freeze 4.6; data model 4.2; endpoints 4.4; tasks 6; tests 7; every handoff screen state 4.7; Q17 noted in section 2.
- **Consistency:** `available_balance`, `money_lock`, `wallet_holds`, `transaction_facts`, `OverCapPolicy` match develop and the AML plan.
- **Proportion:** task bodies carry interfaces, test names and decisions; code is the builders'.
