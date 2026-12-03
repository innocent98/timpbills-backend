# Anchor phase 2 captures against STAGING, 2026-12-02

Cited from `docs/fe-integration-guide-anchor-accounts.md` as `[S-NN]` (file number).

- **App:** staging (`https://staging-api.timpbills.com`), image `bf8f00f` (PR #61 + #62), `ANCHOR_ENABLED=true`, real Dojah sandbox config.
- **Users:** two tier 1 test users seeded into the staging DB with Adebayo's approval (credentials kept outside the repo). Login is the real `/auth/login`.
- **Device run:** Adebayo ran the BVN step and selfie on Android (APK `a158968`). The confirm response itself was not captured (it went to the device); a replay would re-run the check against a cleared ID and record `id_missing` instead, so it was not replayed. [10] and [11] are the read-only views of that result. Everything after `awaiting_bvn` still cites the local captures in `../anchor-phase2/`.
- **Reference ids** in [10] are our own `KYC-BVN-…` references for a test user, not personal data.

## Placeholders
`PLACEHOLDER_JWT` (tokens), `PLACEHOLDER_EMAIL_<user>`, `PLACEHOLDER_SANDBOX_SURNAME PLACEHOLDER_SANDBOX_FIRST_NAME` (the Dojah sandbox test identity's name, surname first as returned), `PLACEHOLDER_10_DIGITS` (the NUBAN), `PLACEHOLDER_DOJAH_*` (the Dojah sandbox app id, publishable test key and widget ids staging returns; the real values are non-null strings of the same kind). Request ids are real throwaways.

## Index
| # | What |
|---|---|
| 01, 08 | login, user 2 and user 1 |
| 02 | `GET /kyc/config` with the flag on and real Dojah ids |
| 03, 09 | `GET /account/bank` before the BVN step (`awaiting_bvn`, `bvn_step_available: true`) |
| 04, 05 | phone start / confirm outside `phone_reverify`: 409 `NOT_IN_PHONE_REVERIFY` |
| 06, 07 | BVN start with profile fields missing (all, then only gender and address): 422 `PROFILE_INCOMPLETE` |
| 10, 11 | after the device run (APK `a158968`, real Dojah sandbox, 2026-12-03 00:31 WAT): `/kyc/status` shows the record `failed` with `id_mismatch` (liveness and face match passed); `/account/bank` stays `awaiting_bvn` |
| 12 to 19 | device run 2, 2026-12-03 01:18 to 01:24 WAT, after the staging-only sandbox BVN alias (backend #64, env #65): BVN pass (tier 2), `customer_pending`, `phone_reverify` (BVN phone differs from the login phone), OTP to the BVN phone, `kyc_pending`/`number_pending`, then `active` with a real Providus NUBAN. Each status change gives a `bank-status` and a `kyc-status` file; the file name is the status the poller saw, the body is what the next read returned, so [12] already shows `phone_reverify` and [16] shows `number_pending` (the state moved between the two reads). |

## Operator step in run 2 (disclosed)
The Dojah sandbox identity's phone is a sandbox number nobody on the team holds, so the BVN-phone OTP could not be received. With Adebayo's approval, one staging DB write set test user 1's stored BVN phone (ciphertext and masked) to a phone he holds, after the account reached `phone_reverify` and before "send code". The OTP then went out through real Termii, he received it, and confirm returned 200. That is why the masked phone in [14] (taken before the write) differs from the one his screen showed. Production does not need this: there the BVN phone is the user's own.
