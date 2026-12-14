# Broadcast notifications: design

Date: 2026-12-14. Status: approved by Adebayo (design and recommended answers), built without a second approval round.

## 1. Goal

A super admin can send a push notification to all app users: to announce a new feature or service, warn about an outage or policy change, or remind and promote. Email comes later. Groups come later.

## 2. Approaches

| Approach | How it works | Verdict |
|---|---|---|
| **A. Own server, small batches, recipient ledger** (chosen) | We freeze the audience into `broadcast_recipients`, a dedicated Celery worker claims 100 rows at a time, writes the inbox entry and sends one FCM message per device. | Preferences, the weekly cap, quiet hours, skip rules, delivery counts, cancel and crash safety are all ours. Slower than topics (about 5,000 users a minute), which is far more than we need. |
| B. FCM topics | Devices subscribe to `announcements` / `promotions`; one API call reaches everyone. | Rejected. No per-person weekly cap, no skip of suspended or closed accounts, no delivery counts, no inbox entry, and old builds never subscribe. |
| C. Firebase console / third-party tool | Marketing sends from a vendor dashboard. | Rejected. No two-person approval, no audit in our log, user data leaves our system. |
| D. Reuse `NotificationService.dispatch`, one Celery task per user | Loop over users and enqueue the existing transactional dispatch. | Rejected. It shares the queue with receipts and money jobs, writes one `notification_logs` row per user (drowning the delivery log), and gives no broadcast-level cap, cancel or counts. |

## 3. Decisions approved by Adebayo (not to be reopened)

1. Two types. **Announcement** (new feature or service, outage, policy): new preference `announcements`, on by default, the user can switch it off. **Promotion** (offers, reminders): existing `promotions` preference (off by default) plus an opt-in prompt in the app (Apple guideline 4.5.4).
2. A second admin approves each send. Until a second admin exists, the sender may approve their own with a written reason through the existing break-glass in `AdminApprovalService`, flagged and audited.
3. Email later.
4. Audience is everyone.
5. Promotions: at most 2 per person per week, sent only between 08:00 and 20:00 Lagos time.

Also approved: compose title and message, optionally open an app screen from a fixed allowlist; send a test to yourself first; show expected reach before sending; small batches from our own server; inbox entry plus push; delivery counts; schedule for later and cancel before sending.

## 4. Our design calls

| # | Call | Why |
|---|---|---|
| C1 | Broadcasts run on their own Celery queue `broadcasts`, consumed by a new `broadcast-worker` compose service (threads pool, concurrency 1). | Receipts and money jobs on the default queue are never delayed. Without the new service nothing would consume the queue. |
| C2 | An announcement to someone who switched announcements off: **inbox entry, no push**. A promotion to someone who has not opted in: **nothing**. | The inbox is history and already ignores push preferences; a policy or outage notice must stay findable. Promotions need consent for any delivery. |
| C3 | "Per week" is a rolling 7 days, counted when the message is handed to the user (inbox written). | A calendar week would allow 4 in two days (Sunday, Monday). |
| C4 | Skip suspended, closed, deletion-pending, deactivated and anonymised accounts. **Restricted accounts are included.** Eligibility is re-checked at each batch. | A restricted user still uses the app; status can change between approval and send. |
| C5 | Push is **at most once**, the inbox entry **exactly once**. A crash mid-batch leaves those users counted as failed rather than re-sent. | A duplicate broadcast to everyone is worse than a few misses. |
| C6 | A dead device token is deleted only on FCM `UNREGISTERED`, not `NOT_FOUND` or `INVALID_ARGUMENT`. (Narrowed after review.) | A wrong FCM project id returns `NOT_FOUND`, and a malformed payload `INVALID_ARGUMENT`, for every token. Deleting on either could wipe every user's device in one broadcast. |
| C7 | If a whole batch (5 or more users) is refused by FCM, the batch goes back to pending and is retried on the next minute tick, at most 10 times. A send that timed out after the request left is never retried. (Tightened after review.) | An FCM outage or bad credential must not burn through the audience, and a slow FCM that did deliver must not repeat the message (C5). The admin can stop the broadcast. |
| C8 | Cancel also stops a send in progress. Delivered messages stay. Cancel needs no second approval. | Stopping harm should be easy. |
| C9 | "Send a test to yourself" goes only to the app account whose **verified email equals the admin's email**. It is not mandatory; the approver sees whether a test was sent. | Letting an admin type any phone number would let one person push any text to any user with no approval. |
| C10 | A broadcast writes no `notification_logs` rows; counts live on `broadcast_recipients`. | One row per user per broadcast would drown the delivery log. |
| C11 | Copy rules enforced server-side: title 1 to 65 characters, message 1 to 240, no en or em dashes (or other long dashes), no email addresses, no runs of 10 or more digits (phone, account, BVN). No personalisation. | Keeps personal data off lock screens and copy within the house style. |
| C12 | Editing a broadcast is allowed only in `draft`. The approval payload freezes type, title, message, destination and time; approval fails with `APPROVAL_STALE` if the row differs. A rejected or expired approval puts the broadcast back to `draft`. | The approver approves exactly what goes out. |
| C13 | Only `superadmin` holds `broadcasts.manage` and `broadcasts.approve`. Submit and approve need a fresh authenticator code. | Same bar as other two-person actions. |

## 5. Data

Migration (chained on the current alembic head):

- `notification_preferences.announcements boolean not null default true`.
- `notifications.destination varchar(32) null`.
- `broadcasts`: `id`, `type` (`announcement` | `promotion`), `title varchar(65)`, `body varchar(240)`, `destination varchar(32) null`, `status`, `scheduled_at null` (null means as soon as approved), `created_by` (admin), `approval_id null`, `approved_by null`, `approved_at null`, `test_sent_at null`, `started_at null`, `completed_at null`, `cancelled_at null`, `cancelled_by null`, `cancel_reason null`, `created_at`, `updated_at`.
- `broadcast_recipients`: PK (`broadcast_id`, `user_id`), `status`, `claimed_at null`, `attempts`. Index (`broadcast_id`, `status`) and (`user_id`, `claimed_at`).

Statuses: `draft` → `pending_approval` → `scheduled` → `sending` → `sent`; `cancelled` from any state before `sent`.

Recipient statuses: `pending`, `sending`, `sent` (FCM accepted at least one device), `failed`, `no_device`, `push_off`, `skipped_limit`, `skipped`.

## 6. Sending

- Beat runs `run_broadcasts` every minute (expires after 55 s) on the `broadcasts` queue; approval also enqueues one run.
- A run takes due broadcasts (`sending`, or `scheduled` with `scheduled_at` null or past), for at most 50 seconds.
- First batch of a broadcast freezes the audience with one `INSERT ... SELECT` and sets `sending`. Users who join later do not receive it.
- Claim transaction: lock the broadcast row, take 100 pending recipients (`FOR UPDATE SKIP LOCKED`), re-check eligibility, preference and weekly cap, write inbox rows, mark `claimed_at`, commit. Then send pushes (20 at a time) with no lock held, then record results.
- Promotions: outside 08:00 to 19:59 Lagos time nothing starts or continues; it resumes at 08:00. A Postgres advisory lock around the claim keeps the weekly cap correct if two runs ever overlap.
- Push payload: `data = {"event": "announcement"|"promotion", "reference": <broadcast id>, "destination": <code, omitted if none>}`. App builds that predate this feature do not know the events, so a tap just opens the app.

## 7. Destinations (fixed allowlist)

`home`, `add_money`, `send_money`, `airtime`, `data`, `electricity`, `cable`, `gift_cards`, `betting`, `epin`, `savings_pockets`, `cards`, `earn`, `account_limits`, `verification`, `notification_settings`.

The server rejects anything else. The app maps the code to a route and ignores a code it does not know or whose feature is off.

## 8. API (admin session cookie; writes need `X-CSRF-Token`)

| Method and path | Notes |
|---|---|
| `GET /admin/broadcasts/meta` | `destinations: [{code,label}]`, `title_max`, `body_max`, `promotion_window: {start_hour,end_hour,timezone}`, `promotions_per_week` |
| `GET /admin/broadcasts/reach?type=` | `recipients`, `push_recipients`, `devices`, `not_opted_in`, `weekly_limit_reached` |
| `GET /admin/broadcasts?status=&limit=&offset=` | `{items,total,limit,offset}` |
| `POST /admin/broadcasts` | `{type,title,body,destination?,scheduled_at?}` → 201, draft |
| `GET /admin/broadcasts/{id}` | broadcast with `counts`, `approval`, `reach` (before sending) |
| `PATCH /admin/broadcasts/{id}` | draft only; any of the create fields |
| `POST /admin/broadcasts/{id}/test` | `{devices,delivered}` |
| `POST /admin/broadcasts/{id}/submit` | `{reason}` → pending approval (fresh 2FA) |
| `POST /admin/broadcasts/{id}/cancel` | `{reason}` |
| `POST /admin/approvals/{approval_id}/approve` \| `reject` | existing endpoints; `break_glass: true` to approve your own |

`scheduled_at` must carry a time zone, be in the future (5 minutes of clock slack) and within 90 days; a promotion's time must fall inside the window.

All responses use the standard envelope `{success, data}`; errors are `{success:false, error:{code,message,details?}}`.

Broadcast object (create, get, patch, submit, cancel, and each list item):

```json
{
  "id": "uuid", "type": "announcement", "title": "...", "body": "...",
  "destination": "cards", "status": "draft", "scheduled_at": null,
  "created_at": "iso", "created_by": {"id": "uuid", "email": "...", "full_name": "..."},
  "approved_by": null, "approved_at": null, "test_sent_at": null,
  "started_at": null, "completed_at": null,
  "cancelled_at": null, "cancelled_by": null, "cancel_reason": null,
  "counts": {"recipients": 0, "sent": 0, "failed": 0, "no_device": 0, "push_off": 0,
             "skipped_limit": 0, "skipped": 0, "pending": 0},
  "approval": null,
  "reach": null
}
```

- `created_by`, `approved_by` and `cancelled_by` share one shape (`{id, email, full_name}`), the last two null until set.
- `approval` is null for a draft that was never submitted; otherwise the same object `GET /admin/approvals/{id}` returns (`id`, `status`, `requested_by`, `reason`, `expires_at`, `self_approved`, `decided_by`, `decision_reason`, `you_can_approve`, `you_can_reject`).
- `reach` (only on `GET /admin/broadcasts/{id}` while `draft`, `pending_approval` or `scheduled`): `{recipients, push_recipients, devices, not_opted_in, weekly_limit_reached}`.

Error codes: `BROADCAST_NOT_FOUND` 404, `BROADCAST_NOT_DRAFT` 409, `BROADCAST_NOT_CANCELLABLE` 409, `BROADCAST_COPY_INVALID` 422 (`details.field`), `BROADCAST_DESTINATION_INVALID` 422, `BROADCAST_SCHEDULE_INVALID` 422, `BROADCAST_OUTSIDE_HOURS` 422, `BROADCAST_NO_TEST_ACCOUNT` 409. Approval errors are those of `AdminApprovalService`.

User API changes: `GET/PATCH /users/me/notification-preferences` gain `announcements`; `GET /notifications` items gain `destination`.

## 9. App

- Settings, Notifications: a new "Announcements" switch above "Offers and reminders" (the renamed promotions switch).
- A one-time sheet on Home asks for promotion opt-in ("Yes, send me offers" / "Not now") when `promotions` is off and this install has not asked this user. It says how often, when, and where to switch it off.
- Push tap, foreground banner and inbox tap open the `destination`.

## 10. Admin console

A "Broadcasts" page (shown only with `broadcasts.manage`): list with status and counts; compose with character counters and destination picker; reach shown before submitting; test send; submit with reason; approve (or break-glass for your own) and reject; cancel.

## 11. Not in this version

Email; audience groups; images or rich media; a separate low-importance Android channel for promotions; open/read statistics; pruning old `broadcast_recipients` rows.
