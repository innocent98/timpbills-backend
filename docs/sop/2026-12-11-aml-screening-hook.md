# SOP: Screening hook and internal watch list (AML plan Task 10, 2026-12-11)

> Status: **PR open to `develop`, not merged** (branch `feature/aml-screening-hook`). Migration
> `202612260001` (off `202612250005`). Nothing in production was touched. After merge nothing
> needs running: onboarding screening stays off (`aml_screening_enabled = false`) and the
> watch list is empty until compliance adds entries.

## What shipped
- **One provider interface.** `ScreeningProvider.screen(name, dob, ids) -> list[ScreeningMatch]`
  in `app/services/aml/screening.py`, with `NoopScreeningProvider` (the default, N12: no paid
  provider yet), `register_provider()` for a real one and `get_provider(db)` reading the
  `aml_screening_provider` setting. Every caller goes through
  `ScreeningService.screen_subject(...)`, which runs the provider AND the internal watch list.
  Business B6 must reuse this for officers (`subject_type="business_officer"`,
  `context="business"`); no second interface.
- **Internal watch list** (`watchlist_entries`): names, bank accounts, phones, Timpbills users.
  Adding or removing needs two people (compliance asks, a super admin approves:
  `watchlist.add` / `watchlist.remove` approval actions). Removal never allows break-glass
  (`BREAK_GLASS_NOT_ALLOWED`): a lone admin must not be able to free a listed person.
- **Screening evidence** (`screening_results`): one row per check, with outcome
  `clear | match | error` and, for a match, `resolution` `open → false_positive | confirmed`.
- **The gate holds watch-listed payments.** `TransactionGate` step 1 (stored facts) now also
  holds when the payer has an open or confirmed screening match, the payer (name, phone, user)
  is on the list, or the recipient is: a bank account, a Timpbills user (their user id, phone
  and BVN name), the resolved recipient name, or a bill's target phone (airtime and data pass
  `counterparty_phone`). The hold has `source = watchlist`, `rule_code = R13` and appears in
  the existing Holds queue.
- **Rule R13 alert.** Every match raises a high alert through `AlertService.raise_alert`.
- **Onboarding hook.** After a BVN pass, `kyc_service` calls `ScreeningService.screen_after_bvn`
  behind `aml_screening_enabled` (default off).
- **Admin routes** `/admin/aml/watchlist` and `/admin/aml/screening` (section 1 of
  `docs/fe-integration-guide-admin-aml.md`).

## Why
Plan 4.7 and Baseline 5.3: Anchor wants sanctions and PEP screening, and compliance needs a
way to stop payments to accounts named by the police or Anchor before a paid provider exists.

## How (decisions)
- **`aml_alerts` lands here, not in Task 7 (deviation).** Task 7 (the monitoring engine) is not
  built. R13 needs an alert, and Tasks 8 and 11 link to alerts, so this PR adds the table with
  the plan's 4.3 columns and Task 7's interface (`AlertCandidate`, `AlertService.raise_alert(db,
  candidate, shadow)`, unique `dedupe_key`, N7 due dates). No engine, rule rows or alert
  endpoints: Task 7 adds those on top. Told lead 12 on 2026-12-11.
- **No full account number or phone is stored.** Entries keep `value_key` (account: Task 6a's
  HMAC `bank:<hash>`, so it matches `transaction_facts`; phone: new `phone_key`, HMAC of the
  last 10 digits) and a masked `display`. The approval payload is converted to that form at
  request time, so the approvals inbox never holds the raw value either.
- **Names are normalised** (NFKD; all marks and format characters such as zero width,
  variation selectors and bidi controls dropped; Hangul fillers and the braille blank read as
  spaces; common Cyrillic and Greek look-alikes mapped to Latin; punctuation to spaces; lower
  case; words sorted): "OKAFOR, John" = "Jo\u200bhn Okаfor" = "john okafor". A letter from
  another script that is not mapped stays a letter, never a word break. Exact match on that
  form; fuzzy matching and a full Unicode TR39 skeleton come with a real provider (plan 4.7).
- **Watch list = stored fact, fail closed.** A read error in the gate's watch list step refuses
  the payment with 503 `PAYMENTS_UNAVAILABLE`, like the other stored facts. It runs whatever the
  engine mode is: people curate it through approval.
- **The watch list runs before a payment review** (Opus review). An active review used to
  hold first, which hid the hit (no R13, no screening row) and let a review release pay a
  listed recipient. Now only the release of a **watch list** hold skips the step.
- **One savepoint for row, alert and hold.** If a concurrent request for the same payment
  opened the hold first, this request's screening row and alert roll back, so no open match
  is ever left without a hold.
- **Provider = fail open.** A provider error at onboarding records `outcome = error`, sends an
  ops alert and never fails KYC.
- **A released payment passes once.** A reviewer's release of a watch-list hold lets that exact
  payment through once (6b semantics); the next one is held again.
- **Alert dedupe:** onboarding matches dedupe per subject and match set; payment matches once
  per payer, recipient and day (each payment still gets its own hold and screening row).
- **Resolving a match does not release holds.** Holds are released or blocked in the Holds
  queue. `false_positive` stops new holds for that entry and that subject only: a customer
  who shares a listed name is not held on every payment, while the entry still holds anyone
  else, and another entry still holds them.

## What's involved
| Area | Files |
|---|---|
| Models | `app/db/models/aml_alert.py`, `watchlist_entry.py`, `screening_result.py` |
| Services | `app/services/aml/alert_service.py`, `screening.py`, `watchlist_service.py`; `transaction_gate.py` (watch list step); `kyc_service.py` (hook after BVN); `transaction_facts_service.py` (`phone_key`); `admin_approval_actions.py` (two actions); `app_setting_admin_service.py` (two settings) |
| API | `app/api/v1/endpoints/admin_aml.py` (6 routes), `app/api/v1/api.py` |
| Migration | `alembic/versions/202612260001_aml_screening_watchlist.py` |
| Settings | `aml_screening_enabled` (bool, false), `aml_screening_provider` (enum, `noop`); both changed through approval (`aml.rules.request` / `aml.rules.approve`) |
| Tests | `tests/services/aml/test_screening.py` (21), `tests/api/test_admin_aml_watchlist.py` (5), route permission and audit tables |
| Docs | `docs/fe-integration-guide-admin-aml.md` section 1; captures `docs/fe-integration-captures/aml-admin-local/screening/` (21) |

## Verification
- Named plan tests pass: `test_noop_provider_returns_no_matches_and_logs_result`,
  `test_watchlist_hit_raises_r13_and_holds`, `test_expired_entry_ignored`,
  `test_watchlist_edit_needs_approval`; plus fail closed, normalised names and invisible
  characters, payer listed, P2P recipient phone and name, bill target phone, review does not
  hide a hit, lost hold race leaves no row, release once, false positive per subject,
  onboarding off by default and swallowing errors.
- Reviews: automated security review (3 findings, fixed), Opus review (3 medium and 1 low
  fixed; 2 low documented below).
- Touched tests: 306 passed locally (screening, watch list API, admin permissions, admin audit
  log, transaction gate, KYC, approvals, settings). `ruff check app tests` clean.
- Migration: one head; upgrade, downgrade, upgrade clean on scratch Postgres 15; `alembic
  check` shows no drift on the three new tables (the drift it lists is older and untouched).
- 21 live captures against the local app (the one in-process gate call is labelled).

## Operate / roll back
- To screen new customers: approve a `setting.change` of `aml_screening_enabled` to `true`.
  With `noop` it only checks the watch list.
- To plug a provider: implement `ScreeningProvider`, `register_provider("name", factory)`, add
  the name to the setting's `choices`, then change `aml_screening_provider` through approval.
- Roll back: revert the PR and `alembic downgrade 202612250005` (drops the three tables; any
  screening evidence is lost, so export it first if it matters).

## Follow-ups
- Task 7 adds the engine, rule rows and the alert endpoints on `aml_alerts`.
- Task 8 opens a case from an R13 match and raises the risk rating on `confirmed`.
- Fuzzy name matching and date of birth checks arrive with a real provider (after Anchor Q6).
- A watch list hit on a business officer (B6) uses `screen_subject`; B6 decides what it holds.
- Removing an entry does not resolve existing open matches; compliance resolves them (a
  customer's own open match keeps holding until it is resolved). Deliberate: a person decides.
- Account entries match the account number at any bank (the 6a `bank_key` has no bank code).
  This can only over-hold, never miss; adding an optional bank code is a follow-up.
