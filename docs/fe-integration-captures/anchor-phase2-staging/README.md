# Anchor phase 2 captures against STAGING, 2026-12-02

Cited from `docs/fe-integration-guide-anchor-accounts.md` as `[S-NN]` (file number).

- **App:** staging (`https://staging-api.timpbills.com`), image `bf8f00f` (PR #61 + #62), `ANCHOR_ENABLED=true`, real Dojah sandbox config.
- **Users:** two tier 1 test users seeded into the staging DB with Adebayo's approval (credentials kept outside the repo). Login is the real `/auth/login`.
- **Not captured here:** the BVN step and selfie on a device. The device run with the fixed app build had not happened when these were taken, so nothing after `awaiting_bvn` exists on staging yet. Those parts of the guide still cite the local captures in `../anchor-phase2/`.

## Placeholders
`PLACEHOLDER_JWT` (tokens), `PLACEHOLDER_EMAIL_<user>`, `PLACEHOLDER_DOJAH_*` (the Dojah sandbox app id, publishable test key and widget ids staging returns; the real values are non-null strings of the same kind). Request ids are real throwaways.

## Index
| # | What |
|---|---|
| 01, 08 | login, user 2 and user 1 |
| 02 | `GET /kyc/config` with the flag on and real Dojah ids |
| 03, 09 | `GET /account/bank` before the BVN step (`awaiting_bvn`, `bvn_step_available: true`) |
| 04, 05 | phone start / confirm outside `phone_reverify`: 409 `NOT_IN_PHONE_REVERIFY` |
| 06, 07 | BVN start with profile fields missing (all, then only gender and address): 422 `PROFILE_INCOMPLETE` |
