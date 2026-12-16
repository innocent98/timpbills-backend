# FE integration guide: admin AML (watch list, screening, cases, reporting)

For the admin console (`/platform-admin`, marketing repo). AML plan
`docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md` sections 4.4 to 4.7.
Sign-in, step-up, approvals, holds and the audit log are in
`docs/fe-integration-guide-admin-security.md`; this guide only adds the AML screens.

**Where the bodies come from.** Unless a section says otherwise, every response below was captured against the LOCAL app
(uvicorn on a scratch Postgres and Redis, this branch, 2026-12-11), not staging: these
routes are not deployed until the PR merges. Captures and the script that made them:
`docs/fe-integration-captures/aml-admin-local/screening/` (`capture_aml_screening.py`) and
`cases/` (`capture_aml_cases.py`) and `reports/` (`capture_aml_reports.py`).
Ids and timestamps are from that run. The account number is a made-up placeholder
(`0000012345`); emails are `*.example.com`.

**Who sees this.** Only roles with `aml.work` (compliance, super admin). Support and finance
get 403 on every route here (tipping off: they must not learn that a customer is being
looked at). Hide the AML menu for them; `GET /admin/me` lists the permissions.

---

## Monitoring rules and alerts (Task 7)

**Where the bodies come from.** Every JSON block in this section was captured against the
LOCAL app (uvicorn on a scratch Postgres and Redis, branch `feature/aml-monitoring-engine`,
2026-12-14), not staging: these routes are not deployed until the PR merges. Captures and
the script that made them: `docs/fe-integration-captures/aml-admin-local/alerts/`
(`capture_aml_alerts.py`). Two things in that run are **not** HTTP calls: the customers'
transactions were inserted straight into the scratch database, and the engine was run in
the script's process instead of by the 5 minute Celery beat. All names, account numbers and
emails are made up.

**Who sees this.** Only roles with `aml.work` (compliance, super admin). Support and finance
get 403 on every route here (tipping off: they must not learn that a customer is being looked
at). Hide the AML menu for them; `GET /admin/me` lists the permissions. Nothing here is ever
shown to a customer.

### What it is, in the console's terms

- **Rules** (14 of them) look at customers' money movements every 5 minutes and raise
  **alerts**. Thresholds are editable, with a second admin's approval.
- The **engine mode** says whether anything happens at all:
  `off` (the default, nothing runs), `shadow` (alerts are raised and marked `shadow`, no
  payment is ever paused), `live` (real alerts, and rules R04 and R07 may pause a payment).
- An alert goes `new` → `in_review` → `closed_false_positive` or `closed_no_action`.
  `escalated` is set only by opening a case from the alert (see "Opening a case from an alert").
- A finding is not raised twice within its own window (a day to 30 days, by rule). R09 on
  one phone raises again for each further account; R08, and R09 on one network address, when
  the count doubles.
- **Deadlines** (`due_at`): high 1 business day, medium 3 business days, low 7 days.
- A paused payment shows up in the existing **Holds** queue (source `rule`), and also as an
  alert whose context has `held_before_send: true`. Release or reject it from Holds; closing
  the alert does not release the money.

### Endpoints (cookie session; CSRF header on writes)

| Method and path | Permission | Notes |
|---|---|---|
| `GET /api/v1/admin/aml/rules` | `aml.work` | rules, thresholds, engine mode |
| `PUT /api/v1/admin/aml/rules/{code}` | `aml.rules.request` | always **202** with an approval |
| `GET /api/v1/admin/aml/alerts` | `aml.work` | filters: `status` (`new, in_review, escalated, closed_false_positive, closed_no_action, open`), `severity`, `rule`, `user_id`, `assigned_to`, `shadow`, `overdue`, `limit` (1 to 100, default 50), `offset` |
| `GET /api/v1/admin/aml/alerts/{id}` | `aml.work` | each read is written to the audit log |
| `PATCH /api/v1/admin/aml/alerts/{id}` | `aml.work` + fresh step-up | assign, start review, close |
| `PUT /api/v1/admin/settings/aml_engine_mode` | `aml.rules.request` | the existing settings route; needs approval |

Approving a rule or mode change goes through the existing
`POST /api/v1/admin/approvals/{id}/approve` and `/reject`, and needs `aml.rules.approve`
(super admin only).

### Rules

`GET /api/v1/admin/aml/rules`

Response **200** (capture 01 trimmed: R01 and R04 of 14 rules):

```json
{
  "success": true,
  "data": {
    "engine_mode": "off",
    "last_full_run_at": null,
    "rules": [
      {
        "code": "R01",
        "name": "Many transfers in a short time",
        "description": "Money sent many times within one hour or within 24 hours.",
        "enabled": true,
        "severity": "medium",
        "action": "alert",
        "can_hold": false,
        "params": {
          "per_day": 30,
          "per_hour": 10
        },
        "version": 1,
        "updated_by": null,
        "updated_at": "2026-12-14T13:19:27.293783+00:00"
      },
      {
        "code": "R04",
        "name": "Money in and straight out again",
        "description": "Large credits mostly sent on within an hour, repeatedly in a week.",
        "enabled": true,
        "severity": "medium",
        "action": "hold",
        "can_hold": true,
        "params": {
          "min_times": 2,
          "high_times": 3,
          "min_inbound": "200000",
          "out_percent": 80,
          "window_days": 7,
          "within_minutes": 60,
          "high_min_inbound": "500000"
        },
        "version": 1,
        "updated_by": null,
        "updated_at": "2026-12-14T13:19:27.293783+00:00"
      }
    ]
  },
  "error": null,
  "request_id": "5602b6680e9b4f8195dffca933a06c90"
}
```

The 14 rules as seeded (from capture 29; R01 was edited during the run, so it shows
`per_hour: 8`, the starting value is 10):

| Code | Name | Severity | Can pause a payment | Thresholds |
|---|---|---|---|---|
| R01 | Many transfers in a short time | medium | no | `{"per_day": 30, "per_hour": 8}` |
| R02 | Daily limit nearly used up again and again | medium | no | `{"days": 3, "window_days": 7, "percent_of_daily": 90}` |
| R03 | Transfers just under the limit | medium | no | `{"low_percent": 90, "high_percent": 100, "window_hours": 24, "min_transfers": 3}` |
| R04 | Money in and straight out again | medium | yes | `{"min_times": 2, "high_times": 3, "min_inbound": "200000", "out_percent": 80, "window_days": 7, "within_minutes": 60, "high_min_inbound": "500000"}` |
| R05 | Many new recipients | medium | no | `{"min_new": 5, "window_hours": 24}` |
| R06 | Quiet account suddenly active | medium | no | `{"min_amount": "100000", "dormant_days": 90, "window_hours": 24}` |
| R07 | One large amount | medium | yes | `{"high_amount": "3000000", "medium_amount": "1000000"}` |
| R08 | Repeated wrong PINs or failed face checks | high | no | `{"window_days": 7, "pin_lockouts": 3, "face_failures": 5}` |
| R09 | Device or address shared by accounts | high | no | `{"ip_users": 5, "ip_severity": "low", "device_users": 3, "ip_window_hours": 24, "device_window_days": 30}` |
| R10 | Transfers to unrelated names | low | no | `{"min_names": 3, "min_total": "200000", "window_days": 7}` |
| R11 | Money from many senders | medium | no | `{"min_senders": 10, "window_hours": 24}` |
| R12 | New account sending a lot | low | no | `{"min_out": "50000", "max_age_days": 7, "window_hours": 24}` |
| R14 | Monitoring health | high | no | `{"cursor_max_age_minutes": 15}` |
| R15 | Protection turned off, then a large amount sent | medium | no | `{"min_amount": "100000", "window_hours": 24}` |

R13 (screening match) is not in this list: it has no thresholds and arrives with the
screening release. An alert for it has `rule_name` "Screening match".

### Turning the engine on

`PUT /api/v1/admin/settings/aml_engine_mode`

Request:

```json
{
  "value": "shadow",
  "reason": "Start the seven day shadow run"
}
```

Response **202** (capture 04):

```json
{
  "success": true,
  "data": {
    "approval_required": true,
    "approval": {
      "id": "743d59df-a214-4b36-afe5-c4f89569f639",
      "action_type": "setting.change",
      "summary": {
        "setting": "aml_engine_mode",
        "new_value": "shadow"
      },
      "redacted": false,
      "status": "pending",
      "reason": "Start the seven day shadow run",
      "requested_by": {
        "id": "4a3e8800-1cba-470b-a398-1df121bde692",
        "email": "compliance@alerts.example.com",
        "full_name": "Compliance Capture"
      },
      "requested_at": "2026-12-14T13:19:47.208948+00:00",
      "expires_at": "2026-12-15T13:19:47.208948+00:00",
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
  "request_id": "f8b064ce945c4de2b7dc3f6b30f69fb1"
}
```

The super admin then approves it:

`POST /api/v1/admin/approvals/743d59df-a214-4b36-afe5-c4f89569f639/approve`

Request:

```json
{
  "reason": "Agreed"
}
```

Response **200** (capture 05):

```json
{
  "success": true,
  "data": {
    "id": "743d59df-a214-4b36-afe5-c4f89569f639",
    "action_type": "setting.change",
    "summary": {
      "setting": "aml_engine_mode",
      "new_value": "shadow"
    },
    "redacted": false,
    "status": "executed",
    "reason": "Start the seven day shadow run",
    "requested_by": {
      "id": "4a3e8800-1cba-470b-a398-1df121bde692",
      "email": "compliance@alerts.example.com",
      "full_name": "Compliance Capture"
    },
    "requested_at": "2026-12-14T13:19:47.208948+00:00",
    "expires_at": "2026-12-15T13:19:47.208948+00:00",
    "decided_by": {
      "id": "14e92952-c97b-4644-81d6-a8ad1c41056d",
      "email": "boss@alerts.example.com",
      "full_name": "Boss Capture"
    },
    "decided_at": "2026-12-14T13:19:47.233237+00:00",
    "decision_reason": "Agreed",
    "self_approved": false,
    "executed_at": "2026-12-14T13:19:47.233237+00:00",
    "you_can_approve": false,
    "you_can_reject": false
  },
  "error": null,
  "request_id": "e0d84c0bf1b440c4863fa47015089763"
}
```

### Alert queue

Before the engine has raised anything:

Response **200** (capture 03):

```json
{
  "success": true,
  "data": {
    "items": [],
    "total": 0,
    "limit": 50,
    "offset": 0,
    "counts": {
      "open": 0,
      "overdue": 0
    }
  },
  "error": null,
  "request_id": "e3df27026f974867bc1b036487762118"
}
```

With alerts:

`GET /api/v1/admin/aml/alerts`

Response **200** (capture 06 trimmed: 2 entries of each `references`):

```json
{
  "success": true,
  "data": {
    "items": [
      {
        "id": "3218beff-4095-469b-ac82-903f9e51a605",
        "rule_code": "R12",
        "rule_name": "New account sending a lot",
        "user": {
          "id": "c5ca523a-8eb6-4733-bc6c-9091d73b2b10",
          "full_name": "Capture Passthrough"
        },
        "severity": "low",
        "status": "new",
        "shadow": true,
        "context": {
          "money_out": "550000.00",
          "references": [
            "TPCAP8a52bbc243c1"
          ],
          "account_age_days": 5
        },
        "assigned_to": null,
        "due_at": "2026-12-21T13:19:47.398659+00:00",
        "overdue": false,
        "created_at": "2026-12-14T13:19:47.398659+00:00",
        "closed_at": null,
        "closed_by": null,
        "closing_note": null
      },
      {
        "id": "49e1ac6d-4859-49cc-b5c7-bc7032079629",
        "rule_code": "R04",
        "rule_name": "Money in and straight out again",
        "user": {
          "id": "c5ca523a-8eb6-4733-bc6c-9091d73b2b10",
          "full_name": "Capture Passthrough"
        },
        "severity": "high",
        "status": "new",
        "shadow": true,
        "context": {
          "times": 3,
          "received": [
            "600000.00",
            "600000.00",
            "600000.00"
          ],
          "passed_on": "1650000.00",
          "references": [
            "TPCAP335cc699a7ab",
            "TPCAP06c7b4cf59cd"
          ],
          "would_hold": true
        },
        "assigned_to": null,
        "due_at": "2026-12-15T13:19:47.398659+00:00",
        "overdue": false,
        "created_at": "2026-12-14T13:19:47.398659+00:00",
        "closed_at": null,
        "closed_by": null,
        "closing_note": null
      },
      {
        "id": "e94d4569-03ef-45b8-95b2-e0e60ff9be8c",
        "rule_code": "R01",
        "rule_name": "Many transfers in a short time",
        "user": {
          "id": "f83df923-522b-436b-b0f7-e5d0efc03dc4",
          "full_name": "Capture Busy"
        },
        "severity": "medium",
        "status": "new",
        "shadow": true,
        "context": {
          "last_hour": 10,
          "references": [
            "TPCAPfd5f0759f292",
            "TPCAPb1b2f13c861b"
          ],
          "last_24_hours": 10,
          "total_24_hours": "15000.00"
        },
        "assigned_to": null,
        "due_at": "2026-12-17T13:19:47.398659+00:00",
        "overdue": false,
        "created_at": "2026-12-14T13:19:47.398659+00:00",
        "closed_at": null,
        "closed_by": null,
        "closing_note": null
      }
    ],
    "total": 3,
    "limit": 50,
    "offset": 0,
    "counts": {
      "open": 0,
      "overdue": 0
    }
  },
  "error": null,
  "request_id": "564174bc7dfc4f609b754df39eea0fcf"
}
```

Filters combine, for example `GET /api/v1/admin/aml/alerts?severity=high&status=open&shadow=true`

### One alert

`GET /api/v1/admin/aml/alerts/49e1ac6d-4859-49cc-b5c7-bc7032079629`

Response **200** (capture 10 trimmed: 2 of 6 `references` and 2 of 6 `recent_transactions`):

```json
{
  "success": true,
  "data": {
    "id": "49e1ac6d-4859-49cc-b5c7-bc7032079629",
    "rule_code": "R04",
    "rule_name": "Money in and straight out again",
    "user": {
      "id": "c5ca523a-8eb6-4733-bc6c-9091d73b2b10",
      "full_name": "Capture Passthrough"
    },
    "severity": "high",
    "status": "new",
    "shadow": true,
    "context": {
      "times": 3,
      "received": [
        "600000.00",
        "600000.00",
        "600000.00"
      ],
      "passed_on": "1650000.00",
      "references": [
        "TPCAP335cc699a7ab",
        "TPCAP06c7b4cf59cd"
      ],
      "would_hold": true
    },
    "assigned_to": null,
    "due_at": "2026-12-15T13:19:47.398659+00:00",
    "overdue": false,
    "created_at": "2026-12-14T13:19:47.398659+00:00",
    "closed_at": null,
    "closed_by": null,
    "closing_note": null,
    "customer": {
      "id": "c5ca523a-8eb6-4733-bc6c-9091d73b2b10",
      "full_name": "Capture Passthrough",
      "phone_masked": "804 *** 9674",
      "kyc_level": 3,
      "bvn_verified": false,
      "access_state": "active",
      "joined_at": "2026-12-08T13:19:47.285409+00:00",
      "wallet_balance": "250000.00"
    },
    "recent_transactions": [
      {
        "reference": "TPCAP8a52bbc243c1",
        "type": "bank_transfer",
        "status": "success",
        "amount": "550000.00",
        "created_at": "2026-12-14T12:09:47.325237+00:00"
      },
      {
        "reference": "TPCAP90c11a9909b7",
        "type": "wallet_funding",
        "status": "success",
        "amount": "600000.00",
        "created_at": "2026-12-14T11:49:47.323251+00:00"
      }
    ],
    "other_alerts": [
      {
        "id": "3218beff-4095-469b-ac82-903f9e51a605",
        "rule_code": "R12",
        "rule_name": "New account sending a lot",
        "severity": "low",
        "status": "new",
        "shadow": true,
        "created_at": "2026-12-14T13:19:47.398659+00:00"
      }
    ]
  },
  "error": null,
  "request_id": "bfd6088866254100b51310b318a4bc84"
}
```

`customer.wallet_balance` and every amount are strings with 2 decimals.
`recent_transactions` holds at most 20, `other_alerts` at most 20.

### Working an alert

Both calls need a fresh step-up (see Errors). `assigned_to: null` unassigns; leave a field
out to keep it. The PATCH answer is the alert without `customer`, `recent_transactions` and
`other_alerts`: refetch the detail if you need them.

`PATCH /api/v1/admin/aml/alerts/49e1ac6d-4859-49cc-b5c7-bc7032079629`

Request:

```json
{
  "status": "in_review",
  "assigned_to": "4a3e8800-1cba-470b-a398-1df121bde692"
}
```

Response **200** (capture 12 trimmed: 2 of 6 `references`):

```json
{
  "success": true,
  "data": {
    "id": "49e1ac6d-4859-49cc-b5c7-bc7032079629",
    "rule_code": "R04",
    "rule_name": "Money in and straight out again",
    "user": {
      "id": "c5ca523a-8eb6-4733-bc6c-9091d73b2b10",
      "full_name": "Capture Passthrough"
    },
    "severity": "high",
    "status": "in_review",
    "shadow": true,
    "context": {
      "times": 3,
      "received": [
        "600000.00",
        "600000.00",
        "600000.00"
      ],
      "passed_on": "1650000.00",
      "references": [
        "TPCAP335cc699a7ab",
        "TPCAP06c7b4cf59cd"
      ],
      "would_hold": true
    },
    "assigned_to": "4a3e8800-1cba-470b-a398-1df121bde692",
    "due_at": "2026-12-15T13:19:47.398659+00:00",
    "overdue": false,
    "created_at": "2026-12-14T13:19:47.398659+00:00",
    "closed_at": null,
    "closed_by": null,
    "closing_note": null
  },
  "error": null,
  "request_id": "13c77f4c82b6469c99b7fcc2084b526b"
}
```

Closing:

`PATCH /api/v1/admin/aml/alerts/3218beff-4095-469b-ac82-903f9e51a605`

Request:

```json
{
  "status": "closed_false_positive",
  "closing_note": "Checked with the customer"
}
```

Response **200** (capture 18):

```json
{
  "success": true,
  "data": {
    "id": "3218beff-4095-469b-ac82-903f9e51a605",
    "rule_code": "R12",
    "rule_name": "New account sending a lot",
    "user": {
      "id": "c5ca523a-8eb6-4733-bc6c-9091d73b2b10",
      "full_name": "Capture Passthrough"
    },
    "severity": "low",
    "status": "closed_false_positive",
    "shadow": true,
    "context": {
      "money_out": "550000.00",
      "references": [
        "TPCAP8a52bbc243c1"
      ],
      "account_age_days": 5
    },
    "assigned_to": null,
    "due_at": "2026-12-21T13:19:47.398659+00:00",
    "overdue": false,
    "created_at": "2026-12-14T13:19:47.398659+00:00",
    "closed_at": "2026-12-14T13:19:47.566592+00:00",
    "closed_by": "4a3e8800-1cba-470b-a398-1df121bde692",
    "closing_note": "Checked with the customer"
  },
  "error": null,
  "request_id": "3db3be9c2e0244609dcdb2ce11f9a0bd"
}
```

### Customer timeline

The existing user timeline now includes `kind: "aml_alert"` items, **only** for admins with
`aml.work`. Support and finance get the same route without them.

`GET /api/v1/admin/users/c5ca523a-8eb6-4733-bc6c-9091d73b2b10/timeline?limit=6`

Response **200** (capture 20 trimmed: `items` shows 3 of 6):

```json
{
  "success": true,
  "data": {
    "user_id": "c5ca523a-8eb6-4733-bc6c-9091d73b2b10",
    "items": [
      {
        "at": "2026-12-14T13:19:47.398659+00:00",
        "kind": "aml_alert",
        "id": "3218beff-4095-469b-ac82-903f9e51a605",
        "rule_code": "R12",
        "severity": "low",
        "status": "closed_false_positive",
        "shadow": true
      },
      {
        "at": "2026-12-14T13:19:47.398659+00:00",
        "kind": "aml_alert",
        "id": "49e1ac6d-4859-49cc-b5c7-bc7032079629",
        "rule_code": "R04",
        "severity": "high",
        "status": "in_review",
        "shadow": true
      },
      {
        "at": "2026-12-14T12:09:47.325237+00:00",
        "kind": "transaction",
        "reference": "TPCAP8a52bbc243c1",
        "type": "bank_transfer",
        "status": "success",
        "amount": "550000.00"
      }
    ]
  },
  "error": null,
  "request_id": "637602c7fe0b4f858e6b36c52f4b256b"
}
```

### Changing a threshold

Send only what changes; unnamed thresholds keep their values. The approval's `summary` shows
the full new state, so render that for the approver.

`PUT /api/v1/admin/aml/rules/R01`

Request:

```json
{
  "params": {
    "per_hour": 8
  },
  "reason": "Catch bursts earlier"
}
```

Response **202** (capture 21):

```json
{
  "success": true,
  "data": {
    "approval_required": true,
    "approval": {
      "id": "19e1ca33-d000-4a54-b43f-f360cc8f386b",
      "action_type": "aml.rule.update",
      "summary": {
        "rule": "R01",
        "enabled": true,
        "severity": "medium",
        "action": "alert",
        "params": {
          "per_day": 30,
          "per_hour": 8
        }
      },
      "redacted": false,
      "status": "pending",
      "reason": "Catch bursts earlier",
      "requested_by": {
        "id": "4a3e8800-1cba-470b-a398-1df121bde692",
        "email": "compliance@alerts.example.com",
        "full_name": "Compliance Capture"
      },
      "requested_at": "2026-12-14T13:19:47.652981+00:00",
      "expires_at": "2026-12-15T13:19:47.652981+00:00",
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
  "request_id": "a5089403bd664430ac58140081f0f984"
}
```

`POST /api/v1/admin/approvals/19e1ca33-d000-4a54-b43f-f360cc8f386b/approve`

Request:

```json
{}
```

Response **200** (capture 28):

```json
{
  "success": true,
  "data": {
    "id": "19e1ca33-d000-4a54-b43f-f360cc8f386b",
    "action_type": "aml.rule.update",
    "summary": {
      "rule": "R01",
      "enabled": true,
      "severity": "medium",
      "action": "alert",
      "params": {
        "per_day": 30,
        "per_hour": 8
      }
    },
    "redacted": false,
    "status": "executed",
    "reason": "Catch bursts earlier",
    "requested_by": {
      "id": "4a3e8800-1cba-470b-a398-1df121bde692",
      "email": "compliance@alerts.example.com",
      "full_name": "Compliance Capture"
    },
    "requested_at": "2026-12-14T13:19:47.652981+00:00",
    "expires_at": "2026-12-15T13:19:47.652981+00:00",
    "decided_by": {
      "id": "14e92952-c97b-4644-81d6-a8ad1c41056d",
      "email": "boss@alerts.example.com",
      "full_name": "Boss Capture"
    },
    "decided_at": "2026-12-14T13:19:47.712261+00:00",
    "decision_reason": null,
    "self_approved": false,
    "executed_at": "2026-12-14T13:19:47.712261+00:00",
    "you_can_approve": false,
    "you_can_reject": false
  },
  "error": null,
  "request_id": "d1b7484ad0174fddbdb839886490eb95"
}
```

### `context` by rule

`context` is the evidence and its keys depend on `rule_code`. Money values are strings.
`references` are transaction references (at most 20), link each to the transaction screen.

| Rule | Keys | Seen live |
|---|---|---|
| R01 | `last_hour`, `last_24_hours`, `total_24_hours`, `references` | yes |
| R02 | `days` (dates), `daily_limit`, `totals` (one per day) | no, from code |
| R03 | `count`, `per_transfer_limit`, `total`, `references` | no, from code |
| R04 | `times`, `received` (amounts), `passed_on`, `references`, `would_hold` | yes |
| R05 | `new_recipients`, `references` | no, from code |
| R06 | `quiet_days`, `money_in`, `money_out`, `references` | no, from code |
| R07 | `amount`, `direction` (`in` or `out`), `first_time_recipient`, `would_hold`, `references` | no, from code |
| R08 | `pin_lockouts`, `failed_face_checks` | no, from code |
| R09 | `shared` (`device` or `ip`), `accounts`, `user_ids` (at most 20) | no, from code |
| R10 | `different_names`, `total`, `references` | no, from code |
| R11 | `senders`, `references` | no, from code |
| R12 | `account_age_days`, `money_out`, `references` | yes |
| R14 | `check` (`missing_facts`, `engine_gap`, `freeze_mismatch`) with `count` or `minutes_since_last_full_run`. `user` is `null`. | no, from code |
| R15 | `signals` (`new_device`, `protection_changed`), `money_out`, `references` | no, from code |

A payment the gate paused (R04 or R07) has a different `context`: the finding plus `rail`,
`amount` and `held_before_send: true`, and for R07 no `references` (from code, not captured).

### Errors the console must handle

| Status | `code` | `message` (exact) | `details` | When (capture) |
|---|---|---|---|---|
| 403 | `ADMIN_FORBIDDEN` | Your role does not allow this action | `{"permission": "aml.work"}` | Support or finance opens any AML screen (02) |
| 400 | `INVALID_FILTER` | Invalid status | `{"field": "status"}` | A filter value that does not exist (08) |
| 404 | `ALERT_NOT_FOUND` | Alert not found | `null` | Unknown alert id (also a malformed id) (11) |
| 422 | `REASON_REQUIRED` | Say why in at least 3 characters to close an alert. | `null` | Closing without a note of 3+ characters (13) |
| 422 | `NOTE_ONLY_ON_CLOSE` | A closing note is only saved when the alert is closed. | `null` | Sending `closing_note` without a closing status (14) |
| 409 | `ALERT_UNCHANGED` | Nothing to change. | `null` | The PATCH would change nothing (15) |
| 422 | `ASSIGNEE_INVALID` | That person cannot work on alerts. | `null` | Assignee is not an active admin with `aml.work` (16) |
| 422 | `VALIDATION_ERROR` | Validation failed | a list of field errors (see capture) | Setting `escalated` by hand (17) |
| 409 | `ALERT_CLOSED` | This alert is already closed. | `null` | Editing a closed (or escalated) alert (19) |
| 409 | `APPROVAL_ALREADY_PENDING` | The same request is already waiting for approval. | `null` | The same rule change is already pending (22) |
| 403 | `ADMIN_FORBIDDEN` | Your role does not allow this action | `{"permission": "aml.rules.approve"}` | Compliance approving (needs super admin) (23) |
| 422 | `RULE_INVALID` | Those rule settings are not valid. | `{"fields": ["per_hour"]}` | A threshold out of range or unknown (24) |
| 422 | `RULE_ACTION_NOT_SUPPORTED` | This rule can only raise alerts. It cannot pause payments. | `null` | `action: hold` on a rule that cannot hold (25) |
| 409 | `RULE_UNCHANGED` | Those are already the current values. | `null` | Nothing differs from the current rule (26) |
| 404 | `RULE_NOT_FOUND` | That rule does not exist. | `null` | Unknown rule code (27) |

Also, not captured in this run: `PATCH` without a recent second factor returns 403
`STEP_UP_REQUIRED`, "Confirm with your authenticator code to continue", with
`details.max_age_seconds` 300 (from `app/api/deps.py`; the flow is in the security guide).

### Field traps

- **`counts` ignores shadow alerts.** It counts live open alerts only, whatever the filters.
  During a shadow run the list has rows while `counts.open` is 0 (capture 06). Show
  `total` for the list you asked for, and `counts` only as the live work badge.
- **`overdue` is never true for a shadow alert**, and `overdue=true` returns live ones only.
- `user` is `null` for R14 system alerts, and `customer` is then `null` in the detail with
  empty `recent_transactions` and `other_alerts`.
- `rule_name` falls back to the code if a rule has no name.
- `phone_masked` is the only phone ever returned. There is no BVN, NIN, email or account
  number anywhere here.
- `assigned_to` and `closed_by` are admin ids, not names.
- `engine_mode` is on `GET /aml/rules`, not on the alerts list.
- `last_full_run_at` is `null` when the engine is off or has not finished a run.

### UX instructions for the console

- Show the engine mode on the alerts screen. In `off`, say that no monitoring is running.
  In `shadow`, label the queue "Practice run: nothing is paused" and badge each shadow row.
- Sort and highlight by `severity` and `due_at`; show `overdue` clearly.
- Closing needs a written reason; keep the submit button off until it has 3 characters.
- Before a rule change or a switch to `live`, say that a second admin must approve it, and
  that `live` lets R04 and R07 pause customers' payments.
- Poll the queue about once a minute while it is open; the engine adds rows every 5 minutes.

### Opening a case from an alert (added with Task 8)

`POST /api/v1/admin/aml/alerts/{id}/to-case`, `aml.work`, CSRF header. Body: optional
`priority` (`low, medium, high`; default from the alert's severity) and `note` (3+ characters).
It opens a new case for the alert's customer with this alert linked, marks the alert
`escalated` (final: it can no longer be edited) and answers with the full case, as
`GET /admin/aml/cases/{id}` does. To add an alert to an **existing** case use the case's
links route (section 2).

Captured 2026-12-14 on the local app with `capture_aml_to_case.py`. The engine mode row and
the customer's transactions were written straight to the scratch database and the engine was
run in the script's process.

`POST /api/v1/admin/aml/alerts/c0203d88-482f-4e31-bbd5-38581ad0cf67/to-case`

Request:

```json
{
  "note": "Money is passed straight on"
}
```

Response **201** (capture to-case/02):

```json
{
  "success": true,
  "data": {
    "id": "1e01b060-ab5b-44c2-991f-fd01f4d6e98e",
    "case_number": "AML-2026-0001",
    "user_id": "a81cc430-ca1c-4797-87b9-e9b6794937e7",
    "status": "open",
    "priority": "high",
    "source": "alert",
    "assigned_to": "46e506a0-3e7a-497b-95ce-b281b17f42db",
    "opened_by": "46e506a0-3e7a-497b-95ce-b281b17f42db",
    "sla_due_at": "2026-12-15T13:34:41.144004+00:00",
    "decision": null,
    "decided_at": null,
    "suspicion_formed_at": null,
    "str_due_at": null,
    "str_reference": null,
    "str_filed_at": null,
    "created_at": "2026-12-14T13:34:41.144004+00:00",
    "updated_at": "2026-12-14T13:34:41.144004+00:00",
    "closed_at": null,
    "decision_reason": null,
    "decided_by": null,
    "decision_approval_id": null,
    "retain_until": null,
    "customer": {
      "id": "a81cc430-ca1c-4797-87b9-e9b6794937e7",
      "full_name": "Capture Passthrough",
      "kyc_level": "tier_3",
      "access_state": "active",
      "aml_risk_rating": "low"
    },
    "links": [
      {
        "id": "2eee2796-e6c0-4d90-8442-ef1a02a17845",
        "link_type": "alert",
        "target_id": "c0203d88-482f-4e31-bbd5-38581ad0cf67",
        "added_by": "46e506a0-3e7a-497b-95ce-b281b17f42db",
        "created_at": "2026-12-14T13:34:41.151920+00:00"
      }
    ],
    "notes": [
      {
        "id": "aff194c0-5c63-4b4a-b0ed-c03d559c51d5",
        "author_id": "46e506a0-3e7a-497b-95ce-b281b17f42db",
        "body": "Money is passed straight on",
        "created_at": "2026-12-14T13:34:41.154669+00:00"
      }
    ],
    "attachments": [],
    "events": [
      {
        "kind": "opened",
        "actor_id": "46e506a0-3e7a-497b-95ce-b281b17f42db",
        "detail": {
          "source": "alert",
          "priority": "high"
        },
        "created_at": "2026-12-14T13:34:41.149542+00:00"
      },
      {
        "kind": "linked",
        "actor_id": "46e506a0-3e7a-497b-95ce-b281b17f42db",
        "detail": {
          "link_type": "alert",
          "target_id": "c0203d88-482f-4e31-bbd5-38581ad0cf67"
        },
        "created_at": "2026-12-14T13:34:41.154640+00:00"
      },
      {
        "kind": "note",
        "actor_id": "46e506a0-3e7a-497b-95ce-b281b17f42db",
        "detail": {
          "note_id": "aff194c0-5c63-4b4a-b0ed-c03d559c51d5"
        },
        "created_at": "2026-12-14T13:34:41.157319+00:00"
      }
    ]
  },
  "error": null,
  "request_id": "745059a5a41f4ac087dd6ba265b89876"
}
```

With this release the alert detail also has `case_id` (the case holding this alert, or
`null`), `cases` (the customer's cases, newest first, at most 20) and
`customer.aml_risk_rating` (`low, medium, high`):

`GET /api/v1/admin/aml/alerts/c0203d88-482f-4e31-bbd5-38581ad0cf67`

Response **200** (capture to-case/04, trimmed: 2 `references`, 1 of 6 `recent_transactions`):

```json
{
  "success": true,
  "data": {
    "id": "c0203d88-482f-4e31-bbd5-38581ad0cf67",
    "rule_code": "R04",
    "rule_name": "Money in and straight out again",
    "user": {
      "id": "a81cc430-ca1c-4797-87b9-e9b6794937e7",
      "full_name": "Capture Passthrough"
    },
    "severity": "high",
    "status": "escalated",
    "shadow": true,
    "context": {
      "times": 3,
      "received": [
        "600000.00",
        "600000.00",
        "600000.00"
      ],
      "passed_on": "1650000.00",
      "references": [
        "TPCAPa098d5758155",
        "TPCAP0b4379faabbf"
      ],
      "would_hold": true
    },
    "assigned_to": null,
    "due_at": "2026-12-15T13:34:41.055142+00:00",
    "overdue": false,
    "created_at": "2026-12-14T13:34:41.055142+00:00",
    "closed_at": null,
    "closed_by": null,
    "closing_note": null,
    "case_id": "1e01b060-ab5b-44c2-991f-fd01f4d6e98e",
    "customer": {
      "id": "a81cc430-ca1c-4797-87b9-e9b6794937e7",
      "full_name": "Capture Passthrough",
      "phone_masked": "805 *** 9265",
      "kyc_level": 3,
      "bvn_verified": false,
      "access_state": "active",
      "aml_risk_rating": "low",
      "joined_at": "2026-12-08T13:34:41.016997+00:00",
      "wallet_balance": "250000.00"
    },
    "cases": [
      {
        "id": "1e01b060-ab5b-44c2-991f-fd01f4d6e98e",
        "case_number": "AML-2026-0001",
        "user_id": "a81cc430-ca1c-4797-87b9-e9b6794937e7",
        "status": "open",
        "priority": "high",
        "source": "alert",
        "assigned_to": "46e506a0-3e7a-497b-95ce-b281b17f42db",
        "opened_by": "46e506a0-3e7a-497b-95ce-b281b17f42db",
        "sla_due_at": "2026-12-15T13:34:41.144004+00:00",
        "decision": null,
        "decided_at": null,
        "suspicion_formed_at": null,
        "str_due_at": null,
        "str_reference": null,
        "str_filed_at": null,
        "created_at": "2026-12-14T13:34:41.144004+00:00",
        "updated_at": "2026-12-14T13:34:41.144004+00:00",
        "closed_at": null
      }
    ],
    "recent_transactions": [
      {
        "reference": "TPCAP7e299e6d1cd6",
        "type": "bank_transfer",
        "status": "success",
        "amount": "550000.00",
        "created_at": "2026-12-14T12:24:41.053083+00:00"
      }
    ],
    "other_alerts": [
      {
        "id": "9c9830a0-4154-4b3b-933b-2ae95fdb0ba6",
        "rule_code": "R12",
        "rule_name": "New account sending a lot",
        "severity": "low",
        "status": "new",
        "shadow": true,
        "created_at": "2026-12-14T13:34:41.055142+00:00"
      }
    ]
  },
  "error": null,
  "request_id": "5fbeb37c84f7471e8d9baa1cb7fa205d"
}
```

| Status | `code` | `message` (exact) | When (capture to-case/) |
|---|---|---|---|
| 403 | `ADMIN_FORBIDDEN` | Your role does not allow this action | Support or finance (01) |
| 409 | `ALERT_IN_OTHER_CASE` | That alert is already in another case. | The alert is already in a case (03) |
| 409 | `ALERT_CLOSED` | This alert is already closed. | The alert is closed (06) |
| 404 | `ALERT_NOT_FOUND` | Alert not found | Unknown alert (07) |

Not captured (from tests): 422 `ALERT_NO_CUSTOMER`, "That alert is not about a customer.",
for an R14 system alert. Hide the button when `user` is `null`, and when `status` is not
`new` or `in_review`; if `case_id` is set, link to that case instead.

### Verification: monitoring rules and alerts

| Behaviour | Verified live (local app) |
|---|---|
| Rules list, engine off and after a run | yes (01, 29) |
| Mode change by approval, `off` to `shadow` | yes (04, 05) |
| Mode `live` and a paused payment | **no**: covered by unit tests only |
| Queue, filters, empty queue | yes (03, 06, 07) |
| Alert detail, assign, close, errors | yes (10 to 19) |
| Timeline alert items | yes (20) |
| Rule change, approval and errors | yes (21 to 28) |
| `context` for R01, R04, R12 | yes (06, 10) |
| `context` for the other rules | **no**: from code |
| `STEP_UP_REQUIRED` on PATCH | **no**: from code |
| Celery beat running the engine every 5 minutes | **no**: the engine was called directly |
| Open a case from an alert, new detail fields and errors | yes (to-case/01 to 07) |
| `ALERT_NO_CUSTOMER` | **no**: from tests |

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
- **`alert_id`** points at an AML alert (rule R13): open it with `GET /admin/aml/alerts/{id}`
  (see Monitoring rules and alerts above).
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

## 3. STR package, CTR export and monthly summary (Task 11)

Captures: `docs/fe-integration-captures/aml-admin-local/reports/01..15`
(`capture_aml_reports.py`, local app, 2026-12-11).

Some steps are **not HTTP calls**, and are labelled:
- the customer's placeholder BVN and address, the linked alert and the four transactions were
  inserted into the database. No money moved, and no provider was called.
- the HTML export (05) is saved as its status, headers and first 400 characters.

Phone numbers, emails and the BVN in the captures are generated placeholders.

### 3.1 What it is, in the console's terms

- **STR package**: everything compliance needs to file a Suspicious Transaction Report on
  goAML for one case: the customer, 180 days of transactions, alerts, holds, access changes,
  notes and the case timeline. The JSON is for the screen. `?format=html` is a printable page
  to save as PDF. We do **not** file anything; the officer files on goAML, then types the
  goAML reference back in.
- **CTR export**: every successful transaction of **NGN 5,000,000.00 or more** in a date range
  (at most 92 days, at most 5,000 rows).
- **Monthly summary**: the management report for one month. It covers:
  - alerts by rule and status (the yearly tuning report reads this);
  - screening outcomes;
  - cases and their ageing;
  - holds, restrictions and approvals, with every **break-glass use** listed;
  - the admin access review.

Every export and view is an audit row (`case.str_export`, `aml.ctr_export`,
`aml.summary_view`). Recording the goAML reference is `case.str_filed`.

### 3.2 Endpoints (cookie session; all need `aml.export`)

| Method and path | Body or query | Answer | Capture |
|---|---|---|---|
| `GET /admin/aml/cases/{id}/str-export` | `?format=json` (default) or `html` | 200 package, or an HTML page; **fresh second factor** | 04, 05 |
| `POST /admin/aml/cases/{id}/str-filed` | `{"str_reference": "..."}`, CSRF | 200 case summary; **fresh second factor** | 09 |
| `GET /admin/aml/reports/ctr?from=YYYY-MM-DD&to=YYYY-MM-DD` | | 200 rows | 11 |
| `GET /admin/aml/reports/summary?month=YYYY-MM` | | 200 report | 13 |

**STR package** (04), `data` verbatim, with the transactions list cut to the linked row:

```json
{
  "format": "timpbills-str-package/1",
  "generated_at": "2026-12-11T13:30:23.243546+00:00",
  "reporting_entity": {"name": "Timpbills", "registration_number": null,
                       "compliance_officer": null, "partner_bank": null},
  "case": {"id": "fb5fb34d-6532-4ee1-9a3a-f74d8c48dc22", "case_number": "AML-2026-0001",
           "status": "open", "source": "alert", "priority": "high",
           "opened_at": "2026-12-11T13:30:23.165049+00:00", "decision": null,
           "decision_reason": null, "decided_at": null, "suspicion_formed_at": null,
           "str_due_at": null, "str_reference": null, "str_filed_at": null},
  "subject": {"user_id": "518a8517-5d95-4f02-ac3f-60e0a15dd3d8", "full_name": "Ada Placeholder",
              "bvn": "*******0000", "kyc_tier": "tier_2", "date_of_birth": null,
              "address": "1 Placeholder Street, Lagos", "phone": "+2348018110057",
              "email": "ee367050@capture.example.com", "access_state": "active",
              "aml_risk_rating": "low",
              "account_opened_at": "2026-12-11T13:30:23.117731+00:00", "pii": "full"},
  "narrative": [{"at": "2026-12-11T13:30:23.177026+00:00",
                 "author_id": "f6de03f1-ccf0-4e2e-af3b-0d3c3f9d2790",
                 "text": "Large amounts pass straight through to new accounts."}],
  "transactions": [{"date": "2026-12-01T12:00:00+00:00", "reference": "CAP14424FDBAF",
                    "type": "p2p_sent", "status": "success", "amount": "7250000.00",
                    "currency": "NGN", "direction": null, "counterparty_name": null,
                    "counterparty_account": null, "linked_to_case": true}],
  "alerts": [{"id": "f74cf71b-f2bb-470d-8ea3-82138d80be89", "rule_code": "R13",
              "severity": "high", "status": "escalated",
              "created_at": "2026-12-11T13:30:23.150951+00:00",
              "context": {"source": "capture placeholder"}}],
  "actions": {"holds": [], "payment_reviews": [], "access_changes": []},
  "timeline": [{"kind": "opened", "actor_id": "f6de03f1-ccf0-4e2e-af3b-0d3c3f9d2790",
                "at": "2026-12-11T13:30:23.171130+00:00",
                "detail": {"source": "alert", "priority": "high"}}]
}
```

The full body, with all 4 transactions and 4 timeline rows, is in capture 04.

**HTML** (05) has these headers, verbatim:
- `content-type: text/html; charset=utf-8`
- `cache-control: no-store`
- `x-content-type-options: nosniff`
- `content-security-policy: default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'`

Open it in a new tab with the session cookie, or fetch it and show it in a sandboxed iframe.
**It cannot be framed by the console** (`frame-ancestors 'none'`), so use a new tab and the
browser's print to PDF.

**CTR** (11), `data` verbatim:

```json
{"from": "2026-12-01", "to": "2026-12-02", "threshold": "5000000.00",
 "items": [{"date": "2026-12-01T10:00:00+00:00", "reference": "CAP42715F4154",
            "type": "p2p_sent", "amount": "5000000.00", "currency": "NGN", "direction": null,
            "user_id": "518a8517-5d95-4f02-ac3f-60e0a15dd3d8", "customer_name": "Ada Placeholder",
            "counterparty_name": null, "counterparty_account": null},
           {"date": "2026-12-01T12:00:00+00:00", "reference": "CAP14424FDBAF",
            "type": "p2p_sent", "amount": "7250000.00", "currency": "NGN", "direction": null,
            "user_id": "518a8517-5d95-4f02-ac3f-60e0a15dd3d8", "customer_name": "Ada Placeholder",
            "counterparty_name": null, "counterparty_account": null}],
 "truncated": false}
```

That range also held NGN 4,999,999.99 (left out: under the threshold) and a failed
NGN 9,000,000.00 (left out: not successful). Exactly NGN 5,000,000.00 is included.

**Summary** (13), `data` verbatim:

```json
{"month": "2026-12",
 "period": {"from": "2026-12-01T00:00:00+00:00", "to": "2027-01-01T00:00:00+00:00",
            "as_of": "2026-12-11T13:30:23.332175+00:00"},
 "alerts": {"total": 1, "by_rule_and_status": {"R13": {"escalated": 1}}, "shadow": 0,
            "sla_breaches": 0},
 "screening": {"total": 0, "by_outcome": {}, "matches_by_resolution": {}},
 "cases": {"opened": 1, "closed": 0, "closed_by_decision": {}, "open_at_period_end": 1,
           "ageing": {"0_7_days": 1, "8_30_days": 0, "over_30_days": 0}, "sla_breaches": 0,
           "str_filed": 1},
 "holds": {"total": 0, "by_source_and_status": {}},
 "restrictions": {"total": 0, "by_state_and_reason": {}},
 "approvals": {"total": 0, "by_action_and_status": {}, "break_glass_uses": []},
 "admin_access_review": [
   {"email": "compliance@reports.example.com", "role": "compliance", "is_active": true,
    "last_login_at": "2026-12-11T13:30:22.949987+00:00"},
   {"email": "support@reports.example.com", "role": "support", "is_active": true,
    "last_login_at": "2026-12-11T13:30:23.077109+00:00"}]}
```

`break_glass_uses` items, which are not live (unit test `test_summary_lists_break_glass_uses`),
are `{id, action_type, requested_by, decided_by, reason, decision_reason, decided_at}`, with
admin emails in `requested_by` and `decided_by`.

### 3.3 Errors (exact strings from the captures)

| Status | `code` | `message` | When (capture) |
|---|---|---|---|
| 403 | `ADMIN_FORBIDDEN` | `Your role does not allow this action` (`details.permission`: `aml.export`) | support or finance on any report route (03, 15) |
| 409 | `SUSPICION_NOT_FORMED` | `Record when suspicion formed before recording the STR.` | recording a goAML reference before the STR clock was started (06) |
| 422 | `STR_REFERENCE_INVALID` | `Enter the reference you got when filing.` | under 3 or over 64 characters, or anything but letters, digits, space and `. / _ -` (08) |
| 409 | `STR_ALREADY_FILED` | `This case already has a filed STR.` (`details.str_reference`) | recording a second reference (10) |
| 400 | `INVALID_RANGE` | `The end date is before the start date.` | CTR with `to` before `from` (12) |
| 400 | `INVALID_MONTH` | `Use a month like 2026-12.` (`details.field`: `month`) | summary month not `YYYY-MM` (14) |

Not captured, from the code: the CTR range is at most 92 days (`INVALID_RANGE`, its own
message), and `CASE_NOT_FOUND` 404.

### 3.4 Field traps

- **`subject.pii` says how much you see.** With `users.view`, which compliance and super
  admins have, it is `"full"`: phone, email, date of birth and address. Without it, it is
  `"masked"`: phone and email are masked, `address` is the string `"on file"` and
  `date_of_birth` is null. Show a "masked" badge; do not treat `"on file"` as an address.
- **The BVN is always masked** (`*******` plus the last 4). There is no route that shows it
  whole.
- **`reporting_entity` fields are null until set** in settings (`aml_reporting_entity_rc`,
  `aml_compliance_officer`, `anchor_partner_bank_name`). Show "Not set, add it in settings"
  instead of blank.
- **`direction` and the counterparty fields are null** for rows with no transaction facts
  (older rows and the captured placeholders).
- **`transactions` has every row of the last 180 days, not only the linked ones.**
  `linked_to_case: true` marks the case's evidence. Sort or filter by it.
- **`truncated: true`** on the CTR means the 5,000 row cap was hit. Ask for a shorter range.
- **The summary counts by when things happened.** It is built at `period.as_of`, so the
  current month is partial until it ends.

### 3.5 UX instructions for the console

- **Filing is outside the app.** Label the screen "Prepare STR". After the officer files on
  goAML, ask for the reference with one field and a confirm step. It can be entered **once
  only**, so show the reference back before submitting.
- **Recording the reference needs the STR clock started.** If `suspicion_formed_at` is null,
  show "Record when suspicion formed first", with a link to that action, instead of the
  reference form.
- **Exports and reference entry ask for a fresh second factor.** On 401 step-up, prompt and
  retry.
- **Show `str_due_at` next to the export button**, in red when overdue, with the filing
  deadline in words.
- **Every download is logged.** Say so near the export buttons: "Exports are recorded".
- Never put anything from these routes in a screen support or finance can open.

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
| STR package JSON and HTML (CSP, no-store), audited, support refused | Yes (local app) | reports/03..05 |
| STR reference needs suspicion, valid characters, once only | Yes (local app) | reports/06..10 |
| CTR boundary: 4,999,999.99 out, 5,000,000.00 in, failed out; inverted range refused | Yes (local app) | reports/11, 12 |
| Monthly summary; bad month refused; support refused | Yes (local app) | reports/13..15 |
| Summary break-glass list | Not live; unit tested | `test_summary_lists_break_glass_uses` |
| Masked subject without `users.view` | Not live (every role holding `aml.export` also holds `users.view`); unit tested | `test_str_export_masks_contact_details_without_full_pii` |
| Report transactions and alert | Inserted in the database for the capture; no money moved | |

