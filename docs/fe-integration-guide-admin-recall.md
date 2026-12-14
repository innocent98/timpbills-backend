# FE integration guide: admin erroneous transfer recall (AML Task 9)

For the admin console (`/platform-admin`, marketing repo), transfer report screens. Plan:
`docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`, section 4.6 and Task 9.
Sign-in, CSRF, step-up, approvals, holds and the audit log are in
`docs/fe-integration-guide-admin-security.md`; this guide only adds the recall screens.

**Where the bodies come from.** Every JSON block below was copied by script from a response
captured against the LOCAL app (uvicorn on a scratch Postgres and Redis, branch
`feature/aml-transfer-recall`, 2026-12-14), not staging: these routes are not deployed until
the PR merges. Captures and the script that made them:
`docs/fe-integration-captures/aml-admin-local/transfer-recall/` and
`capture_transfer_recall.py`. The bank provider (Anchor) was the in-memory fake. Users,
balances, admins, the original transfers and two settings were written straight into the
scratch database. Names, emails (`*.example.com`) and phone numbers are made up.

---

## 1. What this is

A customer sent money to the wrong person and reported it. Staff can now work the report:
record progress, contact the recipient, hold the money in the recipient's wallet, and either
close the report or ask for a **forced reversal**, which a second admin must approve. Only that
approval moves money.

- A report never holds or moves money by itself.
- Reports have a response time: 4 business hours (Monday to Friday, 09:00 to 17:00 Lagos, no
  public holidays). `sla_due_at` is the deadline, `sla_overdue` says it has passed with no
  first response.
- **Forced reversal is switched off by default** (setting `recall_forced_reversal_enabled`).
  Until it is turned on, every report shows `blocked_reason: "forced_disabled"`. Holding,
  contacting and closing still work.

### What can NOT be reversed

Show the `recall.message` text next to a disabled reversal button. Never offer a reversal when
`recall.reversible` is `false`.

| `blocked_reason` | Message shown to the admin | What the admin can still do |
|---|---|---|
| `external_bank` | This went to another bank. Raise it with the bank or our provider. | Status, decision (`referred_to_anchor`, `referred_to_authorities`, `no_action`). No hold, no contact. |
| `funds_spent` | The recipient no longer has enough money. | Contact the recipient, hold what is left (enter a smaller amount), close. |
| `money_in_savings_pockets` | The recipient's money is in savings pockets. | Same. Pocket money is never taken. |
| `already_returned` | The recipient has already sent this money back. | Close. See "Payments back" below. |
| `already_refunded` | Timpbills has already refunded this transfer. | Close. |
| `already_reversed` | This transfer has already been reversed. | Nothing more. |
| `reversal_in_progress` | A reversal of this transfer is being sent. | Wait. |
| `previous_attempt_unconfirmed` | An earlier attempt is not confirmed yet. Wait up to 24 hours before trying again. | Wait. A hold is still allowed. |
| `no_money_moved` | No money moved for this money request. | Close. |
| `not_a_person_transfer` | This is not a transfer between two Timpbills users. | Close. |
| `transfer_not_completed` | The transfer has not completed. | Wait. |
| `already_a_return` | This is itself a returned transfer and cannot be reversed. | Close. |
| `sender_unavailable` | The sender's account cannot receive money. | Close or refer. |
| `recipient_unavailable` | The recipient's account cannot send money. | Close or refer. |
| `recipient_account_frozen` | The recipient's account is frozen at our provider. | Wait or refer. Support sees `recipient_unavailable` instead. |
| `recipient_balance_moving` | The recipient's balance is being moved. Try again later. | Wait. |
| `forced_disabled` | Forced reversal is switched off. | Everything except forced reversal. |

### Payments back

If the recipient has sent money to the sender **after** the reported transfer, that amount
counts as already returned, even if it was meant for something else. We do not guess what a
payment was for, because a wrong guess debits the recipient twice.

`recall.sent_back_payments` lists what was counted. If one of those payments was the return of
a **different** reported transfer, close that other report with `returned_by_recipient` and the
payment's `reference`; it then stops counting against this one. A payment for something that
was never reported cannot be untied: that report cannot be force reversed.

---

## 2. Roles

| Action | Permission | Support | Compliance / super admin | Finance |
|---|---|---|---|---|
| List, detail | `reports.view` | yes (fewer fields) | yes | no |
| Status, contact recipient, old resolve | `reports.resolve` | yes | yes | no |
| Hold | `recall.decide` + `funds.hold` + step-up | no | yes | no |
| Decision | `recall.decide` + step-up | no | yes | no |
| Approve or reject the reversal | `recall.decide` + step-up, on `/admin/approvals` | no | yes | no |

Finance on the detail route, `403`:

`06-detail-finance-403.json` (`403`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "ADMIN_FORBIDDEN",
    "message": "Your role does not allow this action",
    "details": {
      "permission": "reports.view"
    }
  },
  "request_id": "903b12abf5bb428287a92ea050381183"
}
```

**Support sees less.** Do not build one screen that expects every field. For support:
`disputed_amount` is absent, `earlier_reports` is absent, `hold` and `hold_id` carry nothing,
and `recall` has only four keys. Compare the two detail responses in section 3.

---

## 3. Reading reports

All routes are under `/api/v1/admin`.

### GET `/transfer-reports`

Existing route. New: `status` now accepts `open`, `investigating`, `awaiting_recipient`,
`resolved`; `overdue=true` keeps only reports past their response time. Response `200`, one item
shown in full:

`03-list-open.json` (`200`)

```json
{
  "success": true,
  "data": {
    "items": [
      {
        "id": "edcff61c-cf52-4e2e-8265-aa20afe64246",
        "status": "open",
        "reason": "wrong_person",
        "note": "I picked the wrong contact",
        "reporter_user_id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
        "counterparty_user_id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
        "transaction_reference": "202612141620TMPT5128e5HKDQ7DXPQM",
        "money_request_id": null,
        "created_at": "2026-12-14T15:20:06.625756+00:00",
        "resolved_at": null,
        "resolved_by": null,
        "resolution_note": null,
        "assigned_to": null,
        "sla_due_at": "2026-12-15T11:20:06.624995+00:00",
        "sla_overdue": false,
        "first_response_at": null,
        "resolution_code": null,
        "hold_id": null,
        "case_id": null,
        "disputed_amount": null
      }
    ],
    "total": 1,
    "limit": 20,
    "offset": 0
  },
  "error": null,
  "request_id": "feb94576a3bd41a3bdca62e6d7cc6f43"
}
```

### GET `/transfer-reports/{report_id}`

Compliance, `200`, new report:

`04-detail-compliance.json` (`200`)

```json
{
  "success": true,
  "data": {
    "id": "edcff61c-cf52-4e2e-8265-aa20afe64246",
    "status": "open",
    "reason": "wrong_person",
    "note": "I picked the wrong contact",
    "reporter_user_id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
    "counterparty_user_id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
    "transaction_reference": "202612141620TMPT5128e5HKDQ7DXPQM",
    "money_request_id": null,
    "created_at": "2026-12-14T15:20:06.625756+00:00",
    "resolved_at": null,
    "resolved_by": null,
    "resolution_note": null,
    "assigned_to": null,
    "sla_due_at": "2026-12-15T11:20:06.624995+00:00",
    "sla_overdue": false,
    "first_response_at": null,
    "resolution_code": null,
    "hold_id": null,
    "case_id": null,
    "disputed_amount": null,
    "transfer": {
      "reference": "202612141620TMPT5128e5HKDQ7DXPQM",
      "amount": "5000.00",
      "created_at": "2026-12-14T15:20:06.470744+00:00",
      "status": "success",
      "type": "p2p_sent"
    },
    "sender": {
      "id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
      "name": "Ada Demo",
      "email": "ada@recall.example.com",
      "phone": "+2348000000501"
    },
    "recipient": {
      "id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
      "name": "Bola Demo",
      "email": "bola@recall.example.com",
      "phone": "+2348000000502"
    },
    "recall": {
      "reversible": false,
      "blocked_reason": "forced_disabled",
      "message": "Forced reversal is switched off.",
      "recipient_can_cover": true,
      "recoverable_amount": "5000.00",
      "hold_blocks_voluntary_return": false,
      "sent_back_amount": "0.00",
      "sent_back_payments": []
    },
    "hold": null,
    "reversal": {
      "state": "none",
      "reference": null,
      "amount": null,
      "failure_code": null,
      "approval_id": null
    },
    "earlier_reports": []
  },
  "error": null,
  "request_id": "9cd8a1b672ce4e5eb8059c549e0389ae"
}
```

Support, same report, `200`:

`05-detail-support.json` (`200`)

```json
{
  "success": true,
  "data": {
    "id": "edcff61c-cf52-4e2e-8265-aa20afe64246",
    "status": "open",
    "reason": "wrong_person",
    "note": "I picked the wrong contact",
    "reporter_user_id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
    "counterparty_user_id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
    "transaction_reference": "202612141620TMPT5128e5HKDQ7DXPQM",
    "money_request_id": null,
    "created_at": "2026-12-14T15:20:06.625756+00:00",
    "resolved_at": null,
    "resolved_by": null,
    "resolution_note": null,
    "assigned_to": null,
    "sla_due_at": "2026-12-15T11:20:06.624995+00:00",
    "sla_overdue": false,
    "first_response_at": null,
    "resolution_code": null,
    "hold_id": null,
    "case_id": null,
    "transfer": {
      "reference": "202612141620TMPT5128e5HKDQ7DXPQM",
      "amount": "5000.00",
      "created_at": "2026-12-14T15:20:06.470744+00:00",
      "status": "success",
      "type": "p2p_sent"
    },
    "sender": {
      "id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
      "name": "Ada Demo",
      "email": "ada@recall.example.com",
      "phone": "+2348000000501"
    },
    "recipient": {
      "id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
      "name": "Bola Demo",
      "email": "bola@recall.example.com",
      "phone": "+2348000000502"
    },
    "recall": {
      "reversible": false,
      "blocked_reason": "forced_disabled",
      "message": "Forced reversal is switched off.",
      "recipient_can_cover": true
    },
    "hold": null,
    "reversal": {
      "state": "none",
      "reference": null,
      "amount": null,
      "failure_code": null,
      "approval_id": null
    }
  },
  "error": null,
  "request_id": "b22fb0a0399448a58609fc7bfedef4a9"
}
```

Field traps:

- `recall`, `reversal`, `hold`, `transfer`, `sender`, `recipient` exist **only on this detail
  route**, not on list items or on the responses of the write routes.
- `recall.recoverable_amount` is what a reversal could take right now (the smaller of what is
  still owed and what the recipient has free).
- `sent_back_amount` is `null` and `recipient` is `null` for a bank transfer.
- `hold` is `null` for support even when money is held.
- `resolution_note`, `note` are free text; escape them.

---

## 4. Working a report

Every write needs the CSRF header. All refuse a closed report with `409 REPORT_NOT_OPEN`.

### POST `/transfer-reports/{report_id}/status`

`status` is `investigating` or `awaiting_recipient`. Optional `assigned_to` (admin id), `case_id`
(needs `recall.decide`), `note` (up to 1000 characters). Unknown fields are refused.

`07-status-investigating.json`: `POST /api/v1/admin/transfer-reports/edcff61c-cf52-4e2e-8265-aa20afe64246/status`

Request:

```json
{
  "status": "investigating",
  "note": "Called the sender"
}
```

Response `200`:

```json
{
  "success": true,
  "data": {
    "id": "edcff61c-cf52-4e2e-8265-aa20afe64246",
    "status": "investigating",
    "reason": "wrong_person",
    "note": "I picked the wrong contact",
    "reporter_user_id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
    "counterparty_user_id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
    "transaction_reference": "202612141620TMPT5128e5HKDQ7DXPQM",
    "money_request_id": null,
    "created_at": "2026-12-14T15:20:06.625756+00:00",
    "resolved_at": null,
    "resolved_by": null,
    "resolution_note": null,
    "assigned_to": null,
    "sla_due_at": "2026-12-15T11:20:06.624995+00:00",
    "sla_overdue": false,
    "first_response_at": "2026-12-14T15:20:06.738545+00:00",
    "resolution_code": null,
    "hold_id": null,
    "case_id": null,
    "disputed_amount": null
  },
  "error": null,
  "request_id": "9f3903f1283a4f0dbbdf92189518176e"
}
```

Unknown case, `404`:

`08-status-unknown-case-404.json`: `POST /api/v1/admin/transfer-reports/edcff61c-cf52-4e2e-8265-aa20afe64246/status`

Request:

```json
{
  "status": "investigating",
  "case_id": "66a6ab2d-46b1-45d8-b609-052115a3b799"
}
```

Response `404`:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "CASE_NOT_FOUND",
    "message": "Case not found",
    "details": null
  },
  "request_id": "e6fa66f1b59c43228b5e0e8b46ad3de1"
}
```

Also possible: `422 ASSIGNEE_NOT_FOUND` "Pick an active admin." (not captured).

### POST `/transfer-reports/{report_id}/contact-recipient`

No body. Sends the recipient a neutral notice ("A payment you received is being reviewed.
Support will contact you.") and sets the status to `awaiting_recipient`. It does **not** say who
reported or why. Once per 24 hours.

`09-contact-recipient.json`: `POST /api/v1/admin/transfer-reports/edcff61c-cf52-4e2e-8265-aa20afe64246/contact-recipient`

Request:

```json
{}
```

Response `200`:

```json
{
  "success": true,
  "data": {
    "id": "edcff61c-cf52-4e2e-8265-aa20afe64246",
    "status": "awaiting_recipient",
    "reason": "wrong_person",
    "note": "I picked the wrong contact",
    "reporter_user_id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
    "counterparty_user_id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
    "transaction_reference": "202612141620TMPT5128e5HKDQ7DXPQM",
    "money_request_id": null,
    "created_at": "2026-12-14T15:20:06.625756+00:00",
    "resolved_at": null,
    "resolved_by": null,
    "resolution_note": null,
    "assigned_to": null,
    "sla_due_at": "2026-12-15T11:20:06.624995+00:00",
    "sla_overdue": false,
    "first_response_at": "2026-12-14T15:20:06.738545+00:00",
    "resolution_code": null,
    "hold_id": null,
    "case_id": null
  },
  "error": null,
  "request_id": "0d6b66f2f6894dea95f3fe4e2a96d711"
}
```

`10-contact-again-409.json`: `POST /api/v1/admin/transfer-reports/edcff61c-cf52-4e2e-8265-aa20afe64246/contact-recipient`

Request:

```json
{}
```

Response `409`:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_ALREADY_CONTACTED",
    "message": "The recipient was contacted in the last 24 hours.",
    "details": null
  },
  "request_id": "08b0dedd6c2f43d38819d90c8665d22b"
}
```

### POST `/transfer-reports/{report_id}/hold`

Never automatic. Fields: `confirmed_unintended_recipient` (must be `true`: make it an explicit
checkbox), `note` (3 to 500), optional `amount` (defaults to the disputed or transfer amount),
`expires_in_days` (1 to 90, default 14). Step-up required.

`14-hold-placed.json`: `POST /api/v1/admin/transfer-reports/edcff61c-cf52-4e2e-8265-aa20afe64246/hold`

Request:

```json
{
  "note": "Wrong person, money still there",
  "confirmed_unintended_recipient": true
}
```

Response `200`:

```json
{
  "success": true,
  "data": {
    "id": "edcff61c-cf52-4e2e-8265-aa20afe64246",
    "status": "awaiting_recipient",
    "reason": "wrong_person",
    "note": "I picked the wrong contact",
    "reporter_user_id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
    "counterparty_user_id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
    "transaction_reference": "202612141620TMPT5128e5HKDQ7DXPQM",
    "money_request_id": null,
    "created_at": "2026-12-14T15:20:06.625756+00:00",
    "resolved_at": null,
    "resolved_by": null,
    "resolution_note": null,
    "assigned_to": null,
    "sla_due_at": "2026-12-15T11:20:06.624995+00:00",
    "sla_overdue": false,
    "first_response_at": "2026-12-14T15:20:06.738545+00:00",
    "resolution_code": null,
    "hold_id": "aaec35f9-3333-4702-b271-0f9cd79badce",
    "case_id": null,
    "disputed_amount": "5000.00",
    "hold": {
      "id": "aaec35f9-3333-4702-b271-0f9cd79badce",
      "kind": "wallet",
      "user_id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
      "amount": "5000.00",
      "reason_code": "transfer_recall",
      "note": "Wrong person, money still there",
      "case_id": null,
      "notify": true,
      "status": "active",
      "placed_by": "0c5e962e-3e5f-44f5-9831-5d76b83b42d5",
      "created_at": "2026-12-14T15:20:06.819579+00:00",
      "expires_at": "2026-12-28T15:20:06.819579+00:00",
      "released_at": null,
      "released_by": null,
      "release_reason": null
    }
  },
  "error": null,
  "request_id": "e051f38b808c4f52a4525635efc72aa6"
}
```

The recipient is told that funds are on hold. **While the hold is active the recipient may be
unable to send the money back themselves**: `recall.hold_blocks_voluntary_return` is `true` on
the detail response. Tell the admin; if the recipient agrees to return it, release the hold
first (`/admin/holds`, security guide).

Errors:

| Status | Code | Message | Meaning |
|---|---|---|---|
| 403 | `ADMIN_FORBIDDEN` | Your role does not allow this action | `details.permission` names what is missing |
| 422 | `VALIDATION_ERROR` | Validation failed | e.g. checkbox not ticked |
| 409 | `RECALL_AMOUNT_TOO_HIGH` | The amount is more than can still be recovered. | `details.recoverable` |
| 409 | `HOLD_EXCEEDS_BALANCE` | The hold is more than the money left to hold in this wallet. | `details.holdable` |
| 409 | `RECALL_ALREADY_HELD` | Money for this transfer is already on hold. | one hold per transfer |
| 409 | `RECALL_NOT_POSSIBLE` | (the message in section 1) | `details.reason` |
| 409 | `PAYMENT_IN_PROGRESS` | A payment by this user is in progress. Try again in a moment. | retry (not captured) |
| 503 | `HOLD_UNAVAILABLE` | Try again in a moment. | retry (not captured) |

`11-hold-support-403.json` (`403`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "ADMIN_FORBIDDEN",
    "message": "Your role does not allow this action",
    "details": {
      "permission": "recall.decide"
    }
  },
  "request_id": "6838ff5458ac43e092e382406cbac029"
}
```

`12-hold-not-confirmed.json` (`422`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Validation failed",
    "details": [
      {
        "type": "literal_error",
        "loc": [
          "body",
          "confirmed_unintended_recipient"
        ],
        "msg": "Input should be True",
        "input": false,
        "ctx": {
          "expected": "True"
        }
      }
    ]
  },
  "request_id": "20f5f8164038410cab6eff9ec630dc76"
}
```

`13-hold-too-high-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_AMOUNT_TOO_HIGH",
    "message": "The amount is more than can still be recovered.",
    "details": {
      "recoverable": "5000.00"
    }
  },
  "request_id": "7099d576da6647fd965f0a8ddfbc4f6f"
}
```

`29-hold-exceeds-balance-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "HOLD_EXCEEDS_BALANCE",
    "message": "The hold is more than the money left to hold in this wallet.",
    "details": {
      "holdable": "300.00"
    }
  },
  "request_id": "39854bbe913c48f79fa9fd08a5282189"
}
```

`38-hold-already-returned-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_NOT_POSSIBLE",
    "message": "The recipient has already sent this money back.",
    "details": {
      "reason": "already_returned"
    }
  },
  "request_id": "d5e0911a9b6d42f9bf17bf8022ee7fbc"
}
```

`43-hold-external-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_NOT_POSSIBLE",
    "message": "This went to another bank. Raise it with the bank or our provider.",
    "details": {
      "reason": "external_bank"
    }
  },
  "request_id": "80ede86ba9954d4293ef2ca0d994a0b5"
}
```

### POST `/transfer-reports/{report_id}/decision`

Step-up required. Fields: `resolution_code`, `note` (3 to 500), `amount` (forced reversal only),
`return_reference` (`returned_by_recipient` only).

| `resolution_code` | Effect |
|---|---|
| `returned_by_recipient` | Closes. Needs the reference of a completed transfer from the recipient back to the sender, made after the reported one and not used by another report. |
| `no_action`, `duplicate`, `referred_to_anchor`, `referred_to_authorities` | Closes. |
| `refunded_by_us` | Closes and blocks any later reversal of this transfer. **It records a refund made elsewhere; it pays nothing.** |
| `forced_reversal` | Does not close. Returns `202` with an approval request (section 5). |

Closing releases the report's hold and tells the reporter the report is closed. No decision by
itself moves money.

Closed with `200`:

`30-decision-no-action.json`: `POST /api/v1/admin/transfer-reports/5a0cdd00-171d-461e-b460-9795510b012f/decision`

Request:

```json
{
  "resolution_code": "no_action",
  "note": "Money already spent"
}
```

Response `200`:

```json
{
  "success": true,
  "data": {
    "id": "5a0cdd00-171d-461e-b460-9795510b012f",
    "status": "resolved",
    "reason": "wrong_person",
    "note": "I picked the wrong contact",
    "reporter_user_id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
    "counterparty_user_id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
    "transaction_reference": "202612141620TMPT5128e54CEY05E33F",
    "money_request_id": null,
    "created_at": "2026-12-14T15:20:07.256544+00:00",
    "resolved_at": "2026-12-14T15:20:07.384704+00:00",
    "resolved_by": "0c5e962e-3e5f-44f5-9831-5d76b83b42d5",
    "resolution_note": "Money already spent",
    "assigned_to": null,
    "sla_due_at": "2026-12-15T11:20:07.256277+00:00",
    "sla_overdue": false,
    "first_response_at": "2026-12-14T15:20:07.384704+00:00",
    "resolution_code": "no_action",
    "hold_id": null,
    "case_id": null,
    "disputed_amount": null
  },
  "error": null,
  "request_id": "11aa1bcf3ac14256bb4d94013bc4c61d"
}
```

Returned by the recipient, `200`:

`40-decision-returned-by-recipient.json`: `POST /api/v1/admin/transfer-reports/b7d92263-4130-42fd-aa1d-f1b5c047b8df/decision`

Request:

```json
{
  "resolution_code": "returned_by_recipient",
  "note": "Sent back",
  "return_reference": "202612141620TMPT08e94eMABMGZ5YQH"
}
```

Response `200`:

```json
{
  "success": true,
  "data": {
    "id": "b7d92263-4130-42fd-aa1d-f1b5c047b8df",
    "status": "resolved",
    "reason": "wrong_person",
    "note": "I picked the wrong contact",
    "reporter_user_id": "5128e5a5-6225-4b59-91b3-8873d366a5f2",
    "counterparty_user_id": "08e94ed3-a363-4b23-ad68-cdb97ef299d4",
    "transaction_reference": "202612141620TMPT5128e5Q0KE22RFWS",
    "money_request_id": null,
    "created_at": "2026-12-14T15:20:08.112269+00:00",
    "resolved_at": "2026-12-14T15:20:08.458904+00:00",
    "resolved_by": "0c5e962e-3e5f-44f5-9831-5d76b83b42d5",
    "resolution_note": "Sent back",
    "assigned_to": null,
    "sla_due_at": "2026-12-15T11:20:08.111846+00:00",
    "sla_overdue": false,
    "first_response_at": "2026-12-14T15:20:08.458904+00:00",
    "resolution_code": "returned_by_recipient",
    "hold_id": null,
    "case_id": null,
    "disputed_amount": null
  },
  "error": null,
  "request_id": "f3b77f48ebd9417c9bd065e47cb7deb9"
}
```

Wrong return reference, `422`:

`39-decision-returned-bad-reference.json` (`422`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_RETURN_INVALID",
    "message": "Give the reference of a completed transfer from the recipient back to the sender.",
    "details": null
  },
  "request_id": "c515ba0c39434fa0bb7827f4d0a8a57c"
}
```

Forced reversal requested, `202`:

`18-decision-forced-202.json`: `POST /api/v1/admin/transfer-reports/edcff61c-cf52-4e2e-8265-aa20afe64246/decision`

Request:

```json
{
  "resolution_code": "forced_reversal",
  "note": "Recipient agreed on a call"
}
```

Response `202`:

```json
{
  "success": true,
  "data": {
    "id": "80fdee06-c953-4748-afd9-d05767cfe071",
    "action_type": "recall.forced_reversal",
    "summary": {
      "report_id": "edcff61c-cf52-4e2e-8265-aa20afe64246",
      "amount": "5000.00",
      "original_reference": "202612141620TMPT5128e5HKDQ7DXPQM"
    },
    "redacted": false,
    "status": "pending",
    "reason": "Recipient agreed on a call",
    "requested_by": {
      "id": "0c5e962e-3e5f-44f5-9831-5d76b83b42d5",
      "email": "comp@recall.example.com",
      "full_name": "Comp Capture"
    },
    "requested_at": "2026-12-14T15:20:06.880185+00:00",
    "expires_at": "2026-12-15T15:20:06.880185+00:00",
    "decided_by": null,
    "decided_at": null,
    "decision_reason": null,
    "self_approved": false,
    "executed_at": null,
    "you_can_approve": false,
    "you_can_reject": true
  },
  "error": null,
  "request_id": "28e975c5deb7422287b382d11ff83bb3"
}
```

Errors:

`17-decision-forced-disabled-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_FORCED_DISABLED",
    "message": "Forced reversal is switched off.",
    "details": null
  },
  "request_id": "0322c8b6ae204641b278c44899652299"
}
```

`20-decision-while-pending-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_APPROVAL_PENDING",
    "message": "A reversal is waiting for approval. Reject it first.",
    "details": null
  },
  "request_id": "e3f9562f975b4874a8db06ebec0cd848"
}
```

`25-decision-resolved-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "REPORT_NOT_OPEN",
    "message": "Only an open report can be changed.",
    "details": null
  },
  "request_id": "d939e6748de24bdaa874ce82fb751e4d"
}
```

`28-decision-forced-funds-spent-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_NOT_POSSIBLE",
    "message": "The recipient no longer has enough money.",
    "details": {
      "reason": "funds_spent"
    }
  },
  "request_id": "05bc93a8bfcd42adbe52b2612fc52f6b"
}
```

`37-decision-forced-already-returned-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_NOT_POSSIBLE",
    "message": "The recipient has already sent this money back.",
    "details": {
      "reason": "already_returned"
    }
  },
  "request_id": "05b6bf39b3574bd1b821c20a3d4aba73"
}
```

`45-decision-forced-external-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_NOT_POSSIBLE",
    "message": "This went to another bank. Raise it with the bank or our provider.",
    "details": {
      "reason": "external_bank"
    }
  },
  "request_id": "490a71c20fda436191bbad519afa89f1"
}
```

Also possible: `422 RECALL_AMOUNT_INVALID`, `409 RECALL_AMOUNT_TOO_HIGH` with `details.maximum`
"The amount is more than the disputed transfer.", `409 RECALL_REVERSAL_IN_PROGRESS`,
`409 RECALL_PREVIOUS_UNCONFIRMED` (none captured).

### POST `/transfer-reports/{report_id}/resolve` (the old close button)

Still works for a report with no recall behind it. With a hold, a waiting approval or a
reversal behind it:

`16-resolve-with-hold-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECALL_USE_DECISION",
    "message": "This report has a recall in progress. Close it with a recall decision.",
    "details": null
  },
  "request_id": "5fd54e2532544ee5be1a857c88a3bdeb"
}
```

---

## 5. The second admin

The request from `202` appears in `GET /admin/approvals` with
`action_type: "recall.forced_reversal"`. It expires after 24 hours. The requester cannot
approve it (`you_can_approve: false`):

`21-approve-own-403.json` (`403`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "APPROVAL_SELF_APPROVE",
    "message": "A different admin must approve your request.",
    "details": null
  },
  "request_id": "2af94b05bf364146b362cc397d8e5145"
}
```

A super admin can approve their own request with `break_glass: true` and a written reason
(flagged, as for other approvals; not captured here).

While it waits, the detail response shows `reversal.state: "pending_approval"`:

`19-detail-pending-approval.json` (`200`), `data.reversal` only

```json
{
  "state": "pending_approval",
  "reference": null,
  "amount": "5000.00",
  "failure_code": null,
  "approval_id": "80fdee06-c953-4748-afd9-d05767cfe071"
}
```

### POST `/approvals/{approval_id}/approve`

`200`:

`22-approve-second-person.json`: `POST /api/v1/admin/approvals/80fdee06-c953-4748-afd9-d05767cfe071/approve`

Request:

```json
{
  "reason": "Checked"
}
```

Response `200`:

```json
{
  "success": true,
  "data": {
    "id": "80fdee06-c953-4748-afd9-d05767cfe071",
    "action_type": "recall.forced_reversal",
    "summary": {
      "report_id": "edcff61c-cf52-4e2e-8265-aa20afe64246",
      "amount": "5000.00",
      "original_reference": "202612141620TMPT5128e5HKDQ7DXPQM"
    },
    "redacted": false,
    "status": "executed",
    "reason": "Recipient agreed on a call",
    "requested_by": {
      "id": "0c5e962e-3e5f-44f5-9831-5d76b83b42d5",
      "email": "comp@recall.example.com",
      "full_name": "Comp Capture"
    },
    "requested_at": "2026-12-14T15:20:06.880185+00:00",
    "expires_at": "2026-12-15T15:20:06.880185+00:00",
    "decided_by": {
      "id": "e4decbe2-f09f-41da-af70-500667208ebd",
      "email": "boss@recall.example.com",
      "full_name": "Boss Capture"
    },
    "decided_at": "2026-12-14T15:20:06.998926+00:00",
    "decision_reason": "Checked",
    "self_approved": false,
    "executed_at": "2026-12-14T15:20:06.998926+00:00",
    "you_can_approve": false,
    "you_can_reject": false,
    "reversal": {
      "state": "completed",
      "reference": "202612141620TMRV08e94e1SBND3B8T2",
      "failure_code": null
    }
  },
  "error": null,
  "request_id": "b0514d762e624fefa2807fb2170295c8"
}
```

> **Trap: `status: "executed"` does not mean the money moved.** It means the approval was carried
> out. Read `reversal.state`.

The provider refused the transfer, still `200`:

`33-approve-provider-refuses.json`: `POST /api/v1/admin/approvals/302c613c-e4f4-450e-9865-63a62cacc8b4/approve`

Request:

```json
{}
```

Response `200`:

```json
{
  "success": true,
  "data": {
    "id": "302c613c-e4f4-450e-9865-63a62cacc8b4",
    "action_type": "recall.forced_reversal",
    "summary": {
      "report_id": "64402e67-2e64-4912-bc94-c72f283ea032",
      "amount": "3000.00",
      "original_reference": "202612141620TMPT5128e5R5CPEAE4RS"
    },
    "redacted": false,
    "status": "executed",
    "reason": "Recipient agreed on a call",
    "requested_by": {
      "id": "0c5e962e-3e5f-44f5-9831-5d76b83b42d5",
      "email": "comp@recall.example.com",
      "full_name": "Comp Capture"
    },
    "requested_at": "2026-12-14T15:20:07.577544+00:00",
    "expires_at": "2026-12-15T15:20:07.577544+00:00",
    "decided_by": {
      "id": "e4decbe2-f09f-41da-af70-500667208ebd",
      "email": "boss@recall.example.com",
      "full_name": "Boss Capture"
    },
    "decided_at": "2026-12-14T15:20:07.685605+00:00",
    "decision_reason": null,
    "self_approved": false,
    "executed_at": "2026-12-14T15:20:07.685605+00:00",
    "you_can_approve": false,
    "you_can_reject": false,
    "reversal": {
      "state": "failed",
      "reference": "202612141620TMRV08e94e8YR1MBR1NK",
      "failure_code": "ACCOUNT_FROZEN_DESTINATION"
    }
  },
  "error": null,
  "request_id": "5778f3131e244969a574d7c085dc8da5"
}
```

| `reversal.state` | Meaning | What to show |
|---|---|---|
| `completed` | Money is back with the sender; the report is closed; the hold is released. | Done. |
| `sending` | Sent, answer not known yet. A background job finishes it. | "Being sent". Refresh the detail every 30 to 60 seconds while the screen is open. Do not offer another reversal. |
| `failed` | No money moved as far as we know. The report stays open and the hold stays. | Show `failure_code`. A new request is allowed once the failure is certain (see `previous_attempt_unconfirmed`, up to 24 hours). |
| `pending_approval` | Waiting for the second admin. | Approve / reject. |
| `none` | No reversal asked. | |

Detail after a completed reversal:

`24-detail-reversed.json` (`200`), `data.reversal` only

```json
{
  "state": "completed",
  "reference": "202612141620TMRV08e94e1SBND3B8T2",
  "amount": "5000.00",
  "failure_code": null,
  "approval_id": "80fdee06-c953-4748-afd9-d05767cfe071"
}
```

Detail after a failed one:

`34-detail-reversal-failed.json` (`200`), `data.reversal` only

```json
{
  "state": "failed",
  "reference": "202612141620TMRV08e94e8YR1MBR1NK",
  "amount": "3000.00",
  "failure_code": "ACCOUNT_FROZEN_DESTINATION",
  "approval_id": "302c613c-e4f4-450e-9865-63a62cacc8b4"
}
```

Approving again, `409`:

`23-approve-again-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "APPROVAL_NOT_PENDING",
    "message": "This request is already executed.",
    "details": {
      "status": "executed"
    }
  },
  "request_id": "bc3400e4f2944816baf4841ad842a9a7"
}
```

Other refusals on approve (the request stays pending, nothing moves; reject it if it can no
longer go ahead): every `RECALL_NOT_POSSIBLE` reason above, `409 RECALL_FORCED_DISABLED`,
`409 RECALL_FUNDS_SPENT` "The recipient no longer has enough money." with `details.available`,
`409 RECALL_AMOUNT_TOO_HIGH`, `409 RECALL_PREVIOUS_UNCONFIRMED`,
`409 RECALL_REVERSAL_IN_PROGRESS`, `409 RECALL_ALREADY_REVERSED`,
`409 PAYMENT_IN_PROGRESS`, `503 RECALL_UNAVAILABLE` (not captured).

---

## 6. Report states

```
open ──status/contact──▶ investigating / awaiting_recipient ──decision──▶ resolved
  └──────────────────────────── decision / approved reversal ────────────▶ resolved
```

A report cannot be reopened. A customer has one unresolved report per transfer; a second one
while it is unresolved gets `409`:

`02-customer-report-again-409.json` (`409`)

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "REPORT_ALREADY_OPEN",
    "message": "You have already reported this. We are looking into it.",
    "details": null
  },
  "request_id": "acf55afb2c9b4fefa303253d775be5ba"
}
```

---

## 7. Money already spent, and external banks

The admin must be able to say "we cannot get this back". Report where the money was partly
spent:

`27-detail-funds-spent.json` (`200`), `data.recall` only

```json
{
  "reversible": false,
  "blocked_reason": "funds_spent",
  "message": "The recipient no longer has enough money.",
  "recipient_can_cover": false,
  "recoverable_amount": "300.00",
  "hold_blocks_voluntary_return": false,
  "sent_back_amount": "0.00",
  "sent_back_payments": []
}
```

Bank transfer to another bank:

`42-detail-external-bank.json` (`200`), `data.recall` only

```json
{
  "reversible": false,
  "blocked_reason": "external_bank",
  "message": "This went to another bank. Raise it with the bank or our provider.",
  "recipient_can_cover": false,
  "recoverable_amount": "0.00",
  "hold_blocks_voluntary_return": false,
  "sent_back_amount": null,
  "sent_back_payments": []
}
```

---

## 8. What customers receive

| Event | Who | Title / body |
|---|---|---|
| `transfer_report_received` | reporter | We received your report / We received your report about a transfer and will update you. |
| `transfer_report_resolved` | reporter | Your report has been closed / We have finished looking into your report. Please contact support if you have questions. |
| `transfer_review_recipient` | recipient, on contact | A payment you received is being reviewed / A payment you received is being reviewed. Support will contact you. |
| `funds_on_hold`, `funds_hold_released` | recipient, on hold and release | existing hold wording |
| `transfer_return_debited` | recipient | Money was returned from your wallet / Money from a transfer you received has been returned to the sender. Please contact support if you have questions. |
| `transfer_return_credited` | sender | Money is back in your wallet / Money from your transfer has been returned to your wallet. |

The reversal shows in both histories as an ordinary transfer with a `TMRV` reference. It is left
out of limits, recent recipients, referral qualification and AML rules.

---

## 9. Verification

| Behaviour | Verified |
|---|---|
| List, detail (compliance, support, finance 403) | live, local app |
| Status, contact, contact cool-off, unknown case | live, local app |
| Hold, and its refusals shown with bodies | live, local app |
| Decisions `no_action`, `returned_by_recipient`, `referred_to_anchor`, forced request | live, local app |
| Self approve refused, second admin approves, approve twice | live, local app |
| Completed reversal, provider refusal at once | live, local app, **fake provider** |
| `sending`, the background sweep, late completion, retry rules | automated tests only |
| `recipient_account_frozen`, pockets, sender or recipient unavailable | automated tests only |
| `sent_back_payments` tying a payment to another report | automated tests (the list itself is captured) |
| Break glass self approval | automated tests only |
| `PAYMENT_IN_PROGRESS`, `HOLD_UNAVAILABLE`, `RECALL_UNAVAILABLE` | not exercised live |
| Customer notifications arriving on a device; how the app shows the new types | **not verified** |
| Anything against the real Anchor sandbox | **not verified** |
