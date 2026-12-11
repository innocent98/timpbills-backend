# FE integration guide: admin AML (watch list, screening, cases, reporting)

For the admin console (`/platform-admin`, marketing repo). AML plan
`docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md` sections 4.4 to 4.7.
Sign-in, step-up, approvals, holds and the audit log are in
`docs/fe-integration-guide-admin-security.md`; this guide only adds the AML screens.

**Where the bodies come from.** Every response below was captured against the LOCAL app
(uvicorn on a scratch Postgres and Redis, this branch, 2026-12-11), not staging: these
routes are not deployed until the PR merges. Captures and the script that made them:
`docs/fe-integration-captures/aml-admin-local/screening/` (`capture_aml_screening.py`) and
`cases/` (`capture_aml_cases.py`).
Ids and timestamps are from that run. The account number is a made-up placeholder
(`0000012345`); emails are `*.example.com`.

**Who sees this.** Only roles with `aml.work` (compliance, super admin). Support and finance
get 403 on every route here (tipping off: they must not learn that a customer is being
looked at). Hide the AML menu for them; `GET /admin/me` lists the permissions.

---

## 1. Watch list and screening (Task 10)

### 1.1 What it is, in the console's terms

- The **watch list** is our own list of names, bank accounts, phone numbers and Timpbills
  users that compliance wants stopped. A payment to (or from) anything on it is paused before
  money leaves, and shows up in the **Holds** queue with source `watchlist` and rule `R13`.
- **Adding or removing** an entry always needs a second admin: compliance asks, a super admin
  approves in the approvals inbox. Nothing changes until it is approved.
- **Screening results** are the evidence of every check: a payment the list stopped, and (when
  the `aml_screening_enabled` setting is on, default off) every new customer screened after
  BVN verification. A match starts **open**; compliance marks it **false positive** or
  **confirmed**.
- Account numbers and phone numbers are never shown in full, anywhere: the API only ever
  returns `display` (last 4 digits). The console cannot show the full value, by design.

### 1.2 Endpoints (cookie session; CSRF header on writes)

| Method and path | Permission | Notes |
|---|---|---|
| `GET /admin/aml/watchlist?kind=&status=&limit=` | `aml.work` | `kind`: `name, account, phone, user`; `status`: `active, expired, removed` |
| `POST /admin/aml/watchlist` | `aml.rules.request` | always **202** with an approval |
| `POST /admin/aml/watchlist/{entry_id}/remove` | `aml.rules.request` | always **202** with an approval |
| `GET /admin/aml/screening?user_id=&outcome=&resolution=&limit=` | `aml.work` | `resolution=open` is the work queue |
| `GET /admin/aml/screening/{result_id}` | `aml.work` | |
| `POST /admin/aml/screening/{result_id}/resolve` | `aml.work` + fresh step-up | `false_positive` or `confirmed` |

Approving or rejecting goes through the existing `POST /admin/approvals/{id}/approve` and
`/reject` (security guide section 9). Approving a watch list change needs `aml.rules.approve`
(super admin only).

#### `POST /admin/aml/watchlist` (capture 02)

Request:

```json
{
  "kind": "account",
  "value": "0000012345",
  "list_type": "law_enforcement",
  "note": "Account named in a police letter",
  "subject": "Police letter ref 0001 (placeholder)",
  "reason": "Police letter received today"
}
```

`kind`: `name | account | phone | user` (for `user`, `value` is the user id).
`list_type`: `internal | sanctions | pep | law_enforcement`. `note` (3 to 1000) is stored on
the entry; `reason` (3 to 1000) is the approval reason. `subject` and `expires_at` (ISO date
time, future) are optional.

Response **202**:

```json
{
  "success": true,
  "data": {
    "approval_required": true,
    "approval": {
      "id": "f429e7cb-80f3-4459-9ffa-326ce93969d5",
      "action_type": "watchlist.add",
      "summary": {
        "kind": "account",
        "display": "••••••2345",
        "list_type": "law_enforcement",
        "subject": "Police letter ref 0001 (placeholder)",
        "expires_at": null
      },
      "redacted": false,
      "status": "pending",
      "reason": "Police letter received today",
      "requested_by": {"id": "e0b097f2-098f-45f2-8945-242336e9c357", "email": "compliance@screening.example.com", "full_name": "Compliance Capture"},
      "requested_at": "2026-12-11T12:47:55.858460+00:00",
      "expires_at": "2026-12-12T12:47:55.858460+00:00",
      "decided_by": null,
      "decided_at": null,
      "decision_reason": null,
      "self_approved": false,
      "executed_at": null,
      "you_can_approve": false,
      "you_can_reject": true
    }
  },
  "error": null,
  "request_id": "6da6a250ebf74dfe814ea23c83484492"
}
```

The typed account number is gone already: the approval holds only `display`. A super admin
approving it (capture 07) returns the approval with `"status": "executed"`.

#### `GET /admin/aml/watchlist?status=removed` (capture 20; `status=active` is capture 08)

```json
{
  "items": [
    {
      "id": "f96d910b-11fb-42ff-aa68-a7ed25ecc5f8",
      "kind": "account",
      "display": "••••••2345",
      "subject": "Police letter ref 0001 (placeholder)",
      "list_type": "law_enforcement",
      "note": "Account named in a police letter",
      "status": "removed",
      "added_by": "e0b097f2-098f-45f2-8945-242336e9c357",
      "approval_id": "f429e7cb-80f3-4459-9ffa-326ce93969d5",
      "created_at": "2026-12-11T12:47:55.906384+00:00",
      "expires_at": null,
      "removed_at": "2026-12-11T12:47:56.600399+00:00",
      "removed_by": "e0b097f2-098f-45f2-8945-242336e9c357",
      "removal_reason": "Police letter withdrawn"
    }
  ]
}
```

(`data` shown; the envelope is the usual `success / data / error / request_id`.)

#### `GET /admin/aml/screening?resolution=open` (capture 10)

```json
{
  "items": [
    {
      "id": "61f4cc60-555c-4bc9-8ba2-79de34244b3f",
      "subject_type": "counterparty",
      "subject_id": "bank:44faf23fed9022fc900ba11790a89518",
      "user_id": "037352fa-daba-40e3-93f3-3a8bedcdb698",
      "context": "payment",
      "provider": "watchlist",
      "outcome": "match",
      "matches": [
        {"kind": "account", "score": null, "source": "watchlist", "display": "••••••2345",
         "entry_id": "f96d910b-11fb-42ff-aa68-a7ed25ecc5f8", "list_type": "law_enforcement"}
      ],
      "alert_id": "59f34848-27b9-4edd-9b6c-181f2a6de0aa",
      "transaction_hold_id": "6367fed8-c514-4b16-b3e5-4f0d5becc233",
      "checked_at": "2026-12-11T12:47:55.989120+00:00",
      "checked_by": null,
      "resolution": "open",
      "resolved_by": null,
      "resolved_at": null,
      "resolution_note": null
    }
  ],
  "open_matches": 1
}
```

**Not an HTTP capture:** the payment that produced this row was made by calling the
transaction gate in the capture process (`TransactionGate.check`, bank rail, ₦25,000 to the
listed account), against the same database. What the customer's app receives is the Task 6b
refusal, 423 `TRANSFER_UNDER_REVIEW`, captured in `transaction-holds/`. Every console view
after it is a real response.

The same payment in `GET /admin/holds?kind=payment&status=pending` (capture 12):

```json
{
  "id": "6367fed8-c514-4b16-b3e5-4f0d5becc233",
  "kind": "payment",
  "reference": "HLD7FFCC03B99CAF052",
  "user_id": "037352fa-daba-40e3-93f3-3a8bedcdb698",
  "rail": "bank",
  "amount": "25000.00",
  "counterparty_key": "bank:44faf23fed9022fc900ba11790a89518",
  "counterparty_name": "Listed Account Holder",
  "source": "watchlist",
  "rule_code": "R13",
  "payment_review_id": null,
  "status": "pending",
  "release_state": null,
  "created_at": "2026-12-11T12:47:55.989120+00:00",
  "decided_at": null,
  "decided_by": null,
  "decision_reason": null,
  "notify": null,
  "release_expires_at": null,
  "release_used_at": null
}
```

#### `POST /admin/aml/screening/{id}/resolve` (capture 15)

Request `{"resolution": "confirmed", "note": "Same account as the letter"}`. Response 200 is
the result row with `"resolution": "confirmed"`, `resolved_by`, `resolved_at` and
`resolution_note` filled in (same shape as above).

### 1.3 Errors the console must handle (exact strings from the captures)

| Status | `code` | `message` | When (capture) |
|---|---|---|---|
| 403 | `ADMIN_FORBIDDEN` | `Your role does not allow this action` (`details.permission` = `aml.work`) | support or finance opens any AML page (05, 14) |
| 403 | `ADMIN_FORBIDDEN` | same, `details.permission` = `aml.rules.approve` | compliance tries to approve a watch list change (06) |
| 409 | `APPROVAL_ALREADY_PENDING` | `The same request is already waiting for approval.` | the same add asked twice (03) |
| 422 | `WATCHLIST_INVALID` | e.g. `Enter an account number of 6 to 20 digits.`, `details.field` names the field | bad value, kind, list type or note (04) |
| 409 | `WATCHLIST_ENTRY_EXISTS` | `That value is already on the watch list.` | value already listed (09) |
| 404 | `WATCHLIST_ENTRY_NOT_FOUND` | `Entry not found` | remove an unknown id (21) |
| 403 | `BREAK_GLASS_NOT_ALLOWED` | `This request always needs a different admin to approve it.` | approving your own watch list removal with break-glass. Not captured: from `test_watchlist_edit_needs_approval` |
| 400 | `INVALID_FILTER` | `Invalid outcome` (`details.field`) | bad list filter (13) |
| 409 | `SCREENING_NOT_OPEN` | `Only an open match can be resolved.` (`details.resolution`, `details.outcome`) | resolving twice (16) |
| 422 | `VALIDATION_ERROR` | `Validation failed`, pydantic `details` list | resolution not `false_positive` or `confirmed` (17) |

Other `WATCHLIST_INVALID` messages (from the code, not captured): `Enter a name of at least 3
letters.`, `Enter a phone number of at least 10 digits.`, `Enter a user id.`,
`expires_at must be in the future.`. A `user` entry for an unknown id answers 404
`USER_NOT_FOUND` `User not found`.

### 1.4 Field traps

- **Two ids for one payment.** The screening row has `transaction_hold_id` (a UUID); the holds
  queue shows the hold's `reference` (`HLD...`). Link them by `id`.
- **`subject_id` is not a person's id for a payment.** For `subject_type: counterparty` it is
  the recipient key (`bank:<hash>` or `user:<uuid>`, or `name:<hash>` when only the name
  matched). For `subject_type: user` it is the customer's id (same as `user_id`).
- **`matches[].score`** is `null` for the watch list; a real provider may fill it.
- **`alert_id`** points at an AML alert (rule R13). The alert screens arrive with Task 7.
- **`checked_by` is null** for automatic checks; it is set only for a manual check.
- **Resolve does not release the held payment.** Release or block it in the Holds queue
  (security guide section 14). `false_positive` stops NEW holds for that entry and that same
  subject only (customer or recipient); the entry still holds everyone else. Not captured live:
  from `test_false_positive_stops_repeat_holds_for_that_subject_only`.
- **Removing an entry does not close open matches.** A customer's own open match keeps their
  payments held until someone resolves it. After a removal, show the open matches that cite
  the entry (`matches[].entry_id`) and prompt to resolve them.

### 1.5 UX instructions for the console

- After `POST /admin/aml/watchlist` show "Sent for approval" and link to the approval; do not
  add the row to the list until `GET` shows it.
- Label the list with the masked `display` only. Never offer to "show full number".
- Show the open screening count (`open_matches`) on the AML menu badge.
- The resolve button needs a fresh second factor (step-up, 5 minutes). Sign-in counts.
- Never put any of this in text the customer could see: the customer only ever learns that a
  transfer is being reviewed or cannot be completed.

## 2. Cases and customer risk rating (Task 8)

Captures: `docs/fe-integration-captures/aml-admin-local/cases/01..36` (`capture_aml_cases.py`,
local app, 2026-12-11). Two steps are not HTTP calls, and are labelled: the linked AML alerts
were inserted into the database (the alert engine and its screens, Task 7, are not built), and
the attachment download (17) is saved as status and headers only.

### 2.1 What it is, in the console's terms

A **case** is one investigation into one customer: `AML-2026-0001`. Compliance opens it,
by hand or from alerts. They add notes, links (alerts, transactions, transfer reports,
screening rows) and files. When suspicion forms they start the 24-hour STR clock, then
close the case with a **decision**. Some decisions act on the account:
- `restrict` and `suspend` apply at once, through the same user access action as the user
  page;
- `close_account` sends the 4.1 close for a second admin's approval.

Every customer also has an AML **risk rating**, `low | medium | high`. Raising it applies at
once. Lowering it from `high` needs a second admin (a super admin).

Notes, the timeline, attachments and the risk history are **append only**: there is no edit or
delete anywhere. Opening a case detail, downloading a file and every write are audit rows.

### 2.2 Endpoints (cookie session; CSRF header on writes; all need `aml.work`)

| Method and path | Body | Answer | Capture |
|---|---|---|---|
| `GET /admin/aml/cases?status=&priority=&user_id=&assigned_to=me&limit=&offset=` | | 200 list, `total` | 01, 06 |
| `POST /admin/aml/cases` | `user_id`, `source`, `alert_ids[]`, `priority?`, `note?` | 201 case detail | 03 |
| `GET /admin/aml/cases/{id}` | | 200 detail (audited view) | 07, 24 |
| `PATCH /admin/aml/cases/{id}` | `status?` (`open`, `investigating`, `pending_decision`), `priority?`, `assigned_to?`, `reason` | 200 case | 08 |
| `POST /admin/aml/cases/{id}/notes` | `body` | 201 note | 11 |
| `POST /admin/aml/cases/{id}/links` | `link_type` (`alert`, `transaction`, `report`, `screening`), `target_id` (a transaction is its `reference`) | 201 link | 12 |
| `POST /admin/aml/cases/{id}/attachments` | multipart `file` (and optional `filename`) | 201 attachment | 14 |
| `GET /admin/aml/cases/{id}/attachments/{attachment_id}` | | 200 the file; **fresh second factor** | 17 |
| `POST /admin/aml/cases/{id}/suspicion` | `reason` | 200 case; **fresh second factor** | 19 |
| `POST /admin/aml/cases/{id}/decision` | `decision`, `reason`, `notify` (default true), `notify_off_reason?` | 200 `{case, access}` or 202 approval; **fresh second factor** | 22, 26, 28 |
| `GET /admin/aml/users/{id}/risk` | | 200 rating and history | 29, 34 |
| `POST /admin/aml/users/{id}/risk` | `rating`, `reason` | 200 rating, or 202 approval when lowering from high | 31, 35 |

**List** (06, `GET /aml/cases?status=active&assigned_to=me`; `status=active` means not closed),
verbatim:

```json
{
 "success": true,
 "data": {
  "items": [
   {
    "id": "c43608d3-6341-4e66-840f-5ca134e16b75",
    "case_number": "AML-2026-0001",
    "user_id": "66ded619-8d0b-4a45-8786-f0845e5301f9",
    "status": "open",
    "priority": "high",
    "source": "alert",
    "assigned_to": "7f078b54-aab2-4526-983a-cadf5328c675",
    "opened_by": "7f078b54-aab2-4526-983a-cadf5328c675",
    "sla_due_at": "2026-12-14T13:24:14.431409+00:00",
    "decision": null,
    "decided_at": null,
    "suspicion_formed_at": null,
    "str_due_at": null,
    "str_reference": null,
    "str_filed_at": null,
    "created_at": "2026-12-11T13:24:14.431409+00:00",
    "updated_at": "2026-12-11T13:24:14.431409+00:00",
    "closed_at": null
   }
  ],
  "total": 1,
  "limit": 50,
  "offset": 0
 },
 "error": null,
 "request_id": "df4ca960f65f444dac70c916daa99d72"
}
```

**Detail** (03, 07, 24) is the same case object plus `decision_reason`, `decided_by`,
`decision_approval_id`, `retain_until`, and:
- `customer`: `{id, full_name, kyc_level, access_state, aml_risk_rating}`;
- `links[]`, `notes[]` (newest first), `attachments[]` (metadata only);
- `events[]`, the timeline, oldest first: `{kind, actor_id, detail, created_at}`, where `kind`
  is one of `opened`, `updated`, `linked`, `note`, `attachment`, `attachment_download`,
  `suspicion_formed`, `decision`, `str_filed`.

The full body is in capture 07.

**Note** (11): `{"body": "Called the bank: the sender account is a known mule."}` gives:

```json
{"id": "bce9abca-dcca-4c90-804b-1291646fa119", "case_id": "c43608d3-6341-4e66-840f-5ca134e16b75",
 "author_id": "7f078b54-aab2-4526-983a-cadf5328c675",
 "body": "Called the bank: the sender account is a known mule.",
 "created_at": "2026-12-11T13:24:14.522097+00:00"}
```
(the `data` of the envelope). A note added through the generic `POST /admin/notes` with
`target_type: case` lands on the same timeline.

**Attachment upload** (14), `data`:

```json
{"id": "6dec59dd-81d9-4aba-8f52-8682cd1e18ef", "filename": "bank letter.pdf",
 "mime": "application/pdf", "size_bytes": 116,
 "sha256": "a3f34ba11b703f95d5c74771429dc2e7885aa189c86aa3ed0ef9297d348e89dc",
 "uploaded_by": "7f078b54-aab2-4526-983a-cadf5328c675",
 "created_at": "2026-12-11T13:24:14.560992+00:00"}
```

**Download** (17): 200, the raw file. The headers, verbatim:
`content-type: application/pdf`, `content-disposition: attachment; filename="bank letter.pdf"`,
`cache-control: no-store` and `x-content-type-options: nosniff`.

**Decision, restrict** (22), `data` (the `case` is trimmed to the changed fields):

```json
{"case": {"id": "c43608d3-6341-4e66-840f-5ca134e16b75", "case_number": "AML-2026-0001",
          "status": "closed", "decision": "restrict",
          "decided_at": "2026-12-11T13:24:14.641840+00:00",
          "suspicion_formed_at": "2026-12-11T13:24:14.618124+00:00",
          "str_due_at": "2026-12-12T13:24:14.618124+00:00",
          "closed_at": "2026-12-11T13:24:14.641840+00:00"},
 "access": "restricted"}
```

`access` is one of:

| Value | Meaning |
|---|---|
| `none` | The decision does not act on the account (`clear`, `file_str`, `refer_to_anchor`, `refer_to_authorities`). |
| `restricted` / `suspended` | Applied now. |
| `already_limited` | The account was already restricted or suspended. The AML reason is now recorded on it, so lifting it needs a second admin. |
| `close_requested` | 202. See below. |
| `already_closed` | The account was already closed. |

**Decision, close_account** (26): 202. `data` is
`{approval_required: true, approval: {...}, case: {...}, access: "close_requested"}`. The
`approval` is the same object as in the approvals inbox, with `action_type: "user.close"` and
`summary.close_reason: "aml_alert"`. The case is closed at once, with `decision_approval_id`
pointing at that approval. The account itself closes only when a second admin approves it.

**Risk** (29), `data`:

```json
{"user_id": "66ded619-8d0b-4a45-8786-f0845e5301f9", "aml_risk_rating": "high",
 "history": [{"id": "0d991d6f-3ac8-4934-8941-7b2338968b2b", "from_rating": "low",
              "to_rating": "high", "source": "case", "reason": "Case AML-2026-0001: restrict",
              "actor_id": "7f078b54-aab2-4526-983a-cadf5328c675",
              "case_id": "c43608d3-6341-4e66-840f-5ca134e16b75", "screening_result_id": null,
              "approval_id": null, "created_at": "2026-12-11T13:24:14.644509+00:00"}]}
```

Lowering from high (31) answers 202 with `approval.action_type: "user.risk_lower"` and
`summary: {user_id, to_rating}`. A super admin other than the requester approves it in the
approvals inbox (33); break-glass is refused for it.

### 2.3 Errors the console must handle (exact strings from the captures)

| Status | `code` | `message` | When (capture) |
|---|---|---|---|
| 403 | `ADMIN_FORBIDDEN` | `Your role does not allow this action` (`details.permission`: `aml.work`) | support or finance on any case or risk route, or on case notes (02, 18, 36) |
| 403 | `ADMIN_FORBIDDEN` | same, `details.permission`: `aml.rules.approve` | compliance approving a risk lowering (32) |
| 404 | `USER_NOT_FOUND` | `User not found` | opening a case for an unknown customer (04) |
| 409 | `ALERT_IN_OTHER_CASE` | `That alert is already in another case.` (`details.alert_id`) | linking an alert that is in another case (05) |
| 422 | `CASE_ASSIGNEE_NOT_ALLOWED` | `That admin cannot work AML cases.` | assigning to support or finance (09) |
| 422 | `VALIDATION_ERROR` | `Validation failed` (pydantic `details`) | `PATCH` with `status: closed`: only a decision closes (10) |
| 409 | `CASE_LINK_EXISTS` | `That is already linked to this case.` | the same link twice (13) |
| 415 | `ATTACHMENT_TYPE_NOT_ALLOWED` | `Upload a PDF, PNG or JPG file.` (`details.allowed`) | wrong type, or bytes that disagree with the stated type (15) |
| 413 | `ATTACHMENT_TOO_LARGE` | `The file is larger than 5 MB.` (`details.max_bytes`) | over 5 MB (16) |
| 409 | `SUSPICION_ALREADY_FORMED` | `The STR clock has already started.` (`details.suspicion_formed_at`) | starting the clock twice (20) |
| 422 | `DECISION_REASON_REQUIRED` | `Write a reason of at least 10 characters.` | a decision without a real reason (21) |
| 409 | `CASE_CLOSED` | `This case is closed.` | deciding, patching or linking on a closed case (23) |
| 409 | `RISK_RATING_UNCHANGED` | `The rating is already set to that value.` (`details.aml_risk_rating`) | setting the same rating (30) |

Not captured; these come from the code and tests:
- An upload body over about 6 MB is stopped before the route. It answers 413
  `ATTACHMENT_TOO_LARGE` with `details: null` (`test_oversized_upload_refused_before_the_route`).
- `ATTACHMENT_STORAGE_UNAVAILABLE` 503 `Files cannot be stored right now.`
- `RISK_RATING_NEW_EVIDENCE` 409, when a super admin approves a lowering after the rating was
  raised again.
- `TARGET_OTHER_USER` 422 `That record is about another customer.`
- `TARGET_NOT_FOUND` 404, `CASE_NOT_FOUND` 404, `ATTACHMENT_NOT_FOUND` 404.

### 2.4 Field traps

- **Two shapes for one case.** List items, `PATCH`, suspicion and decision answers are the
  *summary*. Detail and open answer the summary plus `customer`, `links`, `notes`,
  `attachments` and `events`. After a write, refetch the detail rather than merging.
- **The decision answer nests the case** (`data.case`), and the 202 for `close_account` puts
  it next to `approval`. Other writes return the case at `data`.
- **`str_due_at` is null until the clock starts.** `file_str` starts the clock itself if it
  was not started.
- **`assigned_to` defaults to the opener.** `opened_by` is always the opener.
- **A note's `case_id` is `target_id` on the generic notes route.** On the case route it is
  `case_id`.
- **`aml_risk_rating` appears in the case detail's `customer`** and in `/risk`. Use `/risk`
  for the history.
- **A risk history row can be high → high.** A new trigger on an already high customer is
  recorded as evidence. Show it as "confirmed high", not as a change.

### 2.5 UX instructions for the console

- **Decisions are final.** Make the decision dialog say so, and demand a reason of 10
  characters or more before enabling the button. Show `access` back in plain words.
- `restrict` and `suspend` take effect immediately and **notify the customer with the neutral
  account notice** unless the admin turns `notify` off and gives `notify_off_reason`.
  Default the switch to on. When suspicion has formed, suggest turning it off: telling the
  customer anything could be tipping off.
- **`close_account` closes the case before the account closes.** Show the linked approval's
  status on the case page.
- **Show the STR countdown** from `str_due_at` (24 hours) in red when under 4 hours.
- **Never show cases, notes, the risk rating or decisions** in any screen support or finance
  can open, and never in anything the customer sees. Hide the menu for them.
- **Downloads and decisions ask for a fresh second factor.** On 401 step-up, prompt for the
  code and retry the same call.
- **Files are evidence: there is no delete button.** Say so near the upload control.

---

## Verification table

| Behaviour | Verified live? | Where |
|---|---|---|
| Add request is 202 with an approval, masked value only | Yes (local app) | screening/02 |
| Duplicate pending add refused | Yes (local app) | screening/03 |
| Bad value refused with field | Yes (local app) | screening/04 |
| Support and finance get 403 on AML pages | Yes (local app; support captured, finance by test) | screening/05, 14; `test_support_and_finance_cannot_see_the_watchlist_or_screening` |
| Compliance cannot approve; super admin can | Yes (local app) | screening/06, 07 |
| Already listed refused | Yes (local app) | screening/09 |
| A payment to a listed account is held (source watchlist, R13) | Partly: the gate call was made in process, the console views are live | screening/10, 11, 12; `test_watchlist_hit_raises_r13_and_holds` |
| Customer side refusal for that payment | Not captured here: same 423 as Task 6b | `transaction-holds/` captures |
| Resolve confirmed, resolve twice refused, bad value | Yes (local app) | screening/15, 16, 17 |
| Remove through approval | Yes (local app) | screening/18, 19, 20 |
| Watch list beats an active payment review; airtime/data target phone matched | Not live; unit tested | `test_payment_review_does_not_hide_a_watchlist_hit`, `test_bill_target_phone_on_the_list_is_held` |
| Onboarding screening after BVN | Not live: setting off by default, no provider; unit tested | `test_onboarding_screen_is_off_by_default_and_never_raises` |
| Expired entry ignored | Not live; unit tested | `test_expired_entry_ignored` |
| Staging | Not yet: routes deploy to staging when the PR merges | |
| Open, list, detail, patch, note, link a case | Yes (local app) | cases/01..13 |
| Upload (PDF accepted, wrong type and over 5 MB refused), audited download headers | Yes (local app; body not stored) | cases/14..17 |
| Support cannot read cases, case notes or risk | Yes (local app) | cases/02, 18, 36 |
| STR clock once; decision needs a reason; restrict applies; closed case refuses | Yes (local app) | cases/19..24 |
| close_account opens the user.close approval | Yes (local app) | cases/26 |
| Risk: raise by case, same value refused, lowering needs a super admin | Yes (local app) | cases/29..35 |
| Already limited account gets the AML reason; new evidence blocks a pending lowering | Not live; unit tested | `test_decision_on_an_already_limited_account_records_the_aml_reason`, `test_new_evidence_blocks_a_pending_lowering` |
| Upload over about 6 MB stopped before the route | Not live; API tested | `test_oversized_upload_refused_before_the_route` |
| Linked alerts | Inserted in the database for the capture (no alert engine yet, Task 7) | |

