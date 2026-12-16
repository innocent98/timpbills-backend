# SOP: notifications inbox (UI gap 16)

## What shipped
An in-app notifications inbox. Every user-facing notification that has push copy now also writes one row to a new `notifications` table. Four endpoints read it: list, unread count, mark one read, mark all read. Branch `feature/notifications-inbox`, PR to `develop` (number in the checklist). Migration `202612180004`.

## Why
The redesigned app has a bell and a Notifications page (ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`, section 16). The page could only show its empty state because the backend kept no user-readable history.

`notification_logs` already exists, but it is the per-channel **delivery audit**: one row per email or push attempt, with provider status and no title, body or read state. It is not an inbox, and reusing it would show one event several times (email plus each device) and leak delivery internals.

## How
- **Write path.** `NotificationService.dispatch` calls `_record_inbox` first, before the email and push channels (`app/services/notification_service.py`). It stores `_push_copy(event, context)`'s title and body, the event name and `context["reference"]`.
  - Written whether or not the user's push preferences allow the push or a device is registered. Preferences decide interruptions; the inbox is the history.
  - Events with no push copy are skipped.
  - Best effort: any failure rolls back and logs a warning, and the push and email still go out. With no DB session (legacy callers and unit tests) it is skipped.
- **Read path.** `InboxService` (`app/services/inbox_service.py`) runs newest-first keyset paging on `(created_at, id)`, behind an opaque base64 cursor; malformed or foreign cursors raise `CursorInvalid` and the API answers 422 `INVALID_CURSOR`.
  - Keyset rather than offset, so new arrivals do not shift the pages. The `id` tiebreak stops same-timestamp rows from being skipped.
  - Every query filters on `user_id`.
  - Mark-read is idempotent and keeps the first `read_at`. Mark-all is one `UPDATE`.
- **API** (`app/api/v1/endpoints/notifications.py`, `app/schemas/notifications.py`):
  - `GET /notifications?limit=1..50&cursor=` returns `{notifications, unread_count, next_cursor}`;
  - `GET /notifications/unread-count`;
  - `POST /notifications/{id}/read` returns `{notification, unread_count}`. A foreign, unknown or malformed id gets the same 404 `NOTIFICATION_NOT_FOUND`; the id is parsed in code, so a garbage id is not a 422 that leaks the format;
  - `POST /notifications/read-all` returns `{marked, unread_count}`.
  - All four sit behind `require_full_auth_gates` and per-user rate limits.
- **Row shape.** `type` is the event value, which is the push payload's `data.event`. `reference` is the push's `data.reference`. The app reuses its push tap routing.
- **Never for anonymised accounts.** `_record_inbox` skips users with `anonymized_at` set. Erasure runs once per user, so a late webhook, a retry or a broadcast (app update reminders) must not write PII back after the purge. Users inside the deletion grace still get rows; they can cancel, and the purge removes the rows at anonymisation. Raised by the automated security review on the first push.
- **Lifecycle.** FK `ON DELETE CASCADE`. The account-deletion anonymisation keeps the user row, so `app/workers/tasks/account_tasks.py` deletes the user's inbox rows explicitly (the bodies hold names, account names and amounts).

Rejected:
- reading `notification_logs` (wrong grain, no copy);
- a separate write call at every event site (about 30 call sites; the dispatcher is the one place that already knows the copy);
- offset paging (unstable under new arrivals).

## What's involved
| Area | Path |
|---|---|
| Model | `app/db/models/inbox_notification.py` (`InboxNotification`, table `notifications`), registered in `app/db/models/__init__.py` |
| Migration | `alembic/versions/202612180004_notifications_inbox.py`: table, `ix_notifications_user_created (user_id, created_at, id)`, partial `ix_notifications_user_unread (user_id) WHERE read_at IS NULL` |
| Service | `app/services/inbox_service.py` |
| Dispatcher hook | `app/services/notification_service.py` (`_record_inbox`) |
| API | `app/api/v1/endpoints/notifications.py`, `app/schemas/notifications.py`, mounted in `app/api/v1/api.py` |
| Deletion purge | `app/workers/tasks/account_tasks.py` |
| Tests | `tests/services/test_inbox_notifications.py`, `tests/api/test_notifications_inbox.py`, addition in `tests/workers/test_anonymize_deleted_accounts.py` |
| Captures, FE guide | `scripts/capture_notifications_inbox.py`, `docs/captures/notifications-inbox/`, `docs/fe-integration-guide-notifications-inbox.md` |

## Verification
- TDD, red before green:
  - 15 service and dispatch tests (incl. no row for an anonymised user, rows still written in the deletion grace): row equals the push copy; no copy means no row; recorded with the push category off; inbox failure keeps the push; no DB means no row; empty reference becomes null; paging; same-timestamp rows; bad cursors; per-user read state.
  - 9 API tests.
  - 1 purge test.
- The existing 14 notification test files (120 tests) pass with the hook in place.
- Migration: one head. On a scratch Postgres 16, upgrade, downgrade -1, upgrade; indexes and the cascade FK checked with `\d notifications`.
- Live captures: 16 calls against local uvicorn. The rows came from the real `NotificationService.dispatch` path.

## Operate / roll back
- No settings. Rows appear for events dispatched after deploy; there is no backfill, since `notification_logs` has no copy to backfill from.
- Roll back: revert the PR and `alembic downgrade` to `202612160001`, which drops the table. Pushes and emails are unaffected either way.

## Follow-ups
- Retention: no cap yet. Suggest pruning read rows older than 180 days in a nightly job once volume is known.
- Amount formatting differs between events' push copy (`₦5000.00` for wallet funded vs `₦2,500.00` for P2P). This is existing copy and now visible side by side in the inbox; worth one pass.
- Broadcast events (app update reminders) write one row per user; fine at today's scale.

## Migration chain
`202612180004` revises `202612180003` (#118). Migration chain agreed with the lead (2026-12-09): `202612170001 -> 202612200001 (#122) -> 202612200002 (#128) -> 202612180003 (#118) -> 202612180004 (#124) -> 202612180001 (#109) -> 202612180002 (#110) -> 202612180005 (#130)`, merged in that order.
