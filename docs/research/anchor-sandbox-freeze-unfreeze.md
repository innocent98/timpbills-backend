# Anchor sandbox: freeze and unfreeze (AML Task 5b, Step 0)

Sandbox `https://api.sandbox.getanchor.co/api/v1` only. The key was read into memory from the staging env file (sandbox app); its first 8 characters were checked to be absent from every capture. Account names REDACTED, NUBANs show the last 4 only.

This note collects three probe runs:
- the **new run (2026-12-09, AML 5b)**: captures in this repo at `docs/research/anchor-sandbox-captures/2026-12-09-aml-5b/01..11`, on probe account B `17961631169632-anc_acc`, which was left **unfrozen** (`frozen: false`, capture 11);
- two **earlier runs that this design also relies on**: phase 2 (`anchor-sandbox-captures/2026-12-02-phase2/13`) and phase 5 (`2026-12-08-phase5/35..39`).

The earlier capture folders live in the parent `timp/docs/research/anchor-sandbox-captures/`.

## Request and response shapes (real)

| Call | Request | Response |
|---|---|---|
| Freeze | `POST /accounts/{id}/freeze` `{"data":{"type":"DepositAccount","attributes":{"freezeReason":"FRAUD","freezeDescription":"..."}}}` | **200**. `data.attributes`: `frozen: true`, `freezeReason`, `freezeDescription`, `frozenBy: "CUSTOMER"` (even though we froze it), `status: "ACTIVE"` (the status does not change) (`02`) |
| Unfreeze | `POST /accounts/unfreeze` `{"data":{"id":"<account id>","type":"DepositAccount","attributes":{}}}`. The id goes in the body, **not** the path (`/accounts/{id}/unfreeze` is a 404, phase 6) | **200**. `frozen: false`; `freezeReason` and `freezeDescription` are gone (`05`) |
| Read state | `GET /accounts/{id}` | `data.attributes.frozen` (bool) and `freezeReason` (`04`, `07`) |

## Errors and edge cases (all `{"errors":[{"title":"Bad Request","status":"400","detail":...}]}`)

| Case | Status | `detail` | Capture | Our handling |
|---|---|---|---|---|
| Freeze an account that is already frozen | 400 | `Account is already frozen` | `03` | **Treat as success** (the account is frozen, which is what we want). The original reason is kept: the second call's `OTHER` did not replace `FRAUD` (`04`) |
| Unfreeze an account that is not frozen | 400 | `Account not frozen` | `06` | **Treat as success** |
| Unknown account id (freeze or unfreeze) | 400 | `Invalid Account Id.` | `08`, `09` | Real failure: alert, keep the local state |
| Reason outside the enum | 400 | `Invalid enum value: 'SUSPICIOUS_ACTIVITY' for the field: 'freezeReason'. The value must be one of: [FRAUD, BY_CUSTOMER, OTHER, NONE].` | `10` | Only `FRAUD` and `OTHER` are ever sent |

## Effects of a freeze (earlier runs)

| Effect | Fact | Source |
|---|---|---|
| Money in | A transfer to a frozen account fails with `ACCOUNT_FROZEN_DESTINATION`, and no money moves. **A freeze bounces inbound money** | phase 5 `35..39` |
| Money out | A transfer from a frozen account fails with `ACCOUNT_FROZEN` | phase 6 `55..57` |
| `OTHER` reason | Accepted (`freezeReason: "OTHER"`); account deletion already uses it with the description `account_closed` | phase 2 `13`, phase 6 `55` |

## Not observed (say so, do not guess)
- **`account.frozen` / `account.unfrozen` webhook payloads.** The event names are in Anchor's event list, but no payload has been captured. Like every other Anchor event we have seen, the handler must treat the body as a pointer: read the account id from `data.relationships.account.data.id` when present, then fetch `GET /accounts/{id}`. It must never trust a `frozen` value from the body.
- Freezing an account that is closed at Anchor (there is no close API).

## Decisions for 5b
1. Suspend freezes with `FRAUD` for `fraud_suspected` and `mule_activity`, and with `OTHER` for every other reason. Description: `aml_<reason_code>`, which never contains customer text.
2. Freeze and unfreeze are **idempotent on our side**: the two "already" 400s count as success.
3. A failure such as `Invalid Account Id.`, a 5xx or a timeout **never blocks the suspension**. The user stays suspended locally, and an alert is raised for ops.
4. Reconcile reads `GET /accounts/{id}` `frozen` and compares it with the local state.
