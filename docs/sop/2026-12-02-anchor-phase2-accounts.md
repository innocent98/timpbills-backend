# SOP: Anchor BaaS phase 2, accounts (2026-12-02)

> Status: SHIPPED to `develop` and staging: PR #61 (`2e5f82e`), staging flag on via #62 (`bf8f00f`, CD success 2026-12-02 19:50Z). Production stays off until phase 3 (money in), lead's call L6.
>
> **Phase 7 update (2026-12-10, PRs #80/#81, not merged):** user-facing Anchor checks now go through the per-user gate `anchor_enabled_for` (`ANCHOR_ENABLED` plus `anchor_rollout` off/staff/public plus `anchor_staff_user_ids`; fails closed to `staff`). Background paths keep the global flag. Existing tier 2/3 users with no stored BVN open an account via `POST /api/v1/account/bank/activate` (L5), shown by `activation_available` on `GET /account/bank`. See `docs/sop/2026-12-10-anchor-phase7-cutover.md`.

## What shipped
A user who passes BVN (Dojah selfie, as today) gets an Anchor customer, KYC tier 2 verification, a SAVINGS deposit account and a Providus NUBAN. BVN/NIN are kept encrypted. A BVN phone mismatch is fixed by an OTP to the phone on the BVN. Admin can see each user's Anchor state and a review list. Deleted users' Anchor accounts are frozen and their encrypted IDs kept 5 years.
- **Spec:** `timp/docs/specs/2026-12-01-anchor-baas-design.md` (D4 to D7, 5.2, 7, 9, 14). **Plan:** `docs/superpowers/plans/2026-12-02-anchor-phase2-accounts.md` (lead's calls L1 to L7).
- **Sandbox probes:** `timp/docs/research/anchor-sandbox-captures/2026-12-02-phase2/README.md`. **Ledger:** `timp/docs/ledgers/2026-12-02-anchor-phase2-accounts/progress.md` (every ruling, deferred minor and review round).
- **FE guide:** `docs/fe-integration-guide-anchor-accounts.md`, from captures in `docs/fe-integration-captures/anchor-phase2/` (merged code run locally against the real Anchor sandbox with fake Dojah/SMS; why not staging is in the captures README).

## Why
Timpbills has no banking licence; Anchor holds one real account per user (spec D1 to D3). Phase 2 opens those accounts. The app shows the number but money does not move through it until phase 3, which is why production stays off.

## How
| Decision | Why / alternative rejected |
|---|---|
| One `anchor_accounts` row per user drives a state machine: `awaiting_bvn -> customer_pending -> kyc_pending -> account_pending -> number_pending -> active`, side exits `phone_reverify`, `kyc_rejected`, `kyc_error` (backoff 2, 5, 15, 60 min, then `anchor_account_stuck` at ERROR), `frozen` | Webhooks, the sweep and the API only nudge `advance`; each step re-reads Anchor with our key, so a forged or missed webhook cannot move a user |
| A 90 s lease (`lease_until`) is taken under the row lock and committed before any Anchor call, cleared in `finally` | Without it, two workers could both create a customer, both submit KYC, or both open an account (Task 3 review I1) |
| Customer created without BVN; BVN only in the verify call (L5) | A retried create cannot be blocked by "BVN already exists" on an orphan |
| Duplicate create is rejected by email (probe B). Recovery pages `GET /customers` newest first (email filter is ignored by Anchor) and matches email AND `metadata.timpbills_user_id`; only id/email/metadata are parsed | List bodies carry full BVNs (lead condition C1) |
| Before `POST /accounts`, list `GET /accounts?customerId=` and reuse an existing account | A timed-out create cannot produce a second account (probe G) |
| KYC pass is `verification.status == "approved"` only; `level` ignored | Approved customers report `TIER_1` even after a TIER_2 request (probe A, cap 58); lead condition C3 |
| L1: the app sends the BVN it typed; Dojah's server-side BVN is the source of truth; full compare (`hmac.compare_digest`), else last 2 vs `masked_id`. With the flag on, a confirm without the app BVN fails closed (`id_missing`) | Security review: checks must not be skipped |
| L4: blind index on `users.bvn_bidx` / `nin_bidx`; a BVN held by another user fails `bvn_in_use`, also on the unique-constraint race; a stored BVN is never overwritten (same = no-op, different = `id_mismatch`) | Anchor rejects duplicates anyway; fail fast and never re-bind |
| L3(a): if Dojah's BVN record has a phone, normalise both to `0XXXXXXXXXX` and compare to the login phone (or `kyc_phone`) before the verify call; mismatch -> `phone_reverify` | Anchor refuses a phone update after KYC is submitted (probe C2, 400 "Kyc information already submitted"), so the fix must happen before verify |
| L3(b): an Anchor rejection mentioning phone -> `phone_reverify`; if the later phone update is refused -> `kyc_rejected` `phone_update_refused` (admin review, user copy) | Not reproducible in sandbox (it approves mismatches); tested against the fake only |
| OTP to the BVN phone: purpose `bvn_phone`, reuse of today's phone OTP rules (hash, 3 attempts, expiry, cooldown, daily cap), 5/minute per user, phone taken from the OTP row; consumed only after Anchor answers | The login phone (`users.phone`) never changes |
| PII: BVN/NIN/BVN phone only as `encrypt_pii` ciphertext; every decrypt writes `pii_access field=bvn user_id=... purpose=...`; Sentry redacts `id_number`; 422 validation never echoes the body; verify errors scrub the BVN | Spec anti-goal: raw BVN/NIN in logs, Sentry, columns or responses |
| Celery tasks close the shared httpx client in `finally` | A module-global AsyncClient across `asyncio.run` loops fails with "Event loop is closed" (Task 5 review) |
| Deletion: scrub address, phones, names on the row; keep BVN/NIN ciphertext + blind indexes; `pii_purge_after = anonymised_at + 5 years`; freeze the Anchor account (`freezeReason: OTHER`); rows without an account go `frozen` (`account_closed`) so the machine stops | Spec 14 (CBN AML 5 years); Anchor has no close API |

## What's involved
| Area | Files |
|---|---|
| Schema | `alembic/versions/202612020001_anchor_accounts.py` (down `202611270001`), `app/db/models/anchor_account.py`, `user.py`, `kyc_record.py`, `otp.py` |
| Anchor client | `app/integrations/anchor/client.py`, `fake.py`, `schemas.py`, `errors.py` |
| State machine | `app/services/anchor_account_service.py`, `app/core/pii_access.py`, `app/schemas/anchor_account.py` |
| KYC | `app/services/kyc_service.py`, `app/schemas/kyc.py`, `app/api/v1/endpoints/kyc.py` (`/kyc/config` gains `anchor_enabled`), `app/integrations/dojah/*`, `app/middleware/error_handler.py`, `app/core/sentry_setup.py` |
| Events + jobs | `app/services/anchor_events.py`, `app/api/v1/endpoints/webhooks.py` (registry), `app/workers/tasks/anchor_tasks.py` (`open_anchor_account`, `sweep_anchor_accounts` every 2 min), `app/workers/tasks/account_tasks.py` (`purge_expired_pii` daily 03:30 UTC), `app/workers/celery_app.py` |
| App API | `GET /api/v1/account/bank`, `POST /api/v1/account/bank/phone/start`, `POST /api/v1/account/bank/phone/confirm` (`app/api/v1/endpoints/anchor_account.py`) |
| Admin | user detail `anchor` block (masked BVN), `GET /api/v1/admin/anchor/accounts?status=` (`app/services/admin_service.py`, `app/api/v1/endpoints/admin.py`) |
| Notification | `NotificationEvent.anchor_account_opened` (push + email) |

## Verification
- TDD per task, task-scoped spec + quality reviews; Opus reviews of Tasks 4 (PII) and 6 (OTP/auth) plus one Opus whole-branch review; all review rounds and rulings in the ledger.
- Local: `ruff check app tests` clean; touched test files only (CI runs the full suite); migration upgrade/downgrade/upgrade on a scratch Postgres 16.
- Sandbox probes A to G against Anchor (captures in the research folder).
- **Not yet verified live:** the staging journey (after merge), KYC rejection and `phone_reverify` paths (sandbox approves mismatches), `accountNumber.created` payload shape, 412 KYC-required body, Anchor phone-update idempotency after a timeout, rate limiting in the running app.

## Operate / roll back
- Enable on staging only: `ANCHOR_ENABLED=true` (Adebayo edits `.env.staging`). Off = today's behaviour (no new required fields, sweep and tasks return early, POSTs 409 `anchor_disabled`, `GET /account/bank` returns `{"enabled": false}`).
- Turning the flag on changes the BVN step: an app build that does not send `id_number` (and missing DOB, gender, address) gets 422 `PROFILE_INCOMPLETE` at BVN start; KYC records started before the flip fail `id_missing` at confirm (the user retries); if Dojah's record lacks the full BVN, the last 2 digits of `masked_id` are compared instead, so check one staging confirm before telling testers.
- Error codes are UPPER_SNAKE (`PROFILE_INCOMPLETE`, `NOT_IN_PHONE_REVERIFY`, `ANCHOR_DISABLED`, `ACCOUNT_BUSY`, `ANCHOR_UNAVAILABLE`, OTP codes shared with auth such as `INVALID_OTP`, `OTP_EXPIRED`); KYC record failure reasons stay lowercase (`id_mismatch`, `id_missing`, `bvn_in_use`, `nin_in_use`, `phone_update_refused`). `GET /account/bank` carries `bvn_step_available` for the app's "Get your account number" button.
- Freezing on deletion runs only while `ANCHOR_ENABLED` is on: if the flag is turned off after accounts exist, anonymised users' accounts stay unfrozen until it is back on.
- A user who deletes the account and returns within 5 years fails BVN with `bvn_in_use` (AML retention, spec 14).
- Stuck rows (`kyc_error` past the last attempt, `phone_reverify` with an unusable BVN phone, `kyc_rejected`) are fixed with SQL until an admin reset action exists (follow-up).
- Watch logs for `anchor_account_stuck`, `anchor_freeze_failed`, `anchor_bvn_mask_failed`.
- Roll back: flag off first; then revert the PR. The migration downgrade deletes `bvn_phone` OTP rows, drops the table and columns (loses stored ciphertext) and leaves the `bvn_phone` enum value.

## Follow-ups
- Device smoke on staging with a build that has the new screens: the real Dojah selfie with the BVN step, and what Dojah sandbox returns (full BVN for L1, a phone for the precheck: lead condition C2, still unknown).
- Still not verified live (FE guide table): `kyc_rejected`, `phone_update_refused`, `needs_phone_input`, `id_mismatch`, `id_missing`, the push.
- Admin "reset to customer_pending" action for stuck rows; admin id in the BVN audit line (before production).
- Restore the "receive money" line in the account-opened email in phase 3.
- Deferred minors (ledger list): backoff on account/number errors; a bad stored BVN phone gives an unfixable 422; freeze retry has no cap.
