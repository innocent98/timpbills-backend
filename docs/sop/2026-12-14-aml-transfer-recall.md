# Erroneous transfer recall (AML Task 9)

**What shipped:** staff can now work a wrong-transfer report: record progress, contact the
recipient, hold the money, close with an outcome, or force the money back with a second
admin's approval. Forced reversal is **off by default**. Branch `feature/aml-transfer-recall`
(PR to `develop`).

## Why

A customer could report a wrong transfer, but resolving the report only saved a note, and
manual refunds refuse person to person transfers (`USE_RECALL_FLOW`). There was no way to
return the money inside the product. Task 9 of
`docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`.

## How it works

| Piece | Behaviour |
|---|---|
| Report statuses | `open`, `investigating`, `awaiting_recipient`, `resolved`. One unresolved report per reporter and transfer. |
| On open | Reporter notified, compliance mailbox emailed (`COMPLIANCE_ALERT_EMAIL`, else `OPS_ALERT_EMAIL`), response due in 4 business hours. No hold. |
| Contact recipient | Neutral notice, at most once per 24 h. |
| Hold | Only by an admin who confirms the money was not meant for the recipient. Capped at what is still recoverable; wallet balance check applies. 14 days by default, 90 at most. |
| Decision | Seven outcomes. Every one but `forced_reversal` just closes, releases the hold and tells the reporter. |
| Forced reversal | `recall.decide` asks (`202`), a second admin approves. The approval holds the recipient's money lock, re-checks everything, writes a `TMRV` debit and credit and a `transfer_reversals` row, then sends one Anchor book transfer from recipient to sender. |
| Exactly once | Partial unique index (one live reversal per original transfer), row locks, and the outbox row is never re-sent. |
| After it lands | Report resolved, hold released, both people notified. |

Decisions:

- **It reuses the person to person book transfer path** in reverse (plan). The `TMRV` prefix
  marks a return; returns are excluded from limits, recent recipients, referral
  qualification and AML rules.
- **Never recover the same money twice.** A transfer back from the recipient counts, pending or
  completed, unless a report has tied it to another transfer. We do not guess which transfer it
  was for. `refunded_by_us` also blocks. An automatic first-reported-first allocation was
  written and dropped: it guesses, and a sender could steer it by reporting an older genuine
  payment first.
- **A failed attempt is replaced only when certain:** the provider said it failed or reversed,
  we never sent it, or 24 h have passed. A lookup that finds nothing is not proof.
- **The hold is released only on completion**, so a failed attempt keeps the money in place.
- **Savings pocket money is not taken.**
- **Partial amount is allowed, once** per transfer.
- **Break glass is allowed**, as for other approvals.
- **Support sees less:** no disputed amount, hold, earlier reports or freeze signals.

## What can not be reversed

Money sent to another bank; money the recipient has spent or put in pockets; money already
returned or refunded; anything while the recipient's account is frozen at Anchor or either
account is unusable. The admin sees `recall.blocked_reason` and `message`; the full table is in
`docs/fe-integration-guide-admin-recall.md`.

## What is involved

- Migration `alembic/versions/202612270002_transfer_recall.py` (revises `202612270001`, broadcasts): two
  enum values, ten `transfer_reports` columns, `transfer_reversals`, SLA backfill.
- `app/services/recall_service.py`, `recall_eligibility.py`, `recall_reversal.py`,
  `recall_reference.py`, `app/utils/business_hours.py`, `app/db/models/transfer_reversal.py`.
- `app/api/v1/endpoints/admin_recall.py`; changes to `admin.py` (list filters, resolve
  guard) and `admin_approvals.py` (recall approvals go through `approve_and_send`).
- `admin_approval_actions.py` / `admin_approval_service.py`: action `recall.forced_reversal`,
  `on_requested` hook, locked re-read of the approval row.
- `anchor_money_service.py`, notification service and four email templates.
- FE contract: `docs/fe-integration-guide-admin-recall.md`. No app change needed for the
  report screen.

## Verification

- `tests/services/test_recall_flow.py` (62 tests) and the related admin, money and report
  files on SQLite.
- `tests/pg/test_recall_race.py` on Postgres: two approvals at once move the money once.
- Migration upgrade, downgrade, upgrade on Postgres, one head.
- One Opus review of the money path: one Critical (a returned or refunded transfer could be
  forced again) and one Important (retry trusted the provider's transfer id), both fixed and
  re-checked.
- 48 real responses from the local app with the fake provider:
  `docs/fe-integration-captures/aml-admin-local/transfer-recall/`.
- **Not verified:** real Anchor sandbox, notifications on a device.

## Operate and roll back

- Turn forced reversal on: request `recall_forced_reversal_enabled=true`
  (`aml.rules.request`), second admin approves. Do this only once the terms of use let us take
  money back.
- Set `COMPLIANCE_ALERT_EMAIL` in the environment.
- Two admins with `recall.decide` are needed in practice.
- Watch for log lines `recall_send_unfinished` (a send that did not finish; the sweep should
  pick it up) and the ops alert for a retired attempt that later landed (check both wallets by
  hand).
- Roll back: turn the setting off. The migration downgrade refuses once any reversal exists.

## Follow-ups

- A later, unrelated payment from the recipient to the sender blocks the recall for that
  amount, and cannot be untied.
- An active recall hold can stop the recipient returning the money themselves.
- A deletion requested while the credit is in flight is not refused (incoming transfers have
  the same gap today).
- A send-back closed as not found that lands late is not counted as returned.
- A very unlucky deadlock at approval answers `sending`; the sweep finishes it.
- The recipient's spendable balance is reduced twice while a reversal is being sent (errs
  safe). Their history labels the debit "Transfer sent", and spend summaries count both legs.
- A partial return closes the report.
- The ops alert for a late retired attempt is queued before the commit.
