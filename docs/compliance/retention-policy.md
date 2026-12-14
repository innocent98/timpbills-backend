# AML record retention policy

Status: **draft for Adebayo and his lawyer or accountant to confirm** (decision N11 in
`docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`). Written 2026-12-11 with AML Task 11.

## The rule

Keep AML records for **7 years from the later of case closure and account closure**. The CBN
AML/CFT Guidance Note asks for at least 5 years. Anchor's own policy keeps data 5 years after last
use. Our 7 years covers both.

**Nothing is deleted by code in this build.** Deleting an AML record after its retention period is a
manual step, approved by a second admin and recorded in the audit log. That step is not built yet.

## What is kept, and how the code protects it

| Record | Where | How it is protected | Retention marker |
|---|---|---|---|
| Admin audit log (every admin view, export and write) | `admin_audit_log` | DB trigger blocks UPDATE, DELETE and TRUNCATE; hash chain | none: kept forever, no delete path |
| AML cases | `aml_cases` | no delete route | `retain_until` = closure + 7 years, set by the decision |
| Case timeline | `aml_case_events` | append only (DB trigger) | follows the case |
| Case attachments (evidence) | `aml_case_attachments` | append only (DB trigger); sealed with AES-GCM; sha256 checked | follows the case |
| Case links | `aml_case_links` | no delete route | follows the case |
| Customer risk rating history | `user_risk_rating_events` | append only (DB trigger) | follows the customer |
| AML alerts, screening results, watch list | Task 10 tables | no delete route | no marker yet (gap 2) |
| STR filing (goAML reference and time) | `aml_cases.str_reference`, `str_filed_at`, plus a `str_filed` event | set once (`STR_ALREADY_FILED`) | follows the case |
| STR, CTR and summary exports | not stored; generated on request | each export is an audit row (`case.str_export`, `aml.ctr_export`, `aml.summary_view`) | the audit row |
| Transactions | `transactions` | no delete route | kept with the account (anonymise and retain) |

Deleting an account **anonymises** the customer and keeps the row
(`project_account_deletion`). Cases, alerts and transactions stay linked to the anonymised
customer.

## Known gaps (for the lawyer and the next build)

1. **BVN and NIN are purged after 5 years, but AML records are kept for 7.** `purge_expired_pii`
   (`app/workers/tasks/account_tasks.py:32`, `PII_RETENTION_DAYS = 5 * 365 + 1`) removes the
   encrypted BVN and NIN 5 years after an account is anonymised. A case on that customer then
   outlives the identifier it was about. The STR export already shows only the last 4 digits of
   the BVN. Decide one of these:
   - extend the purge to 7 years for customers with an AML case;
   - keep the last 4 digits only on the case;
   - accept 5 years for identifiers.
2. **Alerts, screening results and attachments carry no `retain_until`.** They live as long as
   their case or customer, and nothing deletes them. Add the marker when the manual purge step is
   built.
3. **No purge step exists.** When one is built, it must:
   - list records past `retain_until`;
   - need maker-checker;
   - skip anything linked to an open case or a law enforcement request (legal hold);
   - write an audit row per record.
4. **Backups** follow the database backup policy (devops runbook), not this one. Confirm the
   backup retention is not shorter than 7 years for AML tables, or document why it may be.

## Customer disclosure

The privacy notice must say that records are kept at least 5 years after last use, even after
account deletion (Task 14, `docs/compliance/privacy-notice-aml-draft.md`). It must never say why
a particular record is kept (no tipping off).
