# SOP: AML reporting and retention (AML Task 11)

**What shipped:** an STR data package per case (JSON and printable HTML), recording the goAML
reference, a CTR export (NGN 5,000,000.00 and above), a monthly management summary, and the AML
record retention policy.
- Branch `feature/aml-reporting`; PR to develop, stacked on #177 (Task 8), which is stacked on
  #176 (Task 10).
- Plan: `docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`, Task 11 and section 5.8.

## Why

CBN Baseline Standards 5.8 require:
- semi-automated STR and CTR generation;
- internal management reports;
- a governance review before filing.

Section 5.5(b) also asks that thresholds be reviewed yearly, and the alerts-by-rule-and-outcome
table in the summary is that review's evidence. Anchor's Terms put compliance on us (plan
section 3.4), so we must be able to produce these ourselves. The retention rule is N11.

## How

| Piece | Decision | Rejected |
|---|---|---|
| STR package | Collected from the case, the customer, 180 days of transactions, alerts, holds, payment reviews, access changes, notes and the timeline. One JSON shape (`timpbills-str-package/1`), also rendered as escaped HTML for print to PDF. | Generating goAML XML: the schema needs NFIU onboarding we do not have. Filing stays manual on goAML. |
| HTML safety | Every value goes through `html.escape`. The response carries a CSP that allows no script, no network and no framing, plus `no-store` and `nosniff`. | Jinja templates: one static page did not need them. |
| PII | The BVN is always masked (last 4). Phone, email, DOB and address are shown in full only to roles with `users.view`; otherwise they are masked or `"on file"`. | Showing the full BVN: no route anywhere shows it, and STR filing does not need it here. |
| goAML reference | Typed in once (`STR_ALREADY_FILED`). Needs the STR clock to have started (`SUSPICION_NOT_FORMED`). Limited to letters, digits and `. / _ -`. Needs step-up. | Back-filling `suspicion_formed_at` with the filing time: it would make a late filing look on time. |
| CTR | Successful transactions only, `amount >= 5,000,000.00` (inclusive), at most 92 days and 5,000 rows (`truncated`). | Counting failed or pending rows: a CTR reports completed transactions. |
| Summary | Counted by when each thing happened in the month: alerts by rule and status (plus shadow and SLA breaches), screening, cases (opened, closed by decision, open at month end, ageing, SLA breaches, STRs filed by `str_filed_at`), holds, restrictions, approvals with every break-glass use, and the admin access review. | A stored monthly snapshot: on-demand is enough at our size, and each view is audited. |
| Retention | 7 years from the later of case closure and account closure. Nothing is deleted by code. Policy and gaps in `docs/compliance/retention-policy.md`. | An automatic purge: deletion must be a manual, approved step (N11). |
| Permissions | `aml.export` on every route (compliance and super admin). Every export and view is an audit row. | |

## What's involved

| Area | Files |
|---|---|
| Services | `app/services/aml/str_export.py` (package, HTML, STR filed, CTR); `app/services/aml/management_report.py` (summary) |
| API | `app/api/v1/endpoints/admin_aml_reports.py` (4 routes); `app/api/v1/api.py` |
| Settings (AppSetting, strings) | `aml_reporting_entity_name` (default "Timpbills"), `aml_reporting_entity_rc`, `aml_compliance_officer`, `anchor_partner_bank_name` |
| Audit actions | `case.str_export`, `case.str_filed`, `aml.ctr_export`, `aml.summary_view` |
| Tests | `tests/services/aml/test_str_export.py` (7: the four plan tests and three more), `tests/api/test_aml_reports.py` (`test_export_is_audited_and_needs_permission` and the support and finance refusal); permission table (4 rows plus the `aml.export` representative call); audit table (`case.str_filed`) |
| Docs | `docs/compliance/retention-policy.md`; FE guide section 3 in `docs/fe-integration-guide-admin-aml.md`; captures `docs/fe-integration-captures/aml-admin-local/reports/` |
| Migration | none |

## Verification

- `ruff check app tests` is clean, and the touched tests pass. Those are:
  - `tests/services/aml/test_str_export.py` and `tests/api/test_aml_reports.py`;
  - `tests/api/test_admin_permissions.py` and `tests/api/test_admin_audit_log.py`.
- 15 live captures against the local app. They show:
  - support is refused;
  - the JSON and HTML exports work, with their headers;
  - the reference ordering, character and once-only rules hold;
  - the CTR boundary holds (4,999,999.99 out, 5,000,000.00 in, failed out);
  - a bad range or month is refused.

  The placeholder BVN appears in no capture.
- The capture run found a real gap: a reference of `<script>` was accepted. It is now refused,
  with a test.
- Security review points addressed: step-up on recording the reference, and no back-filling
  of the suspicion time.

## Operate / roll back

- Set the reporting entity settings on each environment before the first STR, or the package
  shows nulls.
- No migration, so rolling back is reverting the PR.

## Follow-ups

- Retention gaps 1 to 4 in `docs/compliance/retention-policy.md`. The most urgent is gap 1:
  BVN and NIN are purged at 5 years, but AML records are kept for 7. That needs a decision
  from Adebayo and the lawyer.
- The SAR and FTR formats from 5.8 are not built. Ask Anchor (Q10) whether they want a
  monthly return.
- `docs/compliance/aml-controls-summary.md` rows stay "Planned" until staging captures exist.
- Staging captures, after merge and deploy.
