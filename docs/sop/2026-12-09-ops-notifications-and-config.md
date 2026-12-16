# SOP: ops notifications, Termii delivery reports, boot-time key checks (2026-12-09)

> Status: PR open to `develop` (branch `fix/ops-notifications-and-config`), not merged. **Before this reaches production, the prod `.env` must hold `TERMII_API_KEY` and `RESEND_API_KEY`, or the API refuses to boot (see item c).**

## What shipped
Three small fixes from the backend follow-up list.
| | Change |
|---|---|
| a | A new transfer report now emails ops (`OPS_ALERT_EMAIL`) as well as logging the ERROR line Sentry reads. |
| b | The Termii `message_id` is stored on the SMS audit row, and `POST /api/v1/webhooks/termii` consumes delivery reports, so we can tell "Termii accepted it" from "the phone got it". |
| c | The API refuses to start outside dev-like environments if `TERMII_API_KEY` or `RESEND_API_KEY` is empty. The five integration factories now share `app.core.config.FAKE_ELIGIBLE_ENVS`. |

## Why
- (a) Reports from users about a wrong transfer were visible only in logs. R10 on the phase 5 follow-up list.
- (b) `notification_logs.status = sent` only meant Termii returned `ok`. The DND route can accept a message and still fail at the carrier (the `C-Alert` rejections). Nothing recorded the outcome.
- (c) With a key missing, the factory quietly built the real client or fake and OTP / reset codes just never arrived. Failing at boot is cheaper than a silent outage. Five copies of the "dev-like environments" set could drift apart.

## How
**a. Ops email.** `transfer_report_service._alert` logs the ERROR line first, then queues `ops_tasks.send_ops_email` (Celery, best effort, wrapped in try/except so a broker or email failure never breaks the report). The body carries the report id, reason and target kind only: no names, amounts, account numbers or free text. With `OPS_ALERT_EMAIL` unset the task returns without sending.

**b. Delivery reports.**
- `TermiiClient.send_otp` / `send_text` now return Termii's `message_id` (the send response is already validated for it). `AuthService._send_otp_sms` stores it in the existing `notification_logs.provider_reference`.
- New nullable columns `delivery_status` (`sent` / `delivered` / `failed`) and `delivered_at`, plus an index on `provider_reference`. `status` keeps its meaning (provider accepted).
- `NotificationLogService.record_delivery_report` rules: `delivered` is final; a later `delivered` repairs an earlier failure (carriers report late); a failure sets `status = failed` and `error = "delivery: <Termii status>"`; non-terminal statuses never downgrade; replays are idempotent; unknown statuses are logged and ignored. It only matches `provider = termii`, `channel = sms`.
- Endpoint `POST /api/v1/webhooks/termii`: HMAC-SHA512 over the raw body, header `X-Termii-Signature`, key `TERMII_WEBHOOK_SECRET`. Secret unset gives 500 (fails closed, same as Sogo). Bad or missing signature gives 401. A valid report always gets 200 (`matched` true/false), because retries cannot help an unknown id.
- Rejected alternative: a new `delivered` value on the Postgres status enum. It needs a hard-to-reverse enum migration and would change what every existing `status = sent` query means.

**c. Boot validation.** A `model_validator` on `Settings` raises when either key is blank and `ENVIRONMENT` is not in `FAKE_ELIGIBLE_ENVS`. Dev, test and CI are unaffected.

## What's involved
- `app/core/config.py`: `OPS_ALERT_EMAIL`, `TERMII_WEBHOOK_SECRET`, `_require_sms_and_email_keys_outside_dev`.
- `app/workers/tasks/ops_tasks.py` (new), `app/workers/celery_app.py`, `app/services/transfer_report_service.py`.
- `app/integrations/termii/{client,fake,signature}.py`, `app/integrations/base.py` (protocol returns `str | None`).
- `app/db/models/notification_log.py`, `alembic/versions/202612110002_notification_log_delivery_report.py`, `app/services/notification_log_service.py`, `app/services/auth_service.py`.
- `app/api/v1/endpoints/webhooks.py` (`/termii`), `.env.example`.
- Five `app/integrations/*/factory.py` files: local `_FAKE_ELIGIBLE_ENVS` removed.

## Verification
- Tests: `tests/core/test_config_provider_keys.py`, `tests/workers/test_ops_tasks.py`, `tests/services/test_transfer_report_service.py`, `tests/integrations/test_termii_delivery_reports.py` (signature hex and base64, status mapping, ordering, replay, bad/missing/unset secret, provider scoping). Config test bases that build a production `Settings` now include both keys.
- Migration: one head (`202612110002`), upgrade, downgrade, upgrade on a scratch Postgres, then the scratch cluster was deleted. `alembic check` shows only drift that predates this change (none on `notification_logs` delivery columns).
- **Not verified live (marked, not guessed):** the real Termii delivery-report body and signature. Termii's docs give field names (`message_id`, `status`, `receiver`, ...) and a status table, but no JSON example for the report, no digest encoding, and do not say where the signing secret is shown. We accept hex or base64 and read `message_id` / `status`. Live Termii was never called. **First real report on staging must be checked** (below).

## Operate / roll back
1. Deploy; the migration is additive.
2. Termii console: set the webhook URL to `https://<api-host>/api/v1/webhooks/termii`.
3. Set `TERMII_WEBHOOK_SECRET` to the secret Termii signs with, and set `OPS_ALERT_EMAIL`.
4. Send one OTP to a staff phone, then: `select status, delivery_status, delivered_at, error from notification_logs where channel='sms' order by created_at desc limit 5;`. If `delivery_status` stays NULL, read the API log for `termii webhook` lines (401 means the secret or digest encoding differs from our assumption).
- Roll back: revert the PR; the extra columns are harmless, and `alembic downgrade -1` drops them.

## Follow-ups
- Confirm the real Termii report shape and signing key on staging; tighten `record_delivery_report` if the docs and reality differ.
- Optional: an ops alert when OTP delivery failures spike (the `delivery:` errors are queryable now).
- Ask Termii about the `C-Alert` route rejections (still open with them).
