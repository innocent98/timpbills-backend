# SOP: broadcast notifications

## What shipped

An admin can compose a push message to every app user, test it on their own phone, have
a second admin approve it, and watch delivery counts. Branch
`feature/broadcast-notifications`. Spec: `docs/specs/2026-12-14-broadcast-notifications-design.md`.
FE guide: `docs/fe-integration-guide-broadcasts.md`.

## Why

There was no way to tell users about a new service, an outage or a policy change short
of the Firebase console, which has no approval, no audit, no respect for user
preferences and no inbox entry.

## How

| Decision | Choice |
|---|---|
| Delivery | Our own server in batches of 100, 20 sends at a time. Not FCM topics, not the Firebase console |
| Isolation | Own Celery queue `broadcasts` and own `broadcast-worker` service, so a send to everyone never delays receipts or money jobs |
| Exactly once | `broadcast_recipients` ledger: inbox row written once, push attempted at most once. A worker that dies mid batch leaves rows marked `failed` after a timeout, never re-sent |
| Approval | Existing `AdminApprovalService` (`broadcast.send`), payload frozen at submit; a changed broadcast is refused as stale. Break-glass self approval covers the one-admin period |
| Types | `announcement` (new `announcements` preference, default on) and `promotion` (existing `promotions`, default off) |
| Limits | Promotions: 2 per person per rolling 7 days, 8am to 8pm Lagos. Postgres advisory lock so two promotions cannot both pass the cap |
| Outage | A batch of 5 or more with nothing accepted goes back to `pending` and is retried next minute, at most 10 times. A read or write timeout is never retried (the push may have arrived), so it counts as `failed` |
| Dead tokens | Deleted only on FCM `UNREGISTERED` |
| Cancel | Rows still waiting become `skipped`; a batch already in flight records its own result |

Turning announcements off stops the push only; the inbox entry is still written. Not
opting in to promotions means nothing at all.

## What is involved

| Area | Files |
|---|---|
| Data | `alembic/versions/202612270001_broadcasts.py`: `broadcasts`, `broadcast_recipients`, `notification_preferences.announcements`, `notifications.destination` |
| Rules, audience, send, compose | `app/services/broadcast_{rules,audience,sender,service}.py` |
| API | `app/api/v1/endpoints/admin_broadcasts.py` (`/admin/broadcasts`) |
| Approval | `admin_approval_actions.py` (`broadcast.send`), `admin_approval_service.py` (`on_requested`, `on_closed` hooks) |
| Permissions | `broadcasts.manage`, `broadcasts.approve`: super admin only |
| Worker | `app/workers/tasks/broadcast_tasks.py`, `celery_app.py` (route + one minute beat) |
| Compose | `broadcast-worker` in `docker-compose.yml` and `docker-compose.prod.yml` |

## Verification

- Unit and API tests: `tests/services/test_broadcast_rules.py`, `tests/services/test_broadcast_sender.py`,
  `tests/api/test_admin_broadcasts.py`, `tests/workers/test_broadcast_queue.py`, plus the
  touched preference, inbox and permission tests.
- Migration: upgrade, downgrade one, upgrade on a scratch Postgres.
- Live: `scripts/capture_broadcasts.py` against a local server and a real Celery worker
  on `-Q broadcasts`, with the fake push client (`docs/captures/broadcasts/`).
- Not verified: real FCM delivery, a device tap, staging.

## Operate

- **Deploy:** the CD `up -d` starts `broadcast-worker`. No new secrets. It reads the same
  `.env` and Firebase file as `worker`.
- **Memory:** the new container is capped at 384 MB and 0.5 CPU
  (`BROADCAST_WORKER_MEM_LIMIT`, `BROADCAST_WORKER_CPUS`). Check the VPS has that spare
  before the production release.
- **After deploy, check:** `docker ps` shows `*_broadcast_worker` healthy. If broadcasts
  sit at `scheduled`, the worker is not running.
- **Stop a send:** Cancel in the console. Delivered messages stay.
- **Test send:** needs an app account whose verified email equals your admin email.
- **Roll back:** revert the code; `alembic downgrade` one step drops the two tables, the
  two columns and with them any opt-outs saved for announcements. Remove the
  `broadcast-worker` container (`docker compose up -d --remove-orphans`).

## Follow-ups

- Email as a second channel.
- Audience groups.
- Add `savings_pockets` to `DESTINATIONS` once the app registers the Pockets screen (it is
  left out so a broadcast can never open nothing).
- Transactional push still treats FCM `NOT_FOUND` and `INVALID_ARGUMENT` as a dead token
  (behaviour from before this change; broadcasts do not). A wrong `FCM_PROJECT_ID` could
  delete tokens that way.
