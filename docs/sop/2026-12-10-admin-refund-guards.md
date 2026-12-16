# SOP: Manual refund guards for P2P and non-failed transactions (2026-12-10)

> Status: PR open against `develop` (branch `fix/admin-refund-guards`), not merged. First task of the AML and admin back-office plan (`docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`, Task 0, audit finding D1).

## What shipped
`POST /api/v1/admin/refunds/{reference}/trigger` now refuses two cases it used to accept:
- **Wallet-to-wallet transfers** (`p2p_sent`, `p2p_received`): 409 `USE_RECALL_FLOW`, always, even with the override flag.
- **A transaction that is not `failed`** (`success`, `pending`, `processing`): 409 `TRANSACTION_NOT_FAILED` unless the body carries `allow_non_failed: true` **and** a reason of at least 20 characters (otherwise 422 `REASON_TOO_SHORT`).

## Why
A manual refund on a P2P transfer credits the sender while the receiver keeps the money, so one click creates money. A refund on a `success` order pays out something that was delivered. The audit found both reachable by any admin today.

## How
Guards sit beside the existing type guards in `app/api/v1/endpoints/admin.py` (`SETTLED_BY_ANCHOR`, `GIFT_CARD_IN_FLIGHT`), so those keep their precedence. The status guard runs after them, just before the refund is created.
Decision: `failed`, `refund_pending`, `refunded` and `refund_failed` pass through, so a repeat trigger on an already refunded transaction is still an idempotent 200 with `was_created=false` (existing behaviour and test kept).
Rejected alternative: requiring `failed` for every call. It would break the idempotent re-trigger and give ops no way to handle a confirmed "paid but never delivered" case.

## What's involved
- `app/api/v1/endpoints/admin.py`: `ManualRefundRequest.allow_non_failed`, `_REFUND_NEEDS_OVERRIDE`, the two guards.
- `tests/api/test_admin_refunds.py`: P2P (both types, failed and success, flag set), non-failed needs flag (3 statuses), flag with short reason, flag with long reason works, failed still works.
- No migration, no config, no new dependency.

## Verification
- Red first: the P2P test failed with a 200 and a refund of 1500.00 on a `p2p_sent` row.
- After the change all 24 tests in `tests/api/test_admin_refunds.py` pass locally against a scratch Postgres (removed afterwards); `ruff check` clean on both touched files. CI runs the rest.

## Operate / roll back
No setup. Revert the PR to restore the old behaviour. The admin console refund form does not send `allow_non_failed` yet; until the console task adds a confirmation for it, refunding a delivered order needs a direct API call.

## Follow-ups
- Recall workflow for P2P (plan Task 11) is where `USE_RECALL_FLOW` leads.
- Console wording for the two new 409 codes and the override (plan FE tasks).
- The refund will move behind maker-checker above a threshold in Task 4.
