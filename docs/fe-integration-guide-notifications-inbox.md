# FE integration guide: notifications inbox (UI gap 16)

Backend PR: `feature/notifications-inbox` (to `develop`). Ledger: `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md` section 16.

Every body below was captured from the running app: local uvicorn, a scratch Postgres and Redis, and the fake Anchor client, by `scripts/capture_notifications_inbox.py`. The captures are in `docs/captures/notifications-inbox/` (one JSON file per call: request and response). This is not a staging capture. Ids and timestamps are from that run; tokens are placeholders.

## 1. What it is

The bell / Notifications page. Every notification we push to the user also lands here as one row, with the **same title and body as the push**. It is written whether or not the push was delivered: if the user turned off a push category in notification settings, or has no device registered, the row is still in the inbox. Settings decide interruptions; the inbox is the history.

Events that have no push (none today besides an unused placeholder) never appear. Email-only and SMS-only messages (codes, password reset) are not in the inbox.

Auth: the normal access token, and the same gates as the rest of the money app (email, phone and PIN done). No PIN token is needed.

## 2. Endpoints

| Method and path | What | Rate limit |
|---|---|---|
| `GET /api/v1/notifications?limit=&cursor=` | newest first, `limit` 1 to 50 (default 20) | 60/min |
| `GET /api/v1/notifications/unread-count` | the badge number | 120/min |
| `POST /api/v1/notifications/{id}/read` | mark one read (idempotent) | 120/min |
| `POST /api/v1/notifications/read-all` | mark every unread row read | 30/min |

### 2.1 List

Real response (capture `03-list`, status 200). Four events were dispatched through the real notification service, oldest first: wallet funded, airtime, bank transfer, money received:

```json
{
  "success": true,
  "data": {
    "notifications": [
      {
        "id": "940324cb-2c25-4727-99d4-9c40c19494bd",
        "type": "p2p_received",
        "title": "Money received",
        "body": "\u20a62,500.00 from Test Sender. New balance \u20a66,000.00.",
        "reference": "TMPNI000000004",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-09T21:11:55.908018Z"
      },
      {
        "id": "a237d970-8c67-4386-ae0d-40e1b61510d3",
        "type": "bank_transfer_successful",
        "title": "Transfer successful",
        "body": "\u20a61,000.00 sent to TEST ACCOUNT NAME, ACCESS BANK.",
        "reference": "TMPNI000000003",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-09T21:11:55.662603Z"
      },
      {
        "id": "3c3f7ee1-a848-43d5-afc9-310a9fcfe24d",
        "type": "bill_success",
        "title": "Airtime delivered",
        "body": "\u20a6500 of airtime is on its way to 08000000000.",
        "reference": "TMPNI000000002",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-09T21:11:55.411073Z"
      },
      {
        "id": "e519da2b-271d-44ec-b5f1-4022f27eb378",
        "type": "wallet_funded",
        "title": "Wallet funded",
        "body": "\u20a65000.00 in. New balance: \u20a65000.00.",
        "reference": "TMPNI000000001",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-09T21:11:55.171112Z"
      }
    ],
    "unread_count": 4,
    "next_cursor": null
  },
  "error": null,
  "request_id": "5b2be529e7f34fef9f3be79fec4322e4"
}
```

One row, field by field:

| key | always present | meaning |
|---|---|---|
| `id` | yes | uuid; use it for `/read` |
| `type` | yes | the event name, e.g. `p2p_received`, `bill_success`, `bank_transfer_successful`, `wallet_funded`. **The same string as the push payload's `data.event`**, so reuse the push tap handler for routing |
| `title`, `body` | yes | show as is; same text as the push |
| `reference` | yes, may be `null` | the transaction or request reference; **the same as the push payload's `data.reference`**. Open the receipt with it. `null` for events with no reference (security alerts, app update) |
| `read` | yes | boolean |
| `read_at` | yes, `null` when unread | when it was first read |
| `created_at` | yes | UTC ISO 8601 |

Field-nesting trap: the list key is `type`, the push payload key is `event`. Same values, different names.

Copy trap (existing push copy, not new): amounts in the body are formatted by each event's push copy, and not all events format the same way. In this capture `wallet_funded` says `₦5000.00` while `p2p_received` says `₦2,500.00`. Do not parse amounts out of `body`; show the text, and fetch the transaction by `reference` for numbers.

### 2.2 Paging

`next_cursor` is `null` on the last page. To load more, send it back as `cursor`. It is opaque: do not parse or build it.

First page, `limit=2` (capture `04-list-limit-2`):

```json
{
  "success": true,
  "data": {
    "notifications": [
      {
        "id": "940324cb-2c25-4727-99d4-9c40c19494bd",
        "type": "p2p_received",
        "title": "Money received",
        "body": "\u20a62,500.00 from Test Sender. New balance \u20a66,000.00.",
        "reference": "TMPNI000000004",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-09T21:11:55.908018Z"
      },
      {
        "id": "a237d970-8c67-4386-ae0d-40e1b61510d3",
        "type": "bank_transfer_successful",
        "title": "Transfer successful",
        "body": "\u20a61,000.00 sent to TEST ACCOUNT NAME, ACCESS BANK.",
        "reference": "TMPNI000000003",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-09T21:11:55.662603Z"
      }
    ],
    "unread_count": 4,
    "next_cursor": "MjAyNi0xMi0wOVQyMToxMTo1NS42NjI2MDMrMDA6MDB8YTIzN2Q5NzAtOGM2Ny00Mzg2LWFlMGQtNDBlMWI2MTUxMGQz"
  },
  "error": null,
  "request_id": "dfd713c3638041fe87cda9a7cadb6c59"
}
```

Next page with that cursor (capture `05-list-next-page`):

```json
{
  "success": true,
  "data": {
    "notifications": [
      {
        "id": "3c3f7ee1-a848-43d5-afc9-310a9fcfe24d",
        "type": "bill_success",
        "title": "Airtime delivered",
        "body": "\u20a6500 of airtime is on its way to 08000000000.",
        "reference": "TMPNI000000002",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-09T21:11:55.411073Z"
      },
      {
        "id": "e519da2b-271d-44ec-b5f1-4022f27eb378",
        "type": "wallet_funded",
        "title": "Wallet funded",
        "body": "\u20a65000.00 in. New balance: \u20a65000.00.",
        "reference": "TMPNI000000001",
        "read": false,
        "read_at": null,
        "created_at": "2026-12-09T21:11:55.171112Z"
      }
    ],
    "unread_count": 4,
    "next_cursor": null
  },
  "error": null,
  "request_id": "4e32371dd98147b7ba522b23c74cb31d"
}
```

New notifications that arrive while the user scrolls do not shift the pages (keyset paging). To see new ones, reload the first page (pull to refresh).

### 2.3 Unread count (badge)

Capture `08-unread-count`, status 200:

```json
{
  "success": true,
  "data": {
    "unread_count": 4
  },
  "error": null,
  "request_id": "60a3eaa66773448bb1288ead722cbee2"
}
```

The list also carries `unread_count`, so a screen that just loaded the list does not need this call. Suggested cadence: fetch it on app foreground, on Home load, and when a push arrives. Do not poll in a loop.

### 2.4 Mark one read

Send when the user opens a row. Capture `09-mark-read`, status 200:

```json
{
  "success": true,
  "data": {
    "notification": {
      "id": "940324cb-2c25-4727-99d4-9c40c19494bd",
      "type": "p2p_received",
      "title": "Money received",
      "body": "\u20a62,500.00 from Test Sender. New balance \u20a66,000.00.",
      "reference": "TMPNI000000004",
      "read": true,
      "read_at": "2026-12-09T21:11:56.274146Z",
      "created_at": "2026-12-09T21:11:55.908018Z"
    },
    "unread_count": 3
  },
  "error": null,
  "request_id": "e61f3ab141004141b0a75f63f946e2fe"
}
```

Idempotent: a second call answers 200 with the same `read_at` (capture `10-mark-read-again`):

```json
{
  "success": true,
  "data": {
    "notification": {
      "id": "940324cb-2c25-4727-99d4-9c40c19494bd",
      "type": "p2p_received",
      "title": "Money received",
      "body": "\u20a62,500.00 from Test Sender. New balance \u20a66,000.00.",
      "reference": "TMPNI000000004",
      "read": true,
      "read_at": "2026-12-09T21:11:56.274146Z",
      "created_at": "2026-12-09T21:11:55.908018Z"
    },
    "unread_count": 3
  },
  "error": null,
  "request_id": "efe34ded50f648d9960734de2e524bbd"
}
```

Use the returned `unread_count` for the badge.

### 2.5 Mark all read

Capture `13-read-all`, status 200:

```json
{
  "success": true,
  "data": {
    "marked": 3,
    "unread_count": 0
  },
  "error": null,
  "request_id": "8e7c2794c8db47cf907dc522c1a7effc"
}
```

Again, with nothing left (capture `14-read-all-again`):

```json
{
  "success": true,
  "data": {
    "marked": 0,
    "unread_count": 0
  },
  "error": null,
  "request_id": "a161fbbe634e426881a7fafdb356bed2"
}
```

After it (capture `15-list-after-read-all`, `limit=2`):

```json
{
  "success": true,
  "data": {
    "notifications": [
      {
        "id": "940324cb-2c25-4727-99d4-9c40c19494bd",
        "type": "p2p_received",
        "title": "Money received",
        "body": "\u20a62,500.00 from Test Sender. New balance \u20a66,000.00.",
        "reference": "TMPNI000000004",
        "read": true,
        "read_at": "2026-12-09T21:11:56.274146Z",
        "created_at": "2026-12-09T21:11:55.908018Z"
      },
      {
        "id": "a237d970-8c67-4386-ae0d-40e1b61510d3",
        "type": "bank_transfer_successful",
        "title": "Transfer successful",
        "body": "\u20a61,000.00 sent to TEST ACCOUNT NAME, ACCESS BANK.",
        "reference": "TMPNI000000003",
        "read": true,
        "read_at": "2026-12-09T21:11:56.415166Z",
        "created_at": "2026-12-09T21:11:55.662603Z"
      }
    ],
    "unread_count": 0,
    "next_cursor": "MjAyNi0xMi0wOVQyMToxMTo1NS42NjI2MDMrMDA6MDB8YTIzN2Q5NzAtOGM2Ny00Mzg2LWFlMGQtNDBlMWI2MTUxMGQz"
  },
  "error": null,
  "request_id": "5e925c1be53b4942a30d7e3fc6baf618"
}
```

## 3. Empty state

Capture `02-list-empty`, status 200:

```json
{
  "success": true,
  "data": {
    "notifications": [],
    "unread_count": 0,
    "next_cursor": null
  },
  "error": null,
  "request_id": "e632a9931de4494c875dace72f1dee49"
}
```

## 4. Errors

| When | Status | `error.code` | `error.message` | Capture |
|---|---|---|---|---|
| No or bad token | 401 | `UNAUTHORIZED` | `Missing credentials` (no token) | `01-list-no-token` |
| `cursor` not one we issued | 422 | `INVALID_CURSOR` | `This list is out of date. Pull to refresh.` | `06-list-bad-cursor` |
| `limit` outside 1 to 50 | 422 | `VALIDATION_ERROR` | `Validation failed` (with `details`) | `07-list-limit-0` |
| `/read` on an id that is unknown, not a uuid, **or someone else's** | 404 | `NOTIFICATION_NOT_FOUND` | `Notification not found.` | `11-mark-read-unknown`, `12-mark-read-garbage` |
| Too many calls | 429 | `RATE_LIMITED` | | not captured (shared limiter) |

No token (capture `01-list-no-token`):

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "UNAUTHORIZED",
    "message": "Missing credentials",
    "details": null
  },
  "request_id": "16f8bff76e0b4f3798ff9fc87cd9d489"
}
```

Bad cursor (capture `06-list-bad-cursor`):

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "INVALID_CURSOR",
    "message": "This list is out of date. Pull to refresh.",
    "details": null
  },
  "request_id": "fbd6dad89b8543cf80b8665dd64d67db"
}
```

Unknown id (capture `11-mark-read-unknown`):

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "NOTIFICATION_NOT_FOUND",
    "message": "Notification not found.",
    "details": null
  },
  "request_id": "1ec9b4a8b4494d72ad45e13b85498cf5"
}
```

**UX instructions:**
- On `INVALID_CURSOR`, drop the list and reload the first page; do not show an error.
- On `NOTIFICATION_NOT_FOUND` from `/read`, remove the row locally and carry on silently.
- A row's text is fixed when it is written. If the copy of an event changes later, old rows keep the old text.

## 5. Privacy and lifecycle

- A user only ever sees their own rows; a foreign id answers the same 404 as a missing one.
- When an account is deleted, its inbox rows are deleted by the anonymisation job (the bodies hold names and amounts). Nothing is written for an account that has already been anonymised.
- No retention cap yet: the inbox keeps everything (see the SOP follow-ups).

## 6. Verification

| Behaviour | Verified |
|---|---|
| List shape, newest first, every key present | live (captures 03, 04) |
| Cursor paging, last page `next_cursor: null` | live (captures 04, 05) |
| Bad cursor 422 `INVALID_CURSOR`, limit 422 | live (captures 06, 07) |
| Unread count, mark one read, idempotent re-read | live (captures 08 to 10) |
| Unknown / garbage id 404 | live (captures 11, 12) |
| Foreign id 404 (another user's row) | automated test `test_mark_read_foreign_unknown_or_garbage_is_404`, **NOT LIVE** (the capture has one user) |
| Mark all read, only the caller's rows | live (13 to 16); other users untouched: automated test `test_read_all_marks_only_mine` |
| Rows written by the real dispatcher with the push title and body | live (rows in 03 came from `NotificationService.dispatch`); equality with the push: automated test `test_dispatch_writes_one_inbox_row_with_the_push_copy` |
| Row written even when the push category is off | automated test only, **NOT LIVE** |
| Inbox failure never blocks the push | automated test only, **NOT LIVE** |
| Deleted account's rows purged; no new rows after anonymisation | automated tests only, **NOT LIVE** |
| 429 rate limit | **NOT LIVE** (shared limiter, existing tests) |
| Staging | **NOT LIVE** until the PR merges and deploys |
