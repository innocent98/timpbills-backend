# SOP: Customer step-up, Night Shield and Large amount check (N18, 2026-12-10)

> Status: **PR open to `develop`, not merged** (branch `feature/customer-step-up`, stacked on 6b `feature/aml-transaction-holds` #145). Migration `202612200005` (off `202612200004`). Nothing in production was touched. Production and staging already carry `DOJAH_STEP_UP_WIDGET_ID` in their encrypted env (#121 staging, #136 production); this PR is the first code that reads it.

## What shipped
- **Two customer protections**, both off by default:
  - **Night Shield**: inside the Lagos night window, payments at or above the night amount need a face check.
  - **Large amount check**: payments at or above the amount need one, at any hour.
- **The face check** is Dojah liveness plus a 1:1 match to the photo on the customer's own BVN (the one bound at KYC). No OTP or PIN fallback.
- **12 h cool-off**: turning a protection off, raising its amount or narrowing the window needs the PIN token and takes effect 12 hours later. The customer gets a push and an email. Turning on or lowering is instant.
- **Lockout**: 5 failed checks in 15 minutes lock step-up for 30 minutes (423 `STEP_UP_LOCKED`), on the step-up endpoints and on the payment itself.
- **`security_events`** table, written on every protection change, every failed check and every lockout (for AML rules R08 and R15, Task 7).

## Why
Adebayo's decisions (2026-12-09): the face check is Dojah liveness + BVN photo match via a separate step-up widget, fails closed, no OTP fallback; weakening a protection waits 12 hours. This is the defence against someone who has the phone and the PIN.

## How
- **Gate integration (6b).** `CustomerStepUpPolicy` is the gate's built-in policy (`transaction_gate._builtin_policies`). It returns `StepUpNeed(methods, reason)`. The gate keeps its order: admin stored facts first, so **an admin hold always beats a passed check**.
- **One 428 contract**, matched to the app's `security_contract_json.dart`: `error.details = {step_up_id, methods: ["dojah_liveness"], reason, expires_in, expires_at}`. The 6b body's `step_up_token` key was renamed `step_up_id`.
- **Token rotation.** The 428's `step_up_id` is a challenge (10 min). A passed check replaces its hash with a NEW token (5 min, single use, bound to the payment fingerprint). The 428 id itself can never pay.
- **The judge** (`customer_step_up_service._judge`) passes only when all hold:
  - the reference is the one `/start` minted for this challenge (`step_up_grants.provider_reference`), compared in constant time; a foreign reference is refused **without calling Dojah**;
  - Dojah's result echoes that reference and is `Completed`;
  - `selfie.status` is true (liveness);
  - the widget, when Dojah names it, is `DOJAH_STEP_UP_WIDGET_ID` (not the KYC widget under the same app);
  - `government_data.status` is true (Dojah found the BVN record);
  - a finite `match_score` / `confidence_value` (0 to 100) is at least `DOJAH_FACE_MATCH_THRESHOLD`. **No score fails closed as 503, not counted** (provider or widget config trouble, not the customer's failure);
  - the BVN on the result has the same blind index as `users.bvn_bidx`.
- **Each Dojah reference is judged once** (`step_up_attempts.provider_reference` unique). A reference that is foreign or reused is recorded under a random placeholder, so it counts toward the lockout but can never block its real owner.
- **Not counted** toward the lockout: Dojah down or no score (503), a result still pending (409), and a double tap (the second complete for the same check answers 404).
- **The policy fails closed** (`fail_closed = True`): if the settings cannot be read the payment answers 503 `PAYMENTS_UNAVAILABLE`, never skips the check. Registered AML policies and rules still fail open (6b rule).
- **`verify_step_up_grant` removed** from the gate: nothing may verify a challenge without the Dojah judge and the token rotation.
- **`X-Step-Up-Token` on every rail** through one pure ASGI middleware (`StepUpTokenMiddleware`) and a context variable that the gate reads when the caller passes no token. Chosen over adding a header parameter to ~12 endpoints and 3 services: no rail can forget it, and Celery tasks never see a value.
- **Settings storage.** `user_security_settings` keeps the values in force plus one `pending_change` (JSON) and `pending_effective_at`. The policy computes the effective values without writing; `GET` and `PATCH` fold a due change into the row.
- **Rejected:** trusting the widget's own pass (never); Dojah's direct selfie API (would put raw selfies on our servers); returning the BVN to the app for the widget (not needed: the backend checks the matched BVN).

## What's involved
| Area | Files |
|---|---|
| Gate | `app/services/transaction_gate.py` (StepUpNeed, 428 details, `StepUpLockedRefusal`, TTLs, context fallback) |
| Services | `app/services/customer_security_settings.py`, `app/services/customer_step_up_service.py`, `app/services/step_up_lockout.py` |
| Dojah | `app/integrations/dojah/step_up.py` (parse, real client, dev fake, factory), `app/integrations/dojah/client.py` (`fetch_raw`) |
| HTTP | `app/api/v1/endpoints/security_settings.py`, `app/api/v1/endpoints/step_up.py`, `app/schemas/customer_security.py`, `app/api/v1/api.py` |
| Middleware | `app/middleware/step_up_token.py`, `app/core/step_up_context.py`, `app/main.py` |
| Models | `app/db/models/customer_security.py` (3 tables), `app/db/models/transaction_hold.py` (+`reason`, `provider_reference`) |
| Migration | `alembic/versions/202612200005_customer_step_up.py` |
| Config | `DOJAH_STEP_UP_WIDGET_ID` (optional; unset = every check fails closed with 503) |
| Notice | `protection_weakening_scheduled` event, copy and `templates/files/protection_weakening_scheduled.{txt,html}` |
| Docs | `docs/fe-integration-guide-customer-step-up.md`, captures in `docs/fe-integration-captures/customer-step-up/` |

No new admin routes, so the audit and permission tables are unchanged.

## Verification
- Fresh-context Opus review: no High. Fixed both Mediums (no score is 503 not counted; the customer policy fails closed) and all six Lows (old verify helper removed, merged pending window can never be empty, finite 0 to 100 scores only, double tap not counted, Dojah client built lazily so a missing key is 503, widget id and `government_data.status` checked).
- TDD: `tests/services/test_customer_step_up.py` (the 4 required tests: another person's face, a photo or replay, a result reused for a second payment, a result from another user's session; plus another person's BVN, threshold edge, no score, Dojah down, pending, expiry, lockout), `tests/services/test_customer_security_settings.py` (cool-off rules, window math, Lagos time, events, notice), `tests/api/test_customer_step_up_api.py` (P2P and bank 428 → start → complete → resend with the same key; 423 lockout; admin hold wins), `tests/core/test_step_up_context.py`, `tests/integrations/dojah/test_step_up_parse.py`. Plus the 6b gate, P2P send and bank send suites: 185 passed.
- `alembic heads` = 1; scratch Postgres upgrade, downgrade, upgrade clean; `alembic check` shows no drift on the new tables.
- 53 live captures against the local app (Dojah from the dev fake).

## Operate / roll back
- Turn the feature off for everyone: nothing to do; no customer has a settings row until they use the new screens.
- If the step-up widget misbehaves in production: unset `DOJAH_STEP_UP_WIDGET_ID`. Customers with a protection on then cannot pay above their amount (fails closed by design) until it is back; they can lower or turn it off (12 h).
- Roll back: revert the PR and `alembic downgrade 202612200004`. The downgrade drops every customer's settings (protections turn off) and the face check history.

## Follow-ups
- Confirm on staging that the Dojah step-up widget returns a numeric match score (the KYC widget returned null). If not, every check fails; Adebayo decides between configuring the widget and accepting Dojah's own pass.
- Device-based events (new device) and PIN lockouts go into `security_events` with Task 7 (R08, R15).
- Monthly count of Dojah step-up checks in the admin report (cost).
- Cards: Night Shield should cover card payments once cards exist.
