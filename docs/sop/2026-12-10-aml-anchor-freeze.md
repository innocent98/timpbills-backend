# SOP: Anchor account freeze follows the user's access state (AML plan Task 5b, 2026-12-10)

> Status: **PR open to `develop`, not merged** (branch `feature/aml-anchor-freeze`, stacked on `feature/aml-user-access-state` #122, which is stacked on #111). Migration `202612200002` (off `202612200001`). Nothing in production was touched. The sandbox account used for the live checks was left unfrozen.

## What shipped
When compliance suspends or closes a customer, the backend freezes the customer's Anchor deposit account in the background. A frozen account cannot send money, and money sent to it bounces back to the sender. Reactivating lifts the freeze, but only a freeze we placed. A failure never blocks the suspension. A daily reconcile repairs drift, and Anchor's `account.frozen|unfrozen|closed` webhooks are compared and alerted on, never trusted.

## Why
Task 5a stopped a suspended user from signing in and paying, but their account number still took bank transfers in. Anchor's AML requirement (plan 4.1) is to stop rogue users at the bank too, in both directions.

## How
- **Sandbox first.** Before writing code we probed freeze and unfreeze on the real sandbox. Captures and conclusions are in `docs/research/anchor-sandbox-freeze-unfreeze.md` and `docs/research/anchor-sandbox-captures/2026-12-09-aml-5b/`. Findings:
  - unfreeze takes the id in the body (`POST /accounts/unfreeze`);
  - both calls answer 400 when they are repeated ("already frozen" / "not frozen");
  - the first freeze's reason and description are kept;
  - `GET /accounts/{id}` echoes `frozen`, `freezeReason` and `freezeDescription`;
  - the `freezeReason` enum is `FRAUD | BY_CUSTOMER | OTHER | NONE`.
- **One idempotent step, `converge`** (`app/services/anchor_freeze_service.py`). It locks the `anchor_accounts` row `FOR UPDATE` (held across the HTTP call, so two steps for one user run in order), re-reads the user, then:
  - **suspended or closed:**
    - call `freeze_account` with `FRAUD` for `fraud_suspected` and `mule_activity`, else `OTHER`, and the description `aml_<reason_code>` (never the admin's note);
    - the client returns **True only when this call froze it**. Anchor's "already frozen" answer is atomic, so we set `compliance_frozen_at` only on True, or when we already held the claim;
    - on False we read the description back: if it is `aml_*`, an earlier call of ours froze it and its response was lost, so we claim it;
    - otherwise the freeze is someone else's: we alert `anchor_frozen_elsewhere` and never claim it.
  - **any other state, with our claim:**
    - read the freeze back. If it is frozen with a non-`aml_*` description, ours was lifted and someone else re-froze it, so we drop our claim, alert, and leave theirs;
    - otherwise we unfreeze and clear the claim.
  - **Skipped:**
    - accounts frozen by account deletion (`status=frozen`), and any unfreeze once the user is anonymised;
    - users with no deposit account;
    - all of it when `ANCHOR_ENABLED` is off.
  - **Any Anchor error:**
    - roll back and store `compliance_freeze_error` (`<ErrorType>:<status>`, never a body);
    - alert `anchor_freeze_failed` or `anchor_unfreeze_failed` with an ERROR log `ops_alert kind=...` for Sentry and an ops email (ids only);
    - return. The user stays suspended.
- **When it runs.**
  - `sync_anchor_freeze` (Celery) is queued after the commit of every direct restrict, suspend and reactivate, and through `ExecContext.after_commit` for approved reactivations and closes.
  - Queueing never raises: the reconcile catches a missed one.
- **Daily reconcile** (`reconcile-anchor-freezes-daily`, 03:17):
  - which rows: every account where the user is suspended or closed, or we hold a claim, or the last attempt failed;
  - it pages through all of them by keyset (no batch cap, so no row is starved);
  - each row is compared with Anchor. A mismatch alerts `anchor_freeze_mismatch` and converges; a stored failure is retried.
- **Webhooks.**
  - `account.frozen`, `account.unfrozen` and `account.closed` are mapped to `handle_account_freeze_event`, which queues `check_anchor_freeze`: compare and alert, never change state.
  - `account.closed` always alerts (we never close accounts).
  - The payload shape is undocumented and not captured, so it is treated as a pointer only (relationship `account` / `depositAccount`, or a body id ending in `-anc_acc`), and the handler logs its keys so the first real one can be read.
- **Rejected:**
  - reusing `AnchorAccount.status=frozen`, which account deletion owns, so a reactivation would have unfrozen a deleted account;
  - freezing inside the suspend request: an Anchor outage would have delayed stopping a rogue user;
  - trusting webhooks to change state;
  - a pre-check "is it frozen?" before freezing, a race window that the automated security review found;
  - a fixed-size reconcile batch, which starves rows past the cap (same review).
- **Account deletion** (`app/workers/tasks/account_tasks.py`) now locks the same `anchor_accounts` row while it freezes, so a compliance unfreeze cannot slip between its freeze call and its status update. It also clears our claim (`compliance_frozen_at`) when it marks the row frozen.
- **Reconcile robustness.** One bad row (a DB error, say) is rolled back and counted as failed; the rest still run. Webhook key names are filtered to plain identifiers before logging.

## What's involved
| Area | Path |
|---|---|
| Client: freeze (returns bool, reason enum), unfreeze, read freeze | `app/integrations/anchor/client.py` (`FREEZE_REASONS`, `freeze_account`, `unfreeze_account`, `get_account_freeze`, `get_account_frozen`) |
| Fake (matches the sandbox) | `app/integrations/anchor/fake.py` (`freeze_reasons`, `add_deposit_account`, both-direction block) |
| Migration and model | `alembic/versions/202612200002_anchor_compliance_freeze.py`; `app/db/models/anchor_account.py` (`compliance_frozen_at`, `compliance_freeze_error`) |
| Service | `app/services/anchor_freeze_service.py` (`converge`, `check`, `ops_alert`, `enqueue_sync`) |
| Tasks and schedule | `app/workers/tasks/anchor_freeze_tasks.py`; `app/workers/celery_app.py` (include, daily beat) |
| Hooks into access changes | `app/services/user_access_service.py` (`enqueue_anchor_freeze_sync` after commit and in `execute_approved`) |
| Webhooks | `app/services/anchor_events.py` (`account.frozen`, `account.unfrozen`, `account.closed`) |
| Admin view | `app/api/v1/endpoints/admin_user_access.py` (`anchor_freeze` on `GET /admin/users/{id}/access`) |
| Guide | `docs/fe-integration-guide-admin-security.md` section 11.7 and verification rows |
| Live captures | `docs/fe-integration-captures/aml-admin-local/anchor-freeze/` (script `capture_anchor_freeze.py`) |

## Verification
- **Live, against the real Anchor sandbox** (local app, local Celery worker, scratch Postgres and Redis, 2026-12-09). The journey:
  - suspend with `mule_activity`;
  - the sandbox account shows `frozen: true`, `FRAUD`, `aml_mule_activity` within about a second;
  - `/access` shows `frozen_by_us_at`;
  - the AML lift returns 202 and a second admin approves;
  - the sandbox account shows `frozen: false` and `/access` clears.
  - Run twice; the second run is after the review fixes and is the committed one.
- **Tests:**
  - `tests/integrations/test_anchor_unfreeze.py`: client shapes from the captures, idempotency, enum check, fake parity;
  - `tests/services/test_anchor_frozen_reconcile.py`: 31 tests. They cover the plan's five named tests; failure still suspends; restrict does not freeze; never lifting a foreign freeze (before, during and after our call); a re-freeze by someone else; deletion-frozen untouched; reconcile repair, agree, retry and paging; webhooks; and the service wiring end to end with eager Celery.
  - A mutation check removing the enqueue made the two wiring tests fail.
- **Reviews:**
  - the automated security review found the read-then-freeze race and the reconcile batch starvation; both fixed;
  - a fresh-context Opus review found 7 issues. Fixed:
    - a lost freeze response would be treated as someone else's (high);
    - a race between deletion and a compliance unfreeze (medium);
    - a stale claim after deletion;
    - one bad row aborting the reconcile;
    - unfiltered webhook key names in logs.
    - Accepted: the error write after rollback (self-healing via the reconcile), and the row lock held across up to two Anchor calls.
- Neighbouring files pass: 5a access, admin user controls, deletion and anonymiser, Anchor client and fake, and all Anchor webhook and replay tests.
- **Migration:** one head; fresh-DB upgrade, downgrade, upgrade. The downgrade refuses while any account holds a compliance freeze (checked with a seeded row).

## Operate / roll back
- **Turn off:** `ANCHOR_ENABLED=false` makes every task a no-op. Suspension itself still works.
- **Find stuck freezes:** `SELECT user_id, compliance_freeze_error FROM anchor_accounts WHERE compliance_freeze_error IS NOT NULL;`. Watch for Sentry `ops_alert kind=anchor_*`.
- **Repair one now** (instead of waiting for 03:17): `celery call app.workers.tasks.anchor_freeze_tasks.sync_anchor_freeze --args='["<user_id>"]'`.
- **Roll back:** revert the PR. The downgrade refuses while `compliance_frozen_at` is set on any row (dropping it would forget which accounts we froze, so nobody could unfreeze them): reactivate those users, or unfreeze, first.

## Follow-ups
| Item | Note |
|---|---|
| Real webhook payload for `account.frozen/unfrozen/closed` | Not documented or captured; the handler logs the keys of the first one. Tighten the id lookup once seen |
| "Do not freeze" waiver | Plan mentions one for special cases; not built (no case yet) |
| Endpoint-level freeze tests | Async endpoint tests run the eager task inside a running event loop, where `asyncio.run` fails and `enqueue_sync` swallows it; coverage comes from the sync service-level wiring tests. A test helper that runs the task off-loop would close this |
| Retry sooner than daily on failure | Today a failed freeze is retried by the 03:17 reconcile (or by hand). A short backoff retry could be added if failures are seen |
| Admin console display | FE-2: the `anchor_freeze` block and the warning in guide 11.7 |
