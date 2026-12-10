# SOP: BVN-locked profile fields (UI gap 19)

## What shipped
After BVN verification, the profile name and the BVN gender are fixed.
- `PATCH /auth/me` refuses changes with one 409 code per field.
- `/auth/me` gains an `identity` block (`verified`, `source`, `legal_name`, `locked_fields`).
- A BVN pass copies the BVN legal name and gender into the profile.

Branch `feature/identity-lock`, PR to `develop` (number in the checklist). No migration, no setting.

## Why
Adebayo's decision on 2026-12-09, relayed by the lead: "Lock it (A)", meaning the profile name is the BVN legal name, with no preferred name.
- The redesigned Personal information screen shows BVN-verified fields as locked. The API had no way to say which fields were locked, and it allowed editing the name and gender after verification.
- An edited name after KYC is an AML gap: the name on receipts and emails could differ from the verified identity, which is already what P2P recipients see.

## How
- **One rule module**, `app/services/identity_lock.py`. `/auth/me`, `PATCH /auth/me` and the KYC write-through all use it, so they cannot drift.
  - **verified** = `kyc_level` tier 2 or above. A BVN pass sets tier 2 (`kyc_service._TIER_AFTER_PASS["bvn"]`); tier 3 comes after.
  - **full_name**: locked when verified.
  - **gender**: locked when verified and the BVN record gave a gender (the Anchor row's `gender`).
  - **date_of_birth**: the existing rule, unchanged. Locked from tier 1 once set, because betting's 18+ check reads it. This is stricter than BVN, and the existing `DATE_OF_BIRTH_LOCKED` code and message are kept byte for byte.
  - **address**: never locked.
- **Legal name** is derived at read time from the BVN identity a pass stores on the Anchor row (`first_name`, `middle_name`, `last_name`), in title case. It is not stored a second time.
  - It is absent for users whose BVN passed outside the Anchor rollout gate: that path stores nothing (`kyc_service`, `test_bvn_started_outside_gate_passes_on_todays_path`).
  - Those users are still verified, so their name is still locked, and `legal_name` is `null`.
- **PATCH.** `check_update` raises on the first locked field whose value would change, in the order full_name, date_of_birth, gender. The endpoint maps that to 409 `{code, message}`. The whole request is refused, so nothing is half-applied. Sending a locked field with its current value is allowed, so a full-form save works.
- **Write-through on a BVN pass** (`kyc_service._store_verified_id`): after the BVN identity is stored, `user.full_name` is set to the legal name and `user.gender` to the BVN gender, each only when the BVN gave one. This applies going forward only. A re-verification of the same BVN keeps what is stored (the existing early return).

Rejected:
- a separate `legal_name` column (it duplicates the Anchor row);
- a "preferred name" (decision A);
- locking at tier 1 (tier 1 is phone verification, not identity).

## What's involved
| Area | Path |
|---|---|
| Rule | `app/services/identity_lock.py` |
| `/auth/me`, `PATCH /auth/me` | `app/api/v1/endpoints/auth.py` (`_build_me_response`, `patch_me`) |
| Schema | `app/schemas/user_update.py` (`IdentityOut`, `UserResponse.identity`) |
| BVN write-through | `app/services/kyc_service.py` (`_store_verified_id`) |
| Counts report | `scripts/report_identity_name_mismatch.py` |
| Backfill (one-off) | `scripts/backfill_identity_name.py`, `tests/scripts/test_backfill_identity_name.py` |
| Tests | `tests/api/test_identity_lock.py`, `tests/services/test_kyc_service_bvn_capture.py` (2 added), `tests/scripts/test_report_identity_name_mismatch.py` |
| Captures, FE guide | `scripts/capture_identity_lock.py`, `docs/captures/identity-lock/`, `docs/fe-integration-guide-identity-lock.md` |

## Verification
- TDD: 9 API tests and 2 KYC tests, red before green.
- 2 tests for the report: buckets, and output that is counts only.
- 23 existing test files touching `/auth/me`, the DOB lock or KYC confirm (285 tests) pass with the change.
- Live captures (10 calls) against local uvicorn, with PLACEHOLDER BVN names set in the scratch DB.
- The report script ran against the same scratch DB.
- Backfill: 6 tests (dry run writes nothing, apply per bucket, gender-only change, rerun is a no-op, one failing user does not stop the rest, output has no PII), on scratch Postgres.
- Not live: the Dojah round trip that triggers the write-through (covered by the KYC tests).

## Existing users: one-off backfill (decided)
Users verified before this change kept their typed `full_name`, now locked, and `legal_name` shows the BVN name.

**Decision.** Adebayo approved overwriting names on **staging only** ("Yes, on staging", 2026-12-10, relayed by the lead). **Production is not approved**: do not run `--apply` there without his word.

**Counts first** (read only, counts only):

    poetry run python scripts/report_identity_name_mismatch.py

Staging on 2026-12-10: verified 4, matches 0, same_words 0, differs 1, no_bvn_name 3, gender_differs 0.

**Backfill** (`scripts/backfill_identity_name.py`, branch `fix/identity-name-backfill`):

    poetry run python scripts/backfill_identity_name.py            # dry run: counts, writes nothing
    poetry run python scripts/backfill_identity_name.py --apply    # writes

| Bucket | What `--apply` does |
|---|---|
| `name_matches` | nothing |
| `name_same_words` | `full_name` set to the BVN name, silently (same person, formatting only) |
| `name_differs` | `full_name` set to the BVN name, plus one inbox row: event `profile_name_updated`, title "Profile updated", body "Your profile name now matches your BVN". Hand the count (not the list) to compliance: a different name can be a nickname or someone else's BVN. |
| `no_bvn_name_stored` | nothing: no BVN name to copy. The name stays as typed and locked; changes go through support. |
| `gender_differs` | `gender` set to the BVN gender (lower case, as the profile stores it), in the same transaction as the name. A gender-only change is silent. |

- **Scope:** verified users (tier 2 or above), not anonymised. The bucket rule is the report's `classify()`, imported, so the two cannot disagree.
- **Name format:** the same `legal_name_from_parts` (title case) the BVN write-through uses, so a fixed user reads as `name_matches` afterwards.
- **One transaction per user**, re-checked under a row lock (`SELECT ... FOR UPDATE`). A user anonymised or downgraded between the scan and the fix is skipped. A failing user is rolled back, counted in `failed`, and the run goes on; the exit code is 1 when `failed` is not 0.
- **Idempotent:** a rerun writes nothing and sends no second inbox row (every fixed user now classifies as `name_matches` with a matching gender).
- **Output:** `mode:` plus the counts `verified_users`, the five buckets, `names_set`, `genders_set`, `inbox_sent`, `failed`. No names, ids, BVNs or phone numbers; exceptions are counted, never printed.
- **Inbox only, no push or email.** The app's inbox list shows the row. Its `reference` is null and the event is not in the app's deep-link map, so tapping it opens no screen (mobile `push_deep_link.dart`: unknown event or no reference gives no route).
- **Rejected:** fixing names on sign-in (slow, never reaches users who do not sign in, hard to audit).

## Operate / roll back
No settings. The backfill has no automatic undo: it overwrites `full_name` and `gender` (the old typed value is not kept), so take the dry-run counts first. Roll back the lock itself by reverting the PR: the name and gender become editable again, and `identity` disappears from `/auth/me`. Names written by the BVN write-through stay as they are, which is harmless.

## Follow-ups
- Staging: the lead merges, then runs the dry run and `--apply` there. Production: counts not yet run; `--apply` needs Adebayo's word.
- A support tool to change a locked name with an audit row (today: a DB change by ops).
- Users who reach an Anchor account through the L5 path get their BVN names from that path; check on staging that `legal_name` fills for them.
