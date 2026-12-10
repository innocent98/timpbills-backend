# FE integration guide: Night Shield, Large amount check and the face check (N18)

Backend branch `feature/customer-step-up` (PR to `develop`). Every body below is copied from a **live capture against the running local app** (`docs/fe-integration-captures/customer-step-up/captures/NN-*.json`, script `capture_customer_step_up.py` in the same folder). Secrets are `<placeholders>`; identities are fake.

> **Not captured live: Dojah itself.** The local run uses the backend's dev fake for the Dojah result read (it answers by a marker in the test user's email). The real round trip (the app opening the Dojah step-up widget, then the backend reading the result from Dojah) needs the Dojah app and the staging sandbox widget, so it was **not run here**. The `/start` values `app_id`, `public_key` and `widget_id` below are local placeholders. Everything the app sends and receives from OUR backend is real.

## 1. What it is, in the app's terms
- **Night Shield:** inside the customer's night window (Lagos time, default 22:00 to 06:00), any payment **at or above** their night amount needs a face check.
- **Large amount check:** at any hour, a payment **at or above** their amount needs a face check.
- **The face check** is Dojah liveness plus a match to the photo on the customer's own verified BVN. There is no OTP or PIN fallback: if the check cannot run, the payment does not go.
- **Both off by default.** A customer who never turns them on never sees a 428. Current app builds are unaffected.
- It covers every money call: P2P, bank transfer, request pay, bills (airtime, data, electricity, cable, Showmax, education), gift cards, betting, ePIN.

## 2. Endpoints

| Method and path | Auth | Purpose |
|---|---|---|
| `GET /api/v1/account/security-settings` | Bearer | Read both protections and any pending change |
| `PATCH /api/v1/account/security-settings` | Bearer, plus `X-Pin-Token` **only when weakening** | Change only the fields you send |
| `POST /api/v1/step-up/{step_up_id}/start` | Bearer | Get the Dojah widget config and a reference for this check |
| `POST /api/v1/step-up/{step_up_id}/complete` | Bearer | Backend reads the result from Dojah; on pass returns the step-up token |
| any money call, resent | Bearer, `X-Pin-Token`, **same** `Idempotency-Key`, `X-Step-Up-Token` | The payment goes through |

### 2.1 GET settings ([01])
```json
{"success": true, "data": {"night_shield_enabled": false, "night_start": "22:00", "night_end": "06:00", "night_amount": "50000.00", "large_amount_enabled": false, "large_amount": "100000.00", "timezone": "Africa/Lagos", "pending_change": null, "updated_at": null}, "error": null, "request_id": "..."}
```
- Times are `HH:MM`, Lagos wall clock. Amounts are decimal **strings**.
- `updated_at` is `null` until the first change (no row yet), then an ISO time with `+00:00`.

### 2.2 PATCH: turning on is instant, no PIN ([02])
Request `{"large_amount_enabled": true, "large_amount": 1000}`, no `X-Pin-Token`:
```json
{"success": true, "data": {"night_shield_enabled": false, "night_start": "22:00", "night_end": "06:00", "night_amount": "50000.00", "large_amount_enabled": true, "large_amount": "1000.00", "timezone": "Africa/Lagos", "pending_change": null, "updated_at": "2026-12-10T14:22:46.089400+00:00"}, "error": null, "request_id": "..."}
```

### 2.3 PATCH: weakening needs the PIN and waits 12 hours ([13], [14], [17])
Weakening = turning a protection **off**, **raising** its amount, or **narrowing** the night window (any hour of the old window no longer covered). Without `X-Pin-Token` ([13]):
```json
{"success": false, "data": null, "error": {"code": "PIN_TOKEN_REQUIRED", "message": "Missing X-Pin-Token", "details": null}, "request_id": "..."}
```
Status **401**. With the PIN token ([14]) it is accepted but **not in force yet**:
```json
{"success": true, "data": {"night_shield_enabled": false, "night_start": "22:00", "night_end": "06:00", "night_amount": "50000.00", "large_amount_enabled": true, "large_amount": "1000.00", "timezone": "Africa/Lagos", "pending_change": {"large_amount_enabled": false, "effective_at": "2026-12-11T02:22:46.369668+00:00"}, "updated_at": "2026-12-10T14:22:46.369668+00:00"}, "error": null, "request_id": "..."}
```
Raising an amount ([17]) gives `"pending_change": {"large_amount": "5000.00", "effective_at": "..."}`. The PIN token is the usual one from `POST /auth/pin/verify`; the same checks as money routes apply (expired, wrong user, first payment after a biometric sign in answers 403 `PIN_REQUIRED`).

### 2.4 PATCH: strengthening cancels a pending weakening ([16])
Sending `{"large_amount_enabled": true}` while the "off" is pending clears it at once: `"pending_change": null`.

### 2.5 PATCH errors
| Capture | Status | Body `error` |
|---|---|---|
| [18] amount 0 | 422 | `{"code": "INVALID_SECURITY_SETTINGS", "message": "large_amount is out of range", "details": null}` |
| [20] start = end | 422 | `{"code": "INVALID_SECURITY_SETTINGS", "message": "night_start and night_end must differ", "details": null}` |
| [19] unknown field | 422 | `{"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "extra_forbidden", "loc": ["body", "surprise"], "msg": "Extra inputs are not permitted", "input": true}]}` |
| [53] turn on with no verified BVN | 409 | `{"code": "PROTECTION_NEEDS_BVN", "message": "Verify your BVN first. The check matches your face to your BVN photo.", "details": null}` |
| [13] weakening, no PIN | 401 | `PIN_TOKEN_REQUIRED` (above) |

Amounts allowed: 1.00 to 100,000,000.00.

## 3. The payment flow (one contract)

### 3.1 The money call answers 428 ([03], airtime; [22] Night Shield)
```json
{"success": false, "data": null, "error": {"code": "STEP_UP_REQUIRED", "message": "Confirm it is you to continue with this transfer.", "details": {"step_up_id": "<step-up-id from the 428>", "methods": ["dojah_liveness"], "reason": "large_amount", "expires_in": 599, "expires_at": "2026-12-10T14:32:46.108920+00:00"}}, "request_id": "..."}
```
- `details` has exactly: `step_up_id` (opaque, treat as secret), `methods` (today always `["dojah_liveness"]`), `reason` (`"large_amount"` or `"night_shield"`; when both apply it says `night_shield`), `expires_in` (seconds, about 600), `expires_at`.
- This matches `parseStepUpRequired` in `security_contract_json.dart` as shipped (it reads `error.details`). **Nothing has moved**: no transaction row, no debit. The idempotency key is released, so the resend with the same key is allowed.
- The message says "transfer" on every rail, bills included (the 6b gate's copy). Show your own copy per rail if you prefer.

### 3.2 Start ([04])
`POST /api/v1/step-up/{step_up_id}/start`, no body:
```json
{"success": true, "data": {"step_up_id": "<step-up-id from the 428>", "app_id": "placeholder-app-id", "public_key": "placeholder-public-key", "widget_id": "placeholder-step-up-widget", "reference_id": "STEPUP-a4ef75874f043f93a8c740bb", "environment": "sandbox", "methods": ["dojah_liveness"], "reason": "large_amount", "expires_in": 599, "expires_at": "2026-12-10T14:32:46.108920+00:00"}, "error": null, "request_id": "..."}
```
- Key names match `parseStepUpStart` (`app_id`, `public_key`, `widget_id`, `reference_id`, `environment`).
- Open the Dojah widget with `widget_id` and pass **`reference_id` as the widget's reference**. The backend only accepts that reference for this check.
- Calling start again gives a **new** `reference_id`; only the latest one is accepted.

### 3.3 Complete ([05])
`POST /api/v1/step-up/{step_up_id}/complete` with `{"reference_id": "<the reference from start>"}`:
```json
{"success": true, "data": {"step_up_token": "<step-up-token>", "header": "X-Step-Up-Token"}, "error": null, "request_id": "..."}
```
- `step_up_token` is **new** (not the `step_up_id`); matches `parseStepUpToken`.
- Valid **5 minutes**, **once**, and only for the exact same payment (same user, rail, amount and recipient).

### 3.4 Resend the SAME request ([06])
Same body, same `Idempotency-Key`, plus `X-Step-Up-Token`:
```json
{"success": true, "data": {"reference": "202612101522TMPeb02a5TZBGH3DAB5", "status": "success", "delivered_amount": "2000", "requested_amount": "2000", "partial": false}, "error": null, "request_id": "..."}
```
A second payment with the used token gets a fresh 428 ([07]).

## 4. Error shapes on start and complete

| Capture | Status | `error` |
|---|---|---|
| [26] face did not match (another person) | 422 | `{"code": "STEP_UP_FAILED", "message": "We could not confirm it is you. Please try again in good light.", "details": {"attempts_left": 4}}` |
| [43] liveness failed (a photo or replay) | 422 | same `STEP_UP_FAILED`, `attempts_left` counts down |
| [44] a reference that is not this check's | 422 | same `STEP_UP_FAILED` |
| [09] a passed result reused for another payment | 422 | same `STEP_UP_FAILED` |
| [38] the 5th failure within 15 min | 423 | `{"code": "STEP_UP_LOCKED", "message": "Too many checks did not go through. Please try again in 30 minutes.", "details": {"locked_until": "2026-12-10T14:52:46.772268+00:00"}}` |
| [48] Dojah still processing | 409 | `{"code": "STEP_UP_PENDING", "message": "Your check is still being confirmed. Please try again in a few seconds.", "details": null}` |
| [52] Dojah unavailable (also: Dojah answered with no face match score) | 503 | `{"code": "STEP_UP_UNAVAILABLE", "message": "We cannot run this check right now. No money moved. Please try again later.", "details": null}` |
| [10] check already used, [12] unknown id, or expired | 404 | `{"code": "STEP_UP_NOT_FOUND", "message": "This check has expired. Please try the payment again.", "details": null}` |
| start for a user with no verified BVN | 409 | `STEP_UP_NEEDS_BVN` (from tests, not captured: the settings PATCH refuses to turn a protection on without a BVN, so a live user cannot reach it) |
| start with no step-up widget configured | 503 | `STEP_UP_UNAVAILABLE` (from tests, not captured: needs a server restarted without `DOJAH_STEP_UP_WIDGET_ID`) |

The failure copy never says which part failed (liveness, face or BVN). That is deliberate.

## 5. Field-nesting traps
- The 428 and 423 blocks live under **`error`**, not FastAPI's `detail`: `body.error.details.step_up_id`.
- `error.details` is **present and `null`** on errors without details (404, 409, 503, PIN 401). Do not read `details.x` without a null check.
- `pending_change` is `null` or an object; inside it only the **pending fields** appear, plus `effective_at`. The top-level fields are always what is **in force now**.
- Amounts are strings with two decimals in responses; the PATCH accepts numbers or strings.
- `expires_in` is a whole number of seconds computed at response time ([03] says 599).
- Every time (`effective_at`, `expires_at`, `locked_until`, `updated_at`) carries `+00:00`.

## 6. States and what the app does
| State | App does |
|---|---|
| 428 `STEP_UP_REQUIRED` | Show "This payment needs a quick check", call start, open the widget, call complete, resend the same request with the token and the same key. Never mint a new idempotency key. |
| 422 `STEP_UP_FAILED` | Offer to try again (start again: a new reference). Show `attempts_left` when it is 2 or less. |
| 409 `STEP_UP_PENDING` | Retry complete after 2 s, then 4 s, then 8 s (3 tries), then show "Still checking. Please try the payment again." |
| 423 `STEP_UP_LOCKED` (on complete, start or the payment) | "Too many checks did not go through. Try again after {locked_until in local time}." Do not open the widget. |
| 503 `STEP_UP_UNAVAILABLE` | "We cannot run the check right now. Nothing moved." The customer can lower the amount or try later. |
| 404 `STEP_UP_NOT_FOUND` | The check expired (10 minutes) or was used: resend the payment to get a new 428. |
| 423 `TRANSFER_UNDER_REVIEW` | Admin hold. **A face check never clears it**; do not offer one. |

## 7. UX the app must surface
- **A weakening change is not instant.** After turning a protection off, raising its amount or narrowing the window, show "Takes effect at {effective_at in local time}" from `pending_change.effective_at`, never a plain "Saved". Until then the old setting still protects payments.
- **The customer is told by push and email** that a protection is changing in 12 hours, with "if this was not you, turn it back on". Turning it back on in the app cancels the change at once.
- **The face check can block the payment.** If Dojah is down or the check fails, the payment does not go. Say so calmly and suggest a smaller amount or daytime (Night Shield).
- **Lockout is 30 minutes** after 5 failed checks in 15 minutes, for every payment that needs a check.

## 8. Open items for the app and for Adebayo
- **The Dojah step-up widget must return a face match score.** The backend requires `match_score` (or `confidence_value`, 0 to 100) at or above `DOJAH_FACE_MATCH_THRESHOLD` (70). A result with no score fails closed as 503 `STEP_UP_UNAVAILABLE` (not counted toward the lockout). The KYC widget returned null scores; confirm on staging that the step-up widget returns one, or every check answers 503.
- **How the widget gets the BVN.** The backend does not send the BVN to the app. The widget either asks for it or is configured to look it up; either way the backend checks that the BVN Dojah matched is the one this customer verified at KYC.

## 9. Verification
| Behaviour | Verified live (local app) | Notes |
|---|---|---|
| GET defaults, PATCH on, PATCH weakening with and without PIN, cancel, errors | yes [01]-[20], [53] | |
| 428 body on a money call (Large amount, Night Shield) | yes [03], [22] | airtime rail; P2P and bank 428 + resend covered by `tests/api/test_customer_step_up_api.py` |
| start / complete / resend same key 200 / token single use | yes [04]-[07] | |
| failed check, reused result, foreign reference, lockout, pay while locked | yes [09], [26]-[44] | Dojah result from the dev fake |
| pending 409, Dojah down 503 | yes [48], [52] | dev fake |
| Real Dojah widget and result read | **no** | needs the app and the staging sandbox widget |
| Admin hold beats a passed check | tests only | `test_admin_hold_beats_a_passed_check_over_http` |
| No widget configured, no BVN at start | tests only | see section 4 |
| No face match score, another widget, BVN record not verified | tests only | `tests/services/test_customer_step_up.py` (Dojah fake cannot produce them) |
| Settings unreadable during a payment answers 503 `PAYMENTS_UNAVAILABLE` | tests only | `test_a_broken_customer_policy_fails_closed` |
