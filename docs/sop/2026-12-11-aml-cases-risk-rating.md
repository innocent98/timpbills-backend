# SOP: AML cases, notes, attachments and customer risk rating (AML plan Task 8, 2026-12-11)

> Status: **PR open to `develop`, not merged** (branch `feature/aml-cases`, stacked on
> Task 10's `feature/aml-screening-hook`, PR #176: merge that first). Migration
> `202612260002` (off `202612260001`). Nothing in production was touched. After merge
> nothing needs running: every customer starts at risk rating `low` and there are no cases.

## What shipped
- **Cases** (`aml_cases`): `AML-YYYY-NNNN` numbers, one customer per case, status
  `open → investigating → pending_decision → closed`, priority (from the linked alerts'
  severity unless set), source (`alert | manual | transfer_report | anchor_request |
  law_enforcement`), assignee, SLA due time (N7, same rule as alerts), decision and reason,
  the STR clock (`suspicion_formed_at`, due 24 hours later), `str_reference` and
  `str_filed_at` (filled by Task 11), `retain_until` = closed + 7 years (N11).
- **Timeline** (`aml_case_events`, append only): opened, updated, linked, note, attachment,
  attachment download, suspicion formed, decision.
- **Links** (`aml_case_links`): alerts (an alert is in one case only; linking escalates it),
  transactions (by reference), transfer reports and screening rows. Every target must exist
  and be about the case's customer.
- **Notes** in `admin_notes` (append only). The generic `/admin/notes` route now also refuses
  a note on a case that does not exist.
- **Attachments** (`aml_case_attachments`, append only): PDF, PNG or JPG decided by the file's
  own bytes (a declared type that disagrees is refused), 5 MB at most, filename stripped of any
  path and quotes, sha256, content sealed with AES-GCM bound to the attachment id
  (`sealed_bytes`, N13). Download needs a fresh second factor, is audited and evented before
  the bytes are sent, and is checked against the stored sha256. The body size middleware
  stops an upload over about 6 MB before it is spooled.
- **Decisions** (every one needs a written reason of 10+ characters, Guidance 5.2.1):
  `clear`, `refer_to_anchor`, `refer_to_authorities`, `file_str` record and close;
  `restrict` and `suspend` run `UserAccessService` with reason code `aml_alert` and the case id
  (so the 4.1 effects, audit and maker-checker on lifting apply unchanged); `close_account`
  opens the 4.1 `user.close` approval (202). Acting decisions raise the risk rating to high.
  On an account already restricted or suspended for another reason, the decision writes an
  access event with `aml_alert` and the case id, so lifting it needs a second admin.
- **Customer risk rating**: `users.aml_risk_rating` (`low | medium | high`, default low) with
  append only `user_risk_rating_events`. Raised to high by a case decision that acts on the
  customer or by a confirmed sanctions or PEP screening match on the customer; set by hand by
  compliance; **lowering from high needs a second admin** (`user.risk_lower`, no break-glass).
  A new trigger on an already high customer is recorded (high to high) and makes any lowering
  asked for before it fail with `RISK_RATING_NEW_EVIDENCE`.
- **Routes** under `/admin/aml/cases` and `/admin/aml/users/{id}/risk`, all `aml.work`
  (compliance, super admin). FE guide section 2.
- **No tipping off test** (`tests/api/test_no_tipping_off.py`): scans every email template,
  every sentence in `notification_service`, and every customer refusal code and message.

## Why
Plan 4.4 and Baseline 5.4 / 5.5: Anchor requires case management with recorded decisions,
evidence and a customer risk rating before live access. CBN Guidance Note 5.2 forbids tipping
off the customer.

## How (decisions)
- **Notes reuse `admin_notes`** (already append only from Task 6b) instead of a new table.
- **Decision atomicity.** The case decision, its event, audit row and risk change are flushed,
  then `UserAccessService.restrict/suspend` commits them together with the access change; if
  the access change is refused, all of it rolls back. For `close_account` the approval
  service's commit carries the case decision. A customer already restricted or suspended is
  recorded as `access: already_limited` and nothing is reapplied.
- **A closed case stays closed** but still takes notes (the record grows, never changes).
  A `PATCH` cannot close a case; only a decision does.
- **Assignee must hold `aml.work`** (need to know).
- **Risk raise on screening** only when the screening subject is the customer themself
  (`subject_type=user`); a confirmed match on a payment recipient does not change the payer.
- **`close_account` closes the case at once** with the approval id on it; the account closes
  when a second admin approves. If the approval is rejected the case keeps its decision
  (follow-up below).
- **Support referrals deferred** (plan 4.4 workflow): support has no case route at all today.

## What's involved
| Area | Files |
|---|---|
| Models | `app/db/models/aml_case.py` (5 tables), `app/db/models/user.py` (`aml_risk_rating`) |
| Services | `app/services/aml/case_service.py`, `app/services/aml/risk_rating.py`; `watchlist_service.resolve_screening` (risk raise); `admin_approval_actions.py` (`user.risk_lower`) |
| API | `app/api/v1/endpoints/admin_aml_cases.py` (12 routes), `app/api/v1/api.py`; `admin_tx_controls.py` (case note target must exist and goes through `CaseService.add_note`); `app/middleware/body_size_limit.py` (attachment cap) |
| Migration | `alembic/versions/202612260002_aml_cases_risk_rating.py` (append only triggers reuse `business_append_only_block`) |
| Tests | `tests/services/aml/test_case_service.py` (18), `tests/api/test_admin_cases.py` (6), `tests/api/test_no_tipping_off.py` (10), route permission and audit tables |
| Docs | FE guide section 2; captures `docs/fe-integration-captures/aml-admin-local/cases/` |

## Verification
- Named plan tests pass: `test_notes_cannot_be_edited_or_deleted`,
  `test_attachment_wrong_type_or_over_5mb_rejected`, `test_attachment_encrypted_at_rest`,
  `test_download_is_audited`, `test_decision_suspend_runs_user_access_service`,
  `test_clear_decision_requires_reason`, `test_support_has_no_case_access`,
  `test_no_tipping_off` (three scans plus a self-check), `test_lowering_high_rating_needs_approval`.
- Bounded local run: AML services, case API, tipping off, admin permissions and audit tables,
  user access, approvals, admin user controls. `ruff check app tests` clean.
- Migration: one head; upgrade, downgrade, upgrade clean on scratch Postgres 15; triggers
  present on the three append only tables; `alembic check` shows no drift on them.
- 36 live captures against the local app (two non-HTTP steps labelled).
- Opus review of the whole diff: 1 high (a decision on an already limited account skipped
  maker-checker on lifting), 2 medium (upload size before spooling; a stale risk lowering over
  new evidence), 4 low (case numbers past 9999, generic case notes off the timeline, a missing
  key gave a 500, model and migration check constraint). All fixed with tests.

## Operate / roll back
- Nothing to switch on. Compliance opens cases from the console.
- Roll back: revert the PR and `alembic downgrade 202612260001` (drops the case tables and the
  rating column; export cases first if any exist, they are 7 year records).

## Follow-ups
- Support referral ticket that compliance promotes to a case (plan 4.4 workflow).
- Reflect a rejected `user.close` approval back on the case (today the case keeps
  `close_account` with the approval id; the console shows the approval's status).
- `retain_until` uses case closure; N11 also counts account closure (whichever is later):
  Task 11's retention note covers it, nothing is purged by code.
- `POST /admin/aml/alerts/{id}/to-case` (added 2026-12-14 on the re-stack) opens a case from one
  open alert; alert detail now shows `case_id`, the customer's cases and risk rating.
