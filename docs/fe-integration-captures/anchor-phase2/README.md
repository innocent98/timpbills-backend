# Anchor phase 2 (bank account) captures, 2026-12-02

Cited from `docs/fe-integration-guide-anchor-accounts.md` as `[NN]` (file number).

## How these were captured
- **App:** the merged `develop` code at `bf8f00f` (PR #61 + #62), run locally with uvicorn against scratch Postgres 15 and Redis 7.
- **Anchor:** the REAL Anchor sandbox (`api.sandbox.getanchor.co`), same key as staging. Every customer, KYC approval, SAVINGS account and NUBAN in these files was created by Anchor.
- **Dojah:** the repo's fake provider (`ENVIRONMENT=development`, no `DOJAH_API_KEY`). It approves the selfie and echoes the BVN the app sent. For user C the capture harness also put a phone on the BVN record (`identity_phone`) so the phone re-verify path runs; real Dojah sandbox data for that field was not available.
- **SMS:** the repo's fake Termii; the OTP for [37] was read from the fake SMS log.
- **Celery:** `open_anchor_account` ran in a background thread of the same process; the sweep for [42] was triggered once by hand (`sweep_anchor_accounts`, the real task body).
- **Users:** seeded tier 1 (D at tier 2) directly in the scratch DB; login is the real `/auth/login`.

Why not staging: signup needs a real SMS OTP, a direct staging DB seed was not approved, and the Dojah selfie only runs in the app's widget. The staging deploy of `bf8f00f` itself was healthy (CD success 2026-12-02 19:50Z).

## Placeholders
`PLACEHOLDER_JWT` / `PLACEHOLDER_ACCESS_TOKEN` (tokens), `PLACEHOLDER_PHONE_<user>` and `_LOCAL` (login phones), `PLACEHOLDER_EMAIL_<user>`, `PLACEHOLDER_FIRST_NAME_<user>` / `PLACEHOLDER_SURNAME` / `PLACEHOLDER_NAME_<user>` (test names), `PLACEHOLDER_BVN_A` / `_C` / `_E` (sandbox test BVNs), `PLACEHOLDER_PW<user>` (passwords), `PLACEHOLDER_OTPC` (the OTP), `PLACEHOLDER_10_DIGITS` (NUBAN account numbers), `PLACEHOLDER_11_DIGITS` (the made-up phone sent in [34]'s body, which the server ignores because the BVN phone is known). `bvn_phone_masked` in [33] is shown as returned; its last 4 digits come from a generated test phone. Request ids are real throwaways, except [20], where a redaction bug destroyed it (marked `REDACTION_ARTIFACT_request_id_lost`); nothing else in [20] was touched.

## Index
| # | What |
|---|---|
| 01, 15, 23, 28, 30, 41, 43 | login (token source) |
| 02 / 44 | `GET /kyc/config` flag on / off |
| 03, 27, 29, 45 | `GET /account/bank` before BVN, after a failed BVN, tier 2 user, flag off |
| 04, 05, 40, 46 | phone start/confirm outside `phone_reverify`, replay after success, flag off |
| 06, 07, 08, 47 | KYC start: all fields missing, bad `id_number`, some fields missing, flag off |
| 09 to 14 | user A: start, confirm pass, then `kyc_error` (Anchor host unreachable from this Mac at that moment: real failure path) |
| 16 to 22 | user E: happy path to `active` in about 8 s |
| 24 to 26 | user F: same BVN as E -> `bvn_in_use` |
| 31 to 39, 42 | user C: BVN phone differs -> `phone_reverify`, OTP start, cooldown, wrong code, right code, then `active` |
