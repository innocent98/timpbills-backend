# FE integration guide: account access states (mobile app)

Backend: AML plan Task 5a (`feature/aml-user-access-state`, migration `202612200001`). Bodies below are copied from live captures against the running app on a scratch database: `docs/fe-integration-captures/aml-admin-local/user-access/` (script `capture_user_access.py`). The admin side is in `docs/fe-integration-guide-admin-security.md` section 11.

## 1. What this is, in the app's terms
Our team can limit an account. The app never learns why, and must never guess or hint at a reason.

| State | What the customer can do | What the app gets |
|---|---|---|
| `active` | everything | nothing new |
| `restricted` | sign in, see balance and history, **receive** money | `access_state: "restricted"` on `/auth/me`; any payment or transfer is refused with 423 `ACCOUNT_RESTRICTED` |
| `suspended` or `closed` | nothing | every call with a token, and every sign-in, is refused with 403 `ACCOUNT_SUSPENDED` |

The customer also gets a push and an email (neutral wording) when their account is limited, put on hold, or made active again, unless our team switched that off.

## 2. Responses (verbatim from the captures)

### `GET /api/v1/auth/me` for a restricted account (`08-customer-me-restricted.json`)
New field `access_state` (`"active"` or `"restricted"`; a suspended account never reaches this endpoint):
```json
{"user_id": "67951319-0f89-4b5f-a7e5-4cf4a8eae699", "email": "customer@access.example.com",
 "phone": "+2348000000101", "full_name": "Demo Customer", "email_verified": true, "phone_verified": true,
 "pin_set": true, "kyc_level": 1, "date_of_birth": null, "gender": null, "address": null, "avatar_url": null,
 "biometric_available": true, "biometric_enabled": false, "biometric_device_id": null,
 "biometric_login_available": false, "access_state": "restricted"}
```
(Example identities are placeholders on a scratch database.)

### Any payment while restricted: 423 (`09-customer-airtime-restricted.json`)
```json
{"success": false, "data": null, "request_id": "c02739e6834c42e2ab8111e6c50cd7b4",
 "error": {"code": "ACCOUNT_RESTRICTED",
           "message": "Some actions on your account are limited. You can still receive money. Please contact support.",
           "details": null}}
```
The same code and message come back from bills (airtime, data, electricity, cable, education, Showmax), gift cards, betting, transfers to Timpbills users, bank transfers and the bank transfer preview. Nothing was charged. Captured live for airtime; the other paths are verified by tests only (they share one check).

### Any call with a token, or any sign-in, while suspended or closed: 403 (`13-customer-me-after-suspend.json`, `15-customer-login-suspended.json`)
```json
{"success": false, "data": null, "request_id": "67621c24d80c4ab7998239c0e308f927",
 "error": {"code": "ACCOUNT_SUSPENDED", "message": "Your account is on hold. Please contact support.", "details": null}}
```
Sign-in returns this only after a correct password; a wrong password is still 401 `INVALID_CREDENTIALS`. PIN sign-in and biometric sign-in return the same 403, and so does a sign-up step that would hand out a PIN setup token (email or phone verify) for an account already on hold (tests only, not captured live).

### Refresh after a suspension: 401 (`14-customer-refresh-after-suspend.json`)
```json
{"success": false, "data": null, "request_id": "4363783478f84339bdd3d1ac0a415132",
 "error": {"code": "INVALID_TOKEN", "message": "Invalid or expired token", "details": null}}
```
The refresh token was revoked when the account was put on hold, so refresh says `INVALID_TOKEN`, not `ACCOUNT_SUSPENDED`. The next sign-in attempt then gets the 403 above.

### Deleting the account while limited
`DELETE /api/v1/users/me` and `POST /api/v1/account/deletion-request`: restricted gets 423 `ACCOUNT_RESTRICTED` (same message); suspended or closed gets 403 `ACCOUNT_SUSPENDED`. Tests only, not captured live.

## 3. UX the app must surface
1. **403 `ACCOUNT_SUSPENDED`** is a definitive "you cannot use this account" answer: show the server message on a calm full screen with a Contact support button. It is not a session glitch: do not retry, do not loop to the PIN screen. Clear the stored tokens only when the customer taps to leave (memory rule: never auto-logout from the PIN screen).
2. **423 `ACCOUNT_RESTRICTED`** on a payment: show the server message in a bottom sheet with Contact support. This is not a "payment in doubt": nothing left the wallet, so no pending or receipt screen.
3. **`access_state: "restricted"`** on `/auth/me`: show a small neutral banner on Home ("Some actions on your account are limited. You can still receive money.") with Contact support, and keep payment buttons visible (the server refuses with the message above).
4. Never add words like review, investigation, fraud, suspicious or compliance to any of these screens. Use the server's message as is. No dashes in copy.
5. Treat an unknown `access_state` value like `active` (forward compatible).

## 4. Verification table
| Behaviour | Status |
|---|---|
| `/auth/me` `access_state`, airtime 423 `ACCOUNT_RESTRICTED`, old token 403, refresh 401, password sign-in 403 for suspended and closed, sign-in works again after reactivation | **verified live** (local app, scratch Postgres and Redis, 2026-12-09) |
| PIN and biometric sign-in 403, gift card, P2P, bank, betting 423, recipient on hold not reachable, deletion refused | **tests only** (`tests/api/test_pin_login.py`, `test_biometric_login_endpoints.py`, `test_gift_cards_purchase.py`, `test_p2p_send.py`, `test_bank_send.py`, `tests/services/test_user_access_service.py`) |
| Push and email delivered on a device | **not exercised** (fake providers locally) |
| Anything on staging | **not run** |
