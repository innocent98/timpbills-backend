# FE Integration Guide: Timpbills bank account (Anchor phase 2), 2026-12-02

How the app gives a user their own bank account number (Providus Bank, held by Anchor) after they pass BVN, and how it fixes a BVN phone mismatch with an OTP.

> **Where the bodies come from.** Every request body, response body, status code and error string below is copied from a capture of the running API, cited `[NN]` (files in `docs/fe-integration-captures/anchor-phase2/`, see its README). The API was the merged `develop` code (`bf8f00f`) run locally against real Postgres and Redis and the **real Anchor sandbox**: every account and account number in the captures was created by Anchor. Dojah (the selfie) and SMS were the repo fakes. The start of the journey and its error cases were also captured against **staging** with two seeded tier 1 test users, cited `[S-NN]` (files in `docs/fe-integration-captures/anchor-phase2-staging/`); they match the local captures field for field. The BVN step and selfie on staging need the app on a device, and that run has not happened yet, so everything after `awaiting_bvn` cites the local captures. What could not be exercised at all is marked **NOT verified live** inline and in the table at the end.
>
> Placeholders: tokens `PLACEHOLDER_JWT`, phones `PLACEHOLDER_PHONE_<user>`, names `PLACEHOLDER_FIRST_NAME_<user>` / `PLACEHOLDER_SURNAME`, BVNs `PLACEHOLDER_BVN_<user>`, account numbers `PLACEHOLDER_10_DIGITS`, the OTP `PLACEHOLDER_OTPC`. Real values: a BVN is 11 digits, a NUBAN 10 digits.

Backend: PR #61 (`2e5f82e`). SOP: `docs/sop/2026-12-02-anchor-phase2-accounts.md`. Everything is behind `ANCHOR_ENABLED` (staging on since #62; production off until phase 3, when money starts moving through these accounts).

## 1. What the feature is, in app terms
1. A tier 1 user does the BVN step as today (Dojah selfie), but the app now also sends the BVN they typed and, if we lack them, date of birth, gender and address.
2. When Dojah passes, the backend opens an account at Anchor in the background. This takes a few seconds (about 8 s in [18] to [21]).
3. The app shows "Opening your account" and polls until the account number appears, then shows the account card (number, name, bank) on Home.
4. If the phone on the user's BVN differs from their Timpbills login phone, the app asks them to confirm with a code sent to the BVN phone. **The login phone never changes.**
5. Users at tier 2 or 3 today (BVN passed before this feature) do not get an account in phase 2 (`bvn_step_available: false`, [29]); phase 7 migrates them.

The response envelope is the usual one: `{"success", "data", "error", "request_id"}`; errors carry `error.code` (UPPER_SNAKE), `error.message`, `error.details`.

## 2. Is the feature on? `GET /api/v1/kyc/config`
Auth required. New field `anchor_enabled` (bool). Read it before showing any new UI.
```json
{"success": true, "data": {"app_id": null, "public_key": null, "bvn_widget_id": null, "nin_widget_id": null, "environment": "sandbox", "anchor_enabled": true}, "error": null, "request_id": "..."}
```
[02] (flag on), [44] (flag off: `"anchor_enabled": false`). The Dojah ids are null in the local captures only because that run had no Dojah config; staging returns real ones, all non-null strings, with `"environment": "sandbox"` [S-02].

## 3. BVN step: `POST /api/v1/kyc/verify/start`
New optional fields, required only when the flag is on and the type is `bvn`:

| Field | Rule | When required |
|---|---|---|
| `id_number` | 11 digits, the BVN the user typed | always (flag on, bvn) |
| `date_of_birth` | `YYYY-MM-DD` | user has no DOB |
| `gender` | `"male"` or `"female"` | user's gender is not male/female (so `other` and `prefer_not_to_say` users are asked) |
| `address` | `{"line1": 3..120 chars, "city": 2..60, "state": one of the 36 states or "FCT", "postal_code": optional, 6 digits}` | no address held for the account |

Full request [09]:
```json
{"verification_type": "bvn", "id_number": "PLACEHOLDER_BVN_A", "date_of_birth": "1996-03-20", "gender": "female",
 "address": {"line1": "1 Test Street", "city": "Ikeja", "state": "Lagos", "postal_code": "100001"}}
```
Response 200: `{"success": true, "data": {"reference_id": "KYC-BVN-3b1ef4f8d36da6df"}, ...}` [09]. Then launch the Dojah widget with that reference and the same BVN, as today.

State values the backend accepts: Abia, Adamawa, Akwa Ibom, Anambra, Bauchi, Bayelsa, Benue, Borno, Cross River, Delta, Ebonyi, Edo, Ekiti, Enugu, Gombe, Imo, Jigawa, Kaduna, Kano, Katsina, Kebbi, Kogi, Kwara, Lagos, Nasarawa, Niger, Ogun, Ondo, Osun, Oyo, Plateau, Rivers, Sokoto, Taraba, Yobe, Zamfara, FCT ("Abuja" and "Federal Capital Territory" are also accepted and stored as FCT).

### Errors
**422 `PROFILE_INCOMPLETE`**: the list tells you exactly what to ask for, in this order: `id_number`, `date_of_birth`, `gender`, `address`. [06]:
```json
{"success": false, "data": null, "error": {"code": "PROFILE_INCOMPLETE", "message": "Some details are missing before we can verify your BVN", "details": {"fields": ["id_number", "date_of_birth", "gender", "address"]}}, "request_id": "..."}
```
Partial [08]: `"details": {"fields": ["gender", "address"]}`.

**422 `VALIDATION_ERROR`** for a malformed field (here `id_number` not 11 digits) [07]. Note the typed value is never echoed back (no `input` key):
```json
{"success": false, "data": null, "error": {"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "string_pattern_mismatch", "loc": ["body", "id_number"], "msg": "String should match pattern '^\\d{11}$'", "ctx": {"pattern": "^\\d{11}$"}}]}, "request_id": "..."}
```
Validate 11 digits on the device so this never shows.

Flag off: none of the new fields are needed; the old body still works [47].

## 4. BVN result: `POST /api/v1/kyc/verify/confirm`
Unchanged shape. A pass [10]:
```json
{"success": true, "data": {"status": "success", "tier": 2, "verification_type": "bvn", "reference": "KYC-BVN-3b1ef4f8d36da6df", "liveness_passed": true, "face_match": true, "failure_reason": null}, ...}
```
**Trap: a BVN already used by another Timpbills account is NOT an HTTP error.** It is HTTP 200 with `status: "failed"` and `failure_reason: "bvn_in_use"` [25], tier unchanged:
```json
{"success": true, "data": {"status": "failed", "tier": 1, "verification_type": "bvn", "reference": "KYC-BVN-ebaec30c306ed760", "liveness_passed": true, "face_match": true, "failure_reason": "bvn_in_use"}, ...}
```
New `failure_reason` values to give copy to (all arrive this way, also in `GET /kyc/status` records [26]):

| `failure_reason` | Meaning | Suggested copy (no dashes) | Live? |
|---|---|---|---|
| `bvn_in_use` | BVN already linked to another Timpbills account | "This BVN is already linked to another Timpbills account. Contact support if this is you." | **verified live** [25] |
| `nin_in_use` | same for NIN | same, with NIN | not live (same code path, tests) |
| `id_mismatch` | the BVN typed does not match the one Dojah verified | "The BVN you entered does not match your verification. Check it and try again." | **verified live on staging** with the real Dojah sandbox [S-10] (see the sandbox note under the table) |
| `id_missing` | flag on but the record has no typed BVN (started before the flag, or an old app) | "Please enter your BVN and try again." | not live |

**Naming trap:** `id_mismatch` (new) is not the older `identity_mismatch`. Give each its own copy.

A user who deleted their Timpbills account and comes back within 5 years will hit `bvn_in_use` (we keep the encrypted BVN for 5 years by law). Support handles it.

## 5. Account status: `GET /api/v1/account/bank`
Auth required. Flag off, the body is exactly `{"enabled": false}` [45]. Flag on, every field is always present [03]:
```json
{"success": true, "data": {"enabled": true, "status": "awaiting_bvn", "account_number": null, "account_name": null, "bank_name": null, "bvn_phone_masked": null, "needs_phone_input": false, "message": null, "bvn_step_available": true}, "error": null, "request_id": "..."}
```
Active [21]:
```json
{"success": true, "data": {"enabled": true, "status": "active", "account_number": "PLACEHOLDER_10_DIGITS", "account_name": "PLACEHOLDER_SURNAME PLACEHOLDER_FIRST_NAME_E", "bank_name": "PROVIDUS BANK", "bvn_phone_masked": null, "needs_phone_input": false, "message": null, "bvn_step_available": false}, ...}
```
### Field traps
- `{"enabled": false}` has no other keys. Do not read `status` without checking `enabled`.
- `account_number`, `account_name`, `bank_name` are null until `status == "active"`.
- `account_name` is **surname first**, as Anchor and the bank set it [21]. Show it as given; do not reorder it.
- `bank_name` is upper case (`"PROVIDUS BANK"`). Title-case it for display if you like; copy it as is.
- `bvn_phone_masked` is only set while `status == "phone_reverify"` [33] and goes back to null afterwards [37]. Its format is bullet characters plus the last 4 digits (`"•••••••4907"`); do not assume a pattern or length.
- `bvn_step_available` is the only thing that decides whether to show "Get your account number". It is false for tier 2/3 users even though their status reads `awaiting_bvn` [29], and false once BVN has passed [11].
- `message` is server copy for `kyc_error` [12] and `kyc_rejected`; show it as is.

### Status machine and what the app does
| `status` | Meaning | App |
|---|---|---|
| `awaiting_bvn` | no BVN pass yet | if `bvn_step_available`: CTA "Get your account number" -> BVN step; else nothing |
| `customer_pending`, `kyc_pending`, `account_pending`, `number_pending` | being opened at Anchor | "Opening your account", keep polling [11], [18] to [20] |
| `active` | done | account card: number, name, bank, Copy, Share [21] |
| `phone_reverify` | BVN phone differs from login phone | go to the phone page (section 6) [33] |
| `kyc_error` | Anchor did not answer or errored; the backend retries on its own (2, 5, 15, 60 min) | show `message` ("Still working on it. We will notify you when your account is ready.") [12]; it can still become `active` later [38] -> [42] |
| `kyc_rejected` | Anchor rejected the identity; staff review | show `message`: "We could not confirm your BVN details. Our team will review and contact you." or, when the phone update was refused, "We could not update the phone on your account. Our team will review and contact you." **NOT verified live** (the Anchor sandbox approves everything; copy from code) |
| `frozen` | account closed (deleted user) | nothing |

### Polling
After a BVN pass: poll every 3 s for up to 60 s. Stop on `active`, `phone_reverify`, `kyc_rejected`, `kyc_error` or leaving the page. On timeout say "We will notify you when your account is ready" and go Home. A push arrives when the account opens (section 7). Re-read the status after every poll and when Home appears, so Home never shows an old state.

## 6. BVN phone re-verify
Reached when the phone on the BVN record differs from the login phone [33]:
```json
{"success": true, "data": {"enabled": true, "status": "phone_reverify", "account_number": null, "account_name": null, "bank_name": null, "bvn_phone_masked": "•••••••4907", "needs_phone_input": false, "message": null, "bvn_step_available": false}, ...}
```
Copy: "We will send a code to •••••••4907, the phone on your BVN." When `needs_phone_input` is true (we do not know the BVN phone), show a phone field instead. **`needs_phone_input: true` is NOT verified live**: it only happens after an Anchor rejection that mentions the phone, which the sandbox never produces.

### Send the code: `POST /api/v1/account/bank/phone/start`
Body `{"phone": null}` when the BVN phone is known (any phone you send is ignored [34]), or `{"phone": "080..."}` when `needs_phone_input`. Response [34]:
```json
{"success": true, "data": {"sent": true}, "error": null, "request_id": "..."}
```
### Confirm: `POST /api/v1/account/bank/phone/confirm`
Body `{"code": "123456"}`. Success returns the status body, usually `kyc_pending` [37]; then go back to the opening page and poll. The account became `active` in [42].

### Errors (exact strings)
| HTTP | `code` | `message` | Source |
|---|---|---|---|
| 409 | `NOT_IN_PHONE_REVERIFY` | "Your account does not need a phone check right now." | [04], [05], also a replayed code after success [40] |
| 429 | `OTP_COOLDOWN_ACTIVE` | "Please wait a minute before asking for another code." | [35] |
| 400 | `INVALID_OTP` | "That code is not correct." | [36] |
| 410 | `OTP_EXPIRED` | "That code has expired. Request a new one." | code, not live |
| 429 | `OTP_ATTEMPTS_EXCEEDED` | "Too many wrong attempts. Request a new code." | code, not live |
| 429 | `OTP_DAILY_CAP_EXCEEDED` | "You have reached the daily limit for codes. Try again tomorrow." | code, not live |
| 422 | `PHONE_REQUIRED` | "Enter the phone number linked to your BVN." | code, not live |
| 422 | `INVALID_PHONE_FORMAT` | "Enter a valid Nigerian phone number." | code, not live. **Trap:** auth returns the same code as 400; here it is 422 |
| 503 | `OTP_SEND_FAILED` | "We could not send the code. Please try again." | code, not live |
| 409 | `ACCOUNT_BUSY` | "Your account is being updated. Please try again shortly." | code, not live; the code is not used up, retry |
| 503 | `ANCHOR_UNAVAILABLE` | "We could not reach our bank partner. Please try again." | code, not live; the code is not used up, retry with the same code |
| 409 | `ANCHOR_DISABLED` | "Bank accounts are not available yet." | [46] (flag off) |

Resend: show a 60 s countdown (cooldown) like forgot password. Both POSTs are limited to 5 per minute per user.

### Not verified live
- `kyc_rejected` with `rejection_reason` `phone_update_refused`: Anchor refuses to change a customer's phone after KYC was submitted (seen in the sandbox: 400 "Kyc information already submitted", `timp/docs/research/anchor-sandbox-captures/2026-12-02-phase2/README.md`). The app only sees `status: "kyc_rejected"` and the server `message` above.
- The path after a real Anchor rejection that mentions the phone (sandbox approves mismatched phones and names).

## 7. Push when the account opens
Event `anchor_account_opened`, push data `{"event": "anchor_account_opened", "reference": ""}`, title "Your account is ready", body "Your Timpbills account is ready. Account number <number>, Providus Bank." Also an email. **NOT verified live** (from code): open Home and re-read `GET /account/bank` when it arrives.

## 8. UX rules the app must follow
- The login phone never changes in the phone re-verify flow. Say "the phone on your BVN", not "your phone".
- Phase 2 accounts do not receive money into the Timpbills balance yet (phase 3). Do not tell users they can fund their wallet with this number until phase 3 ships. (Production keeps the flag off until then.)
- A BVN pass can still end in `kyc_error`: tell the user we are still working on it and that we will notify them; never show it as a failure.
- `bvn_in_use` comes as a 200 KYC result, not an error: handle it in the KYC result screen.
- Never show or log the full BVN; never store it beyond the current BVN step.

**Dojah sandbox note (staging only).** Typing Dojah's sandbox test BVN gives a canned identity whose own BVN is a different number (last 4 differ). The selfie passes, then our BVN cross-check returns `id_mismatch`. This is the sandbox, not the app: production Dojah returns the record for the BVN typed. The backend fix is PR #64: a staging-only setting (`DOJAH_SANDBOX_BVN_ALIASES`) that accepts the sandbox's returned BVN for the test BVN. **It is invisible to the app:** no request, response, field or error changes, and production refuses to start with it. It was merged and set on staging on 2026-12-03 (#64, env #65); run 2 then reached `active`. With it, only one staging user can pass with the test BVN; a second gets `bvn_in_use`.

## 9. Verification table
| Behaviour | Status | Source |
|---|---|---|
| `anchor_enabled` on / off in `/kyc/config` | verified live (local; flag on also on staging, with real Dojah ids) | [02], [44], [S-02] |
| `GET /account/bank` flag off, before BVN, tier 2, after failed BVN | verified live (before BVN also on staging) | [45], [03], [29], [27], [S-03], [S-09] |
| `PROFILE_INCOMPLETE` all / some fields; bad `id_number` 422 | verified live (all / some fields also on staging) | [06], [08], [07], [S-06], [S-07] |
| BVN pass -> `customer_pending` -> `account_pending` -> `active` with a real Providus NUBAN (about 8 s) | verified live locally (real Anchor, fake Dojah) and **end to end on staging on a real Android device** (real Dojah sandbox and selfie, real Anchor sandbox, phone re-verify, `active`) | [16] to [22], [S-12] to [S-19] |
| `kyc_error` with message, then recovery to `active` by the backend retry | verified live (first `kyc_error` [12] was a real network failure to Anchor; [38] was a local-harness artifact, see the captures README) | [12], [38], [42] |
| `bvn_in_use` | verified live | [25], [26] |
| `phone_reverify` via the BVN-record phone, masked phone format | verified live locally [33] and **on staging with the real Dojah sandbox** [S-14] (Dojah returns the phone at `phone_number1`) | [33], [S-14] |
| OTP start, cooldown, wrong code, right code, phone updated at Anchor and account opened | verified live locally (fake SMS) [34] to [37], [42]; start and confirm also on staging with **real Termii SMS** to a real phone (200 / 200, from the staging logs; bodies went to the device). One disclosed operator step: the sandbox BVN phone was swapped for a phone the tester holds (captures README) | [34] to [37], [42], [S-14] to [S-19] |
| `NOT_IN_PHONE_REVERIFY`, `ANCHOR_DISABLED` | verified live (`NOT_IN_PHONE_REVERIFY` also on staging) | [04], [05], [40], [46], [S-04], [S-05] |
| `needs_phone_input: true`, `kyc_rejected`, `phone_update_refused` | **NOT verified live**: need an Anchor rejection; the sandbox approves mismatched names and phones | code + backend tests |
| `id_mismatch` | verified live on staging (real Dojah sandbox and device); the confirm body itself was not captured, `/kyc/status` and `/account/bank` after it were | [S-10], [S-11] |
| `id_missing`, `nin_in_use` | **NOT verified live** | code + backend tests |
| Other OTP errors (`OTP_EXPIRED`, `OTP_ATTEMPTS_EXCEEDED`, `OTP_DAILY_CAP_EXCEEDED`, `PHONE_REQUIRED`, `INVALID_PHONE_FORMAT`, `OTP_SEND_FAILED`, `ACCOUNT_BUSY`, `ANCHOR_UNAVAILABLE`) | **NOT verified live** | code + backend tests |
| Push `anchor_account_opened` | **NOT verified live** | code |
| The real Dojah selfie widget with the new BVN step, and what Dojah sandbox returns (full BVN? phone?) | verified live on staging (Android, APK `a158968`, after two app fixes: `285a747` white screen, `c0fd2ca` session closed on a non-final `onError`). Dojah sandbox returns a **full 11-digit BVN** at `government_data.data.bvn.entity.bvn` and a phone at `phone_number1`; for the sandbox test BVN it returns a fixed identity whose BVN differs from the one typed, so the journey ends in `id_mismatch` on staging | [S-10], [S-11] |
| Staging deployment with the flag on | verified live: deploy healthy (image `bf8f00f`), full journey run on staging to `active` on a device (run 2, 2026-12-03) | [S-01] to [S-19] |

## Update 2026-12-24: the phone code step is now rare (backend only, no app change)

The backend no longer parks a user at `phone_reverify` just because the BVN phone differs from the login phone. It sends Anchor the BVN's own phone and carries on, so the user never needs to reach that phone. `phone_reverify` now appears only when **Anchor itself rejected the check for phone** or **the BVN record has no phone** (`needs_phone_input: true`). The screens, endpoints and error codes in section 6 are unchanged. A row already parked at `phone_reverify` by the old rule moves on by itself within about 2 minutes, so the app may see the status change to `kyc_pending` or `active` while the user sits on the phone page: keep polling and leave the page when the status moves on. **NOT verified live**: this section comes from the code and backend tests; no live capture exists yet for a mismatched BVN phone.

