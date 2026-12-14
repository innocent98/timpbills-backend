# Broadcast notifications: implementation plan

**Goal:** Super admins send announcements and promotions to all users as inbox entry plus push, with two-person approval.

**Architecture:** A `broadcasts` table plus a `broadcast_recipients` ledger. A dedicated Celery queue and worker claim recipients in batches. Approval goes through the existing `AdminApprovalService`.

**Tech:** FastAPI, SQLAlchemy 2 (sync), Alembic, Celery, Next.js admin console, Flutter.

**Spec:** `docs/specs/2026-12-14-broadcast-notifications-design.md`

## Global constraints

- Title 1..65, body 1..240; no long dashes, emails or 10+ digit runs (spec C11).
- Promotions: 2 per rolling 7 days; 08:00 to 19:59 `Africa/Lagos`.
- Permissions `broadcasts.manage`, `broadcasts.approve`: superadmin only.
- No AI attribution in commits. Local runs: ruff, ruff format, mypy, and only the touched test files.

## Review focus

1. Two runs (beat tick and approval enqueue) on one broadcast: nobody gets two pushes or two inbox rows.
2. Cancel while a batch is in flight: later batches do not send; counts stay truthful.
3. A user who turns promotions off, or is suspended, after the audience was frozen: nothing reaches them.
4. FCM down or payload rejected: no token is deleted, the audience is not burned.
5. An admin edits or resubmits around an approval: only the approved text can go out.

## Tasks (TDD: write the named tests first)

### 1. Schema, preference, permissions, events
Files: `alembic/versions/2027xxxx_broadcasts.py`, `app/db/models/broadcast.py`, `notification_preference.py`, `inbox_notification.py`, `app/schemas/{notification_preference,notifications}.py`, `app/api/v1/endpoints/users.py`, `app/services/{notification_service,admin_permissions}.py`, `app/workers/tasks/notification_tasks.py` untouched.
Interfaces: `Broadcast`, `BroadcastRecipient`, `NotificationEvent.announcement|promotion`, `NotificationCategory.announcements`.
Tests: `tests/services/test_notification_gating.py` (both events categorised; `announcements` defaults on), `tests/api/test_users_notification_prefs*.py` (GET/PATCH carry `announcements`), `tests/api/test_admin_permissions.py`.

### 2. Content rules and drafts
Files: `app/services/broadcast_rules.py` (`clean_copy`, `clean_destination`, `clean_schedule`, `in_promotion_window`, `DESTINATIONS`), `app/services/broadcast_service.py` (`create`, `update`, `cancel`, `reach`, `counts`, `send_test`, `serialize`), errors `BroadcastError(code,status,message)`.
Tests: `tests/services/test_broadcast_rules.py`, `tests/services/test_broadcast_service.py`.

### 3. Approval and endpoints
Files: `app/services/admin_approval_service.py` (`ActionSpec.on_requested`, `on_closed`), `admin_approval_actions.py` (`broadcast.send`), `app/api/v1/endpoints/admin_broadcasts.py`, `app/api/v1/api.py`.
Tests: `tests/api/test_admin_broadcasts.py`: self-approve refused without break-glass; break-glass flagged and audited; reject returns to draft; edit refused while pending; only superadmin; test send goes only to the matching verified account.

### 4. Sender, queue, worker
Files: `app/services/broadcast_sender.py` (`BroadcastSender(db, push).run(deadline_seconds=50)`), `app/workers/tasks/broadcast_tasks.py` (`run_broadcasts`, `enqueue_run`), `app/workers/celery_app.py` (include, `task_routes`, beat), `docker-compose.yml`, `docker-compose.prod.yml` (`broadcast-worker`).
Tests: `tests/services/test_broadcast_sender.py`: audience skips; prefs; cap; window; no duplicates on a second run; cancel; dead token; outage requeue. `tests/workers/test_broadcast_queue.py`: route and compose consumer exist.

### 5. Admin console (marketing `develop`)
`app/platform-admin/broadcasts/`, sidebar entry, `lib/admin-api.ts`, tests next to the page.

### 6. App (`feature/ui-redesign`)
`announcements` toggle, opt-in sheet, `destination` routing from push, banner and inbox. Tests for routing, prefs page and sheet.

### 7. Review and docs
Opus review of the backend; live captures (`scripts/capture_broadcasts.py`); `docs/fe-integration-guide-broadcasts.md`; `docs/sop/2026-12-14-broadcast-notifications.md`; PRs to `develop`.
