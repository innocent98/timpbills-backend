# FE integration guide: broadcast notifications

Spec: `docs/specs/2026-12-14-broadcast-notifications-design.md`. Two consumers:
the **admin console** (compose, approve, watch) and the **Flutter app** (preferences,
push, inbox).

Every JSON block below is copied from a response captured against the running app by
`scripts/capture_broadcasts.py` (local uvicorn, real Celery worker on the `broadcasts`
queue, scratch Postgres and Redis, **fake push client**). IDs, emails and tokens are
placeholders. Nothing here was captured on staging or with real FCM; see the
verification table at the end.

Admin calls use the admin session cookie. Writes also send `X-CSRF-Token`. All admin
broadcast endpoints need the `broadcasts.manage` permission (super admin only).

## The flow in one picture

```
draft --submit--> pending_approval --approve--> scheduled --worker--> sending --> sent
  ^                    |
  +--reject/expire-----+          cancel: allowed from draft, pending_approval,
                                          scheduled and sending
```

| status | what the console shows and allows |
|---|---|
| `draft` | edit, send a test, submit, cancel |
| `pending_approval` | read only; approve or reject through `/admin/approvals`, or cancel |
| `scheduled` | approved, not started; cancel |
| `sending` | live counts; "stop" (cancel) stops what has not gone out |
| `sent` | final |
| `cancelled` | final |

**Approved is not sent.** After approval the status is `scheduled`, even with no send
time. The worker picks it up straight away (and every minute as a fallback). Poll
`GET /admin/broadcasts/{id}` every 3 to 5 seconds while it is `scheduled` with no
`scheduled_at` (or one that has passed) or `sending`; stop at `sent` or `cancelled`.
A promotion approved outside 8am to 8pm Lagos stays `scheduled` (or `sending`, if the
window closed midway) until the window opens: say so on screen instead of spinning.

## Admin endpoints
### GET /admin/broadcasts/meta

Limits and choices. Do not hard code them.

Status `200`, capture `01-meta.json`:

```json
{
  "success": true,
  "data": {
    "destinations": [
      {
        "code": "home",
        "label": "Home"
      },
      {
        "code": "add_money",
        "label": "Add money"
      },
      {
        "code": "send_money",
        "label": "Send money"
      },
      {
        "code": "airtime",
        "label": "Airtime"
      },
      {
        "code": "data",
        "label": "Data"
      },
      {
        "code": "electricity",
        "label": "Electricity"
      },
      {
        "code": "cable",
        "label": "Cable TV"
      },
      {
        "code": "gift_cards",
        "label": "Gift cards"
      },
      {
        "code": "betting",
        "label": "Betting"
      },
      {
        "code": "epin",
        "label": "Recharge card pins"
      },
      {
        "code": "savings_pockets",
        "label": "Savings pockets"
      },
      {
        "code": "cards",
        "label": "Virtual cards"
      },
      {
        "code": "earn",
        "label": "Earn"
      },
      {
        "code": "account_limits",
        "label": "Account limits"
      },
      {
        "code": "verification",
        "label": "Identity verification"
      },
      {
        "code": "notification_settings",
        "label": "Notification settings"
      }
    ],
    "title_max": 65,
    "body_max": 240,
    "promotion_window": {
      "start_hour": 8,
      "end_hour": 20,
      "timezone": "Africa/Lagos"
    },
    "promotions_per_week": 2
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

### GET /admin/broadcasts/reach?type=announcement|promotion

Expected reach, for the compose screen before anything is saved.

Status `200`, capture `02-reach-announcement.json`:

```json
{
  "success": true,
  "data": {
    "recipients": 4,
    "push_recipients": 2,
    "devices": 2,
    "not_opted_in": 0,
    "weekly_limit_reached": 0
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```
Status `200`, capture `03-reach-promotion.json`:

```json
{
  "success": true,
  "data": {
    "recipients": 1,
    "push_recipients": 1,
    "devices": 1,
    "not_opted_in": 3,
    "weekly_limit_reached": 0
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

| field | meaning |
|---|---|
| `recipients` | people who get the inbox entry |
| `push_recipients` | of those, people with push on for this type and at least one device |
| `devices` | devices that will be pushed |
| `not_opted_in` | left out because they have not turned promotions on. Always 0 for announcements |
| `weekly_limit_reached` | left out because they already had 2 promotions in the last 7 days |

The numbers are an estimate. The audience is frozen when sending starts, not when you
look or approve.

### POST /admin/broadcasts (create a draft)

`POST /admin/broadcasts`

```json
{
  "type": "announcement",
  "title": "Virtual cards are here",
  "body": "Create a naira card in the app.",
  "destination": "cards"
}
```

Status `201`, capture `11-create.json`:

```json
{
  "success": true,
  "data": {
    "id": "PLACEHOLDER-ID-1",
    "type": "announcement",
    "title": "Virtual cards are here",
    "body": "Create a naira card in the app.",
    "destination": "cards",
    "status": "draft",
    "scheduled_at": null,
    "created_at": "2026-12-14T14:11:59.304054+00:00",
    "created_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "approved_by": null,
    "approved_at": null,
    "test_sent_at": null,
    "started_at": null,
    "completed_at": null,
    "cancelled_at": null,
    "cancelled_by": null,
    "cancel_reason": null,
    "counts": {
      "recipients": 0,
      "sent": 0,
      "failed": 0,
      "no_device": 0,
      "push_off": 0,
      "skipped_limit": 0,
      "skipped": 0,
      "pending": 0
    },
    "approval": null,
    "reach": {
      "recipients": 4,
      "push_recipients": 2,
      "devices": 2,
      "not_opted_in": 0,
      "weekly_limit_reached": 0
    }
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

Request fields: `type` (`announcement` or `promotion`), `title` (max `title_max`),
`body` (max `body_max`), optional `destination` (a `code` from meta, or null) and
optional `scheduled_at` (ISO 8601 with offset). Unknown fields are rejected.

`scheduled_at` is stored and returned in UTC. Show and collect it in Lagos time.

### GET /admin/broadcasts (list)

Query: `status`, `limit` (1 to 100, default 25), `offset`. Newest first.

`GET /admin/broadcasts?limit=2`
Status `200` (trimmed), capture `35-list.json`:

```json
{
  "success": true,
  "data": {
    "items": [
      {
        "id": "PLACEHOLDER-ID-8",
        "type": "announcement",
        "title": "Virtual cards are here",
        "body": "Create a naira card in the app.",
        "destination": "cards",
        "status": "cancelled",
        "scheduled_at": "2026-12-17T09:00:00+00:00",
        "created_at": "2026-12-14T14:12:02.453787+00:00",
        "created_by": {
          "id": "PLACEHOLDER-ID-2",
          "email": "composer@example.com",
          "full_name": "Composer"
        },
        "approved_by": null,
        "approved_at": null,
        "test_sent_at": null,
        "started_at": null,
        "completed_at": null,
        "cancelled_at": "2026-12-14T14:12:02.473323+00:00",
        "cancelled_by": {
          "id": "PLACEHOLDER-ID-2",
          "email": "composer@example.com",
          "full_name": "Composer"
        },
        "cancel_reason": "plans changed",
        "counts": {
          "recipients": 0,
          "sent": 0,
          "failed": 0,
          "no_device": 0,
          "push_off": 0,
          "skipped_limit": 0,
          "skipped": 0,
          "pending": 0
        },
        "approval": null,
        "reach": null
      }
    ],
    "total": 3,
    "limit": 2,
    "offset": 0
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```
Empty list:

Status `200`, capture `04-list-empty.json`:

```json
{
  "success": true,
  "data": {
    "items": [],
    "total": 0,
    "limit": 25,
    "offset": 0
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

### GET /admin/broadcasts/{id}

A delivered broadcast, approved by a second admin:

Status `200`, capture `23-get-sent.json`:

```json
{
  "success": true,
  "data": {
    "id": "PLACEHOLDER-ID-1",
    "type": "announcement",
    "title": "Virtual cards are here",
    "body": "Make a naira card in the app.",
    "destination": "cards",
    "status": "sent",
    "scheduled_at": null,
    "created_at": "2026-12-14T14:11:59.304054+00:00",
    "created_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "approved_by": {
      "id": "PLACEHOLDER-ID-4",
      "email": "approver@example.com",
      "full_name": "Approver"
    },
    "approved_at": "2026-12-14T14:12:01.139225+00:00",
    "test_sent_at": "2026-12-14T14:11:59.413725+00:00",
    "started_at": "2026-12-14T14:12:01.408242+00:00",
    "completed_at": "2026-12-14T14:12:01.484757+00:00",
    "cancelled_at": null,
    "cancelled_by": null,
    "cancel_reason": null,
    "counts": {
      "recipients": 4,
      "sent": 2,
      "failed": 0,
      "no_device": 1,
      "push_off": 1,
      "skipped_limit": 0,
      "skipped": 0,
      "pending": 0
    },
    "approval": {
      "id": "PLACEHOLDER-ID-3",
      "action_type": "broadcast.send",
      "summary": {
        "body": "Make a naira card in the app.",
        "type": "announcement",
        "title": "Virtual cards are here",
        "destination": "cards",
        "broadcast_id": "PLACEHOLDER-ID-1",
        "scheduled_at": null
      },
      "redacted": false,
      "status": "executed",
      "reason": "launch day",
      "requested_by": {
        "id": "PLACEHOLDER-ID-2",
        "email": "composer@example.com",
        "full_name": "Composer"
      },
      "requested_at": "2026-12-14T14:12:01.059735+00:00",
      "expires_at": "2026-12-15T14:12:01.059735+00:00",
      "decided_by": {
        "id": "PLACEHOLDER-ID-4",
        "email": "approver@example.com",
        "full_name": "Approver"
      },
      "decided_at": "2026-12-14T14:12:01.131612+00:00",
      "decision_reason": "Checked the text.",
      "self_approved": false,
      "executed_at": "2026-12-14T14:12:01.131612+00:00",
      "you_can_approve": false,
      "you_can_reject": false
    },
    "reach": null
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

**Counts.** `recipients` is the total of the other seven. `sent` = accepted by FCM for
at least one device (not "opened", not even "shown"). `no_device` and `push_off` people
**still have the inbox entry**. `failed` = FCM refused every device. `skipped_limit` =
hit the weekly promotion cap at send time. `skipped` = account closed, suspended or
opted out after the audience was frozen, or still waiting when the broadcast was
cancelled. `failed` can include a push that timed out and may still have arrived. `pending` includes rows being sent right now.
All are 0 until sending starts.

### PATCH /admin/broadcasts/{id} (draft only)

Send only the fields you change. `null` clears `destination` or `scheduled_at`.
Response is the full broadcast object.

`PATCH /admin/broadcasts/PLACEHOLDER-ID-1`

```json
{
  "body": "Make a naira card in the app."
}
```

Any edit clears `test_sent_at`: what was tested is no longer what would be sent.

### POST /admin/broadcasts/{id}/test

No body. Sends to the app account whose **verified email equals the admin's email**.
Limited to 10 a minute.

Status `200`, capture `15-test.json`:

```json
{
  "success": true,
  "data": {
    "devices": 1,
    "delivered": 1
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```
`devices` is how many devices that account has, `delivered` how many FCM accepted.
`devices: 0` is a success (the inbox entry exists, there is nothing to push to): tell
the admin to sign in to the app on a phone.

### POST /admin/broadcasts/{id}/submit

Needs an authenticator code entered in the last 5 minutes (step up).

`POST /admin/broadcasts/PLACEHOLDER-ID-1/submit`

```json
{
  "reason": "launch day"
}
```

Status `200`, capture `17-submit.json`:

```json
{
  "success": true,
  "data": {
    "id": "PLACEHOLDER-ID-1",
    "type": "announcement",
    "title": "Virtual cards are here",
    "body": "Make a naira card in the app.",
    "destination": "cards",
    "status": "pending_approval",
    "scheduled_at": null,
    "created_at": "2026-12-14T14:11:59.304054+00:00",
    "created_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "approved_by": null,
    "approved_at": null,
    "test_sent_at": "2026-12-14T14:11:59.413725+00:00",
    "started_at": null,
    "completed_at": null,
    "cancelled_at": null,
    "cancelled_by": null,
    "cancel_reason": null,
    "counts": {
      "recipients": 0,
      "sent": 0,
      "failed": 0,
      "no_device": 0,
      "push_off": 0,
      "skipped_limit": 0,
      "skipped": 0,
      "pending": 0
    },
    "approval": {
      "id": "PLACEHOLDER-ID-3",
      "action_type": "broadcast.send",
      "summary": {
        "body": "Make a naira card in the app.",
        "type": "announcement",
        "title": "Virtual cards are here",
        "destination": "cards",
        "broadcast_id": "PLACEHOLDER-ID-1",
        "scheduled_at": null
      },
      "redacted": false,
      "status": "pending",
      "reason": "launch day",
      "requested_by": {
        "id": "PLACEHOLDER-ID-2",
        "email": "composer@example.com",
        "full_name": "Composer"
      },
      "requested_at": "2026-12-14T14:12:01.059735+00:00",
      "expires_at": "2026-12-15T14:12:01.059735+00:00",
      "decided_by": null,
      "decided_at": null,
      "decision_reason": null,
      "self_approved": false,
      "executed_at": null,
      "you_can_approve": false,
      "you_can_reject": true
    },
    "reach": {
      "recipients": 4,
      "push_recipients": 2,
      "devices": 2,
      "not_opted_in": 0,
      "weekly_limit_reached": 0
    }
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

`approval` is embedded in the broadcast. Use `approval.id` for the approve and reject
calls, and `approval.you_can_approve` / `you_can_reject` to decide which buttons to show.
For the requester, `you_can_approve` is `false` even though break-glass is possible
(see below), so the console has to offer that path itself.

## Approval (existing `/admin/approvals` endpoints)

The same request appears on the Approvals screen with `action_type: broadcast.send`.
Use `summary.broadcast_id` to link to the broadcast.

### GET /admin/approvals/{approval_id}

Status `200`, capture `19-approval-get.json`:

```json
{
  "success": true,
  "data": {
    "id": "PLACEHOLDER-ID-3",
    "action_type": "broadcast.send",
    "summary": {
      "body": "Make a naira card in the app.",
      "type": "announcement",
      "title": "Virtual cards are here",
      "destination": "cards",
      "broadcast_id": "PLACEHOLDER-ID-1",
      "scheduled_at": null
    },
    "redacted": false,
    "status": "pending",
    "reason": "launch day",
    "requested_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "requested_at": "2026-12-14T14:12:01.059735+00:00",
    "expires_at": "2026-12-15T14:12:01.059735+00:00",
    "decided_by": null,
    "decided_at": null,
    "decision_reason": null,
    "self_approved": false,
    "executed_at": null,
    "you_can_approve": false,
    "you_can_reject": true
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

### Second admin approves

`POST /admin/approvals/PLACEHOLDER-ID-3/approve`

```json
{
  "reason": "Checked the text."
}
```

Status `200`, capture `22-approve-second-admin.json`:

```json
{
  "success": true,
  "data": {
    "id": "PLACEHOLDER-ID-3",
    "action_type": "broadcast.send",
    "summary": {
      "body": "Make a naira card in the app.",
      "type": "announcement",
      "title": "Virtual cards are here",
      "destination": "cards",
      "broadcast_id": "PLACEHOLDER-ID-1",
      "scheduled_at": null
    },
    "redacted": false,
    "status": "executed",
    "reason": "launch day",
    "requested_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "requested_at": "2026-12-14T14:12:01.059735+00:00",
    "expires_at": "2026-12-15T14:12:01.059735+00:00",
    "decided_by": {
      "id": "PLACEHOLDER-ID-4",
      "email": "approver@example.com",
      "full_name": "Approver"
    },
    "decided_at": "2026-12-14T14:12:01.131612+00:00",
    "decision_reason": "Checked the text.",
    "self_approved": false,
    "executed_at": "2026-12-14T14:12:01.131612+00:00",
    "you_can_approve": false,
    "you_can_reject": false
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```
The response is the **approval**, not the broadcast. Refetch the broadcast after it.

### Sender approves their own (only while there is no second admin)

`POST /admin/approvals/PLACEHOLDER-ID-7/approve`

```json
{
  "break_glass": true,
  "reason": "No second admin yet, I checked the text twice."
}
```

Status `200`, capture `30-approve-own-break-glass.json`:

```json
{
  "success": true,
  "data": {
    "id": "PLACEHOLDER-ID-7",
    "action_type": "broadcast.send",
    "summary": {
      "body": "Buy airtime this weekend.",
      "type": "promotion",
      "title": "Weekend offer",
      "destination": null,
      "broadcast_id": "PLACEHOLDER-ID-5",
      "scheduled_at": null
    },
    "redacted": false,
    "status": "executed",
    "reason": "weekend",
    "requested_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "requested_at": "2026-12-14T14:12:02.416769+00:00",
    "expires_at": "2026-12-15T14:12:02.416769+00:00",
    "decided_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "decided_at": "2026-12-14T14:12:02.435990+00:00",
    "decision_reason": "No second admin yet, I checked the text twice.",
    "self_approved": true,
    "executed_at": "2026-12-14T14:12:02.435990+00:00",
    "you_can_approve": false,
    "you_can_reject": false
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```
`self_approved: true` marks it. Show it on the detail screen.

### Reject, or the sender withdraws

`POST /admin/approvals/PLACEHOLDER-ID-6/reject`

```json
{
  "reason": "change the wording"
}
```

Status `200`, capture `27-reject.json`:

```json
{
  "success": true,
  "data": {
    "id": "PLACEHOLDER-ID-6",
    "action_type": "broadcast.send",
    "summary": {
      "body": "Buy airtime this weekend.",
      "type": "promotion",
      "title": "Weekend offer",
      "destination": null,
      "broadcast_id": "PLACEHOLDER-ID-5",
      "scheduled_at": null
    },
    "redacted": false,
    "status": "rejected",
    "reason": "weekend",
    "requested_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "requested_at": "2026-12-14T14:12:02.364483+00:00",
    "expires_at": "2026-12-15T14:12:02.364483+00:00",
    "decided_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "decided_at": "2026-12-14T14:12:02.385709+00:00",
    "decision_reason": "change the wording",
    "self_approved": false,
    "executed_at": null,
    "you_can_approve": false,
    "you_can_reject": false
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```
The broadcast goes back to `draft` and keeps the closed `approval` object:

Status `200` (trimmed), capture `28-get-after-reject.json`:

```json
{
  "success": true,
  "data": {
    "id": "PLACEHOLDER-ID-5",
    "status": "draft",
    "approval": {
      "id": "PLACEHOLDER-ID-6",
      "action_type": "broadcast.send",
      "summary": {
        "body": "Buy airtime this weekend.",
        "type": "promotion",
        "title": "Weekend offer",
        "destination": null,
        "broadcast_id": "PLACEHOLDER-ID-5",
        "scheduled_at": null
      },
      "redacted": false,
      "status": "rejected",
      "reason": "weekend",
      "requested_by": {
        "id": "PLACEHOLDER-ID-2",
        "email": "composer@example.com",
        "full_name": "Composer"
      },
      "requested_at": "2026-12-14T14:12:02.364483+00:00",
      "expires_at": "2026-12-15T14:12:02.364483+00:00",
      "decided_by": {
        "id": "PLACEHOLDER-ID-2",
        "email": "composer@example.com",
        "full_name": "Composer"
      },
      "decided_at": "2026-12-14T14:12:02.385709+00:00",
      "decision_reason": "change the wording",
      "self_approved": false,
      "executed_at": null,
      "you_can_approve": false,
      "you_can_reject": false
    }
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

So **a draft can carry an `approval` with status `rejected` (or `expired`)**. Read the
broadcast `status`, never the presence of `approval`. An expired request (24 hours)
behaves the same way; that path is covered by tests, not by a capture.

## Cancel

`POST /admin/broadcasts/{id}/cancel` with a reason of 3 to 500 characters.

`POST /admin/broadcasts/PLACEHOLDER-ID-8/cancel`

```json
{
  "reason": "plans changed"
}
```

Status `200`, capture `32-cancel.json`:

```json
{
  "success": true,
  "data": {
    "id": "PLACEHOLDER-ID-8",
    "type": "announcement",
    "title": "Virtual cards are here",
    "body": "Create a naira card in the app.",
    "destination": "cards",
    "status": "cancelled",
    "scheduled_at": "2026-12-17T09:00:00+00:00",
    "created_at": "2026-12-14T14:12:02.453787+00:00",
    "created_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "approved_by": null,
    "approved_at": null,
    "test_sent_at": null,
    "started_at": null,
    "completed_at": null,
    "cancelled_at": "2026-12-14T14:12:02.473323+00:00",
    "cancelled_by": {
      "id": "PLACEHOLDER-ID-2",
      "email": "composer@example.com",
      "full_name": "Composer"
    },
    "cancel_reason": "plans changed",
    "counts": {
      "recipients": 0,
      "sent": 0,
      "failed": 0,
      "no_device": 0,
      "push_off": 0,
      "skipped_limit": 0,
      "skipped": 0,
      "pending": 0
    },
    "approval": null,
    "reach": null
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

Cancelling while `sending` stops further batches. Messages already delivered stay on
phones and in inboxes; the button should say so ("Stop sending"), and the counts after
it show how many got it.

## Errors

Envelope: `{success: false, data: null, error: {code, message, details}, request_id}`.

| Status | code | message (exact) | When | Capture |
|---|---|---|---|---|
| 403 | `ADMIN_FORBIDDEN` | Your role does not allow this action | any broadcast endpoint, admin without the permission | `05-forbidden-role` |
| 422 | `BROADCAST_COPY_INVALID` | Do not use long dashes in the title. Use a comma, a full stop or 'to'. | create or edit; `details.field` is `title` or `body` | `06-create-long-dash` |
| 422 | `BROADCAST_COPY_INVALID` | Remove the email address or number from the message. Broadcasts must not carry personal details. | create or edit; email address or long number in the copy | `07-create-personal-data` |
| 422 | `BROADCAST_DESTINATION_INVALID` | That screen cannot be opened from a broadcast. | create or edit | `08-create-bad-destination` |
| 422 | `BROADCAST_OUTSIDE_HOURS` | Promotions only go out between 8am and 8pm Lagos time. | create, edit or submit a promotion timed outside the window | `09-create-promotion-at-night` |
| 422 | `BROADCAST_SCHEDULE_INVALID` | The send time is in the past. | create, edit or submit | `10-create-past-time` |
| 409 | `BROADCAST_NO_TEST_ACCOUNT` | No app account with a verified email matches your admin email. Sign up in the app with that email and verify it, then try again. | test send | `14-test-no-account` |
| 403 | `STEP_UP_REQUIRED` | Confirm with your authenticator code to continue | submit; ask for the code, then retry the same call | `16-submit-needs-step-up` |
| 409 | `BROADCAST_NOT_DRAFT` | Only a draft can be changed. Cancel it and start again. | edit anything that is not a draft | `18-patch-while-pending` |
| 403 | `APPROVAL_SELF_APPROVE` | A different admin must approve your request. | approve your own request without `break_glass` | `20-approve-own-without-break-glass` |
| 422 | `BREAK_GLASS_REASON_REQUIRED` | Self-approval needs a written reason of at least 20 characters. | break-glass reason under 20 characters | `21-approve-own-short-reason` |
| 409 | `BROADCAST_NOT_CANCELLABLE` | This broadcast is already sent. | cancel a sent broadcast | `24-cancel-sent` |
| 409 | `BROADCAST_NOT_CANCELLABLE` | This broadcast is already cancelled. | cancel a cancelled one (double click) | `33-cancel-again` |
| 404 | `BROADCAST_NOT_FOUND` | Broadcast not found. | unknown id | `34-get-missing` |

Full example:

Status `403`, capture `16-submit-needs-step-up.json`:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "STEP_UP_REQUIRED",
    "message": "Confirm with your authenticator code to continue",
    "details": {
      "max_age_seconds": 300
    }
  },
  "request_id": "PLACEHOLDER"
}
```

Not captured (from the code, covered by tests or shared behaviour): `BROADCAST_NOT_DRAFT`
on submit or test of a non-draft, `APPROVAL_STALE` (409) if the broadcast changed after
the request, `APPROVAL_ALREADY_PENDING` on a double submit, `400 INVALID_STATUS` for a
bad list filter, and request validation errors (422) for unknown or oversized fields.

## Flutter app

### Preferences

`GET /users/me/notification-preferences` now has `announcements` (default `true`):
Status `200`, capture `36-app-prefs.json`:

```json
{
  "success": true,
  "data": {
    "transaction_alerts": true,
    "referral_updates": true,
    "promotions": false,
    "email_notifications": true,
    "announcements": true
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

Opt in to promotions (the in-app prompt uses this call):

`PATCH /users/me/notification-preferences`

```json
{
  "promotions": true
}
```

Status `200`, capture `37-app-prefs-opt-in.json`:

```json
{
  "success": true,
  "data": {
    "transaction_alerts": true,
    "referral_updates": true,
    "promotions": true,
    "email_notifications": true,
    "announcements": true
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

Turn announcements off:

`PATCH /users/me/notification-preferences`

```json
{
  "announcements": false
}
```

Status `200`, capture `38-app-prefs-announcements-off.json`:

```json
{
  "success": true,
  "data": {
    "transaction_alerts": true,
    "referral_updates": true,
    "promotions": true,
    "email_notifications": true,
    "announcements": false
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

**What each switch does.** `announcements: false` stops the announcement **push** only;
the inbox entry is still written. `promotions: false` means no promotion at all, neither
push nor inbox. Label the switches so people can tell. Apple requires the promotions
opt in to be explicit: the prompt must default to off and the switch must stay in
settings.

### Inbox

`GET /notifications` items gained `destination` (string or null):
Status `200`, capture `39-app-inbox.json`:

```json
{
  "success": true,
  "data": {
    "notifications": [
      {
        "id": "PLACEHOLDER-ID-10",
        "type": "announcement",
        "title": "Virtual cards are here",
        "body": "Make a naira card in the app.",
        "reference": "PLACEHOLDER-ID-1",
        "destination": "cards",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-14T14:12:01.475008Z"
      },
      {
        "id": "PLACEHOLDER-ID-11",
        "type": "announcement",
        "title": "Virtual cards are here",
        "body": "Make a naira card in the app.",
        "reference": "PLACEHOLDER-ID-1",
        "destination": "cards",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-14T14:11:59.403485Z"
      }
    ],
    "unread_count": 2,
    "next_cursor": null
  },
  "error": null,
  "request_id": "PLACEHOLDER"
}
```

- `type` is `announcement` or `promotion`; `reference` is the broadcast id.
- `destination` is null for every other notification type.
- There are two entries above because the capture account is also the test-send
  account. A real user gets one.
- `created_at` here ends in `Z`; admin endpoints use `+00:00`.

### Push payload

The FCM `data` map (from the code, `push_data()` in `broadcast_sender.py`; **not captured**,
the fake push client has no wire format):

| key | value |
|---|---|
| `event` | `announcement` or `promotion` |
| `reference` | broadcast id |
| `destination` | destination code, **absent** (not null) when there is none |

Open `destination` if the app knows the code, otherwise the inbox. Treat an unknown
code as none: the server can add codes before the app update reaches everyone. Older
builds ignore these events and simply open.

Destination codes: `home`, `add_money`, `send_money`, `airtime`, `data`, `electricity`, `cable`, `gift_cards`, `betting`, `epin`, `savings_pockets`, `cards`, `earn`, `account_limits`, `verification`, `notification_settings`.
A code may point at a feature that is switched off for that environment; the app should
fall back to Home.

## Things to say out loud in the console

- A broadcast reaches everyone eligible. Show reach next to the submit and approve buttons.
- Approval freezes the text. To change it, reject or cancel and submit again.
- "Sent" means handed to FCM, not read.
- A promotion can be approved at night and will wait until 8am Lagos.
- Delivery is batched, so `sending` can last a while for a large audience.

## Verification

| Behaviour | Status |
|---|---|
| Every admin endpoint, request, response and error tabled above | captured locally |
| Two-admin approve, break-glass approve, reject, cancel | captured locally |
| Real Celery worker on the `broadcasts` queue delivers after approval | captured locally (fake push) |
| App preferences and inbox shapes | captured locally |
| Scheduled send starting from the beat tick | tests only |
| Weekly promotion cap, quiet hours, FCM outage retry, dead token removal | tests only |
| Approval expiry after 24 hours | tests only |
| Real FCM delivery, tap-to-open on a device | **not verified** |
| Staging deploy, `broadcast-worker` container running there | **not verified** |
