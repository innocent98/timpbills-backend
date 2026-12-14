# AML monitoring engine, rules and alerts (Task 7)

**What shipped:** a transaction monitoring engine with 14 rules, an alert queue for
compliance, and two rules that can pause a payment. Off by default. Branch
`feature/aml-monitoring-engine` (PR to `develop`).

## Why

Anchor requires AML monitoring before live access (NFIU baseline 5.5). Task 7 of
`docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`. Screening (Task 10), cases
(Task 8) and reporting (Task 11) build on the alerts added here.

## How it works

| Piece | Behaviour |
|---|---|
| Setting `aml_engine_mode` | `off` (default), `shadow` (alerts marked `shadow`, nothing paused), `live`. Changed by approval only. |
| `aml.run_rules` | Celery beat, every 5 minutes. Looks at what is new since a stored cursor, with a 10 minute overlap; first run looks back 24 h, never more than 48 h. |
| Rules | `aml_rules` rows (thresholds, severity, action, version). A change is a partial edit that a second admin approves. |
| Alerts | `aml_alerts`. One per finding (dedupe key plus a cooldown of the rule's window). Shadow and live keys are separate, so a shadow run never hides a real alert. |
| Gate | R04 and R07 (only these) pause a payment, only when mode is `live` and the rule is enabled with action `hold`. The gate fails open if a rule errors. |
| Ops email | new high alerts, a failing rule (once a day), health findings, overdue alerts (once a day). |

Decisions:

- **R04 high** means 3 episodes each with a credit of at least ₦500,000. The plan says
  "3 or more times and ₦500,000 or more"; a total would always be met by three ₦200,000 credits.
- **R04 keeps pausing** payments that take from a completed episode, unless a payment a
  reviewer released went through and is part of that same episode. An episode can also be completed where the gate is not asked
  (card spend, shadow mode, a rule error), so "already complete" alone is not a reason to stop.
- **R08, and R09 on a network address, alert again only when the count doubles**, because a
  mobile network address can be shared by thousands of accounts. R09 on one phone alerts for
  each further account.
- **R09 stores a keyed hash** of device ids and IP addresses, never the value.
- **A rule that keeps failing** holds the cursor for 48 h, then the engine moves on.
- **R13** is not an engine rule; screening (Task 10) raises it.
- **`to-case`** (turn an alert into a case) is not here. It ships with cases (Task 8).
- Routes: rule edits are `PUT /admin/aml/rules/{code}`.

## What is involved

- Migration `alembic/versions/202612250007_aml_monitoring.py`: `aml_alerts`, `aml_rules`
  (14 seeded rows) and `ix_transactions_created_at` (built `CONCURRENTLY`).
- `app/services/aml/` (engine, `rules/`, `gate_rules`, `alert_service`, `alert_admin`,
  `rule_service`), `app/api/v1/endpoints/admin_aml_alerts.py`,
  `app/workers/tasks/aml_tasks.py`, `app/workers/celery_app.py`.
- `transaction_gate.py` now includes the AML hold rules.
- New `security_events` rows: PIN lockout, a further device, Face ID login turned off
  (read by R08 and R15). The table already existed.
- Approval action `aml.rule.update`; audit actions `aml.alert.view`, `aml.alert.update`,
  `aml.rule.update`. Permissions `aml.work`, `aml.rules.request`, `aml.rules.approve`.
- FE contract: `docs/fe-integration-guide-admin-aml.md`.

## Verification

- `tests/services/aml/`, `tests/api/test_admin_aml_alerts.py` and the admin guard tests
  (permissions, audit log, transaction gate) on SQLite.
- `tests/pg/test_aml_engine_pg.py` and the wallet hold concurrency test on Postgres.
- Migration upgrade, downgrade, upgrade on Postgres, one head.
- 29 real responses captured from the local app:
  `docs/fe-integration-captures/aml-admin-local/alerts/`.
- **Not done:** `live` mode has not run against a real environment; the beat schedule has
  not been watched running.

## Operate

1. Deploy. Nothing happens while the mode is `off`.
2. Shadow run (7 days on staging, plan N6): compliance asks
   `PUT /admin/settings/aml_engine_mode` `{"value": "shadow", "reason": "..."}`; a super
   admin approves. Watch alert volume per rule and tune thresholds.
3. Go live: the same route with `live`. R04 and R07 then pause payments; review them in Holds.
4. **Turn it off:** set the mode to `off` (stops the engine and the pauses), or set one
   rule's `action` to `alert` or `enabled` to false. Holds already made stay until released.
5. **Roll back code:** revert the PR, then `alembic downgrade 202612250006` (drops the alerts
   and rules).

## Follow-ups

- The 7 day shadow run on staging, then thresholds review, before `live`.
- R14 freeze mismatch only runs when Anchor is enabled.
- Retention: alerts are never deleted by code; the 7 year rule (plan N11) is manual.
- Device rules stay quiet until app builds send the install id.
