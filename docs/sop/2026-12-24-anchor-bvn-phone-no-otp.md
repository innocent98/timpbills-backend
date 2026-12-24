# Send Anchor the BVN's own phone, no code step for the user

**Shipped:** branch `fix/anchor-bvn-phone-no-otp` (2026-12-24), PR to `develop`.

## Why
The second live user was stopped on "Confirm your phone: we will text a code to the phone linked to your BVN". That screen is ours, not Anchor's. Anchor's docs (individual customer KYC guide) only say the name and phone given when the customer is created must match the BVN record. Our precheck (L3a) compared the BVN phone with the login phone and, on a mismatch, made the user prove they control the BVN phone with an OTP. Many Nigerians no longer hold their BVN phone, so they could never pass. The owner's own account skipped the step only because his BVN phone equals his login phone. Anchor's sandbox approves phone mismatches, so the real rule was never observed live.

## How
- **At customer creation:** the phone sent to Anchor is `kyc_phone`, else the BVN phone (when the BVN record has one), else the login phone.
- **At verify:** if the BVN phone differs from the phone on file, call `update_customer_phone` with the BVN phone (Anchor allows this only before KYC is submitted), record it in `kyc_phone`, then verify. `AnchorKycAlreadySubmitted` on the update is ignored and the verify goes on; any other Anchor error is a `kyc_error` retry (`update_phone_failed status=...`), never a rejection.
- **Rows already parked at the code screen by our precheck** (status `phone_reverify`, no `rejection_reason`, BVN phone known) are picked up by the 2 minute sweep and resume by themselves, with no action from the user.
- **Unchanged:** the login phone never changes. If Anchor itself rejects for phone (`rejection_reason` set), or the BVN record has no phone, the row stays in `phone_reverify` and the existing OTP screen and endpoints (`/account/bank/phone/start`, `/phone/confirm`) still work.

Decision (Adebayo, 2026-12-24): drop the OTP. The selfie check against the BVN photo is the ownership proof; the BVN phone is only a contact number on Anchor's customer record. Rejected: keeping the OTP behind a setting (nobody would use it), and sending the login phone (would fail Anchor's documented match).

## What's involved
- `app/services/anchor_account_service.py`: `_bvn_phone`, `_create_customer`, `_verify`, `_handler`, `_resume_after_phone_precheck`; `phone_reverify` removed from `_NO_ACTION` (the handler decides).
- `app/workers/tasks/anchor_tasks.py`: sweep includes `phone_reverify` rows that are ours to resolve.
- Tests: `tests/services/test_anchor_account_service.py` (the old "mismatch goes to reverify" case replaced; 5 new/changed cases), `tests/workers/test_anchor_sweep.py` (1 new).
- No migration, no setting, **no app (FE) change**: the app already treats `phone_reverify` as an optional detour and polls the status. It now simply sees it less often. `docs/fe-integration-guide-anchor-accounts.md` carries a note.

## Verification
Touched tests: account service, sweep, activate-existing, account endpoints, admin block, anchor tasks (167 passed). `ruff check` clean, touched files formatted. mypy left to CI. **Not verified live:** needs a real BVN whose phone differs from the login phone, on production after release.

## Operate / roll back
Backend only. After release the second user's parked row resumes within about 2 minutes. Roll back by reverting the PR; rows then park at the code screen again.

## Follow-ups
- Watch the first mismatched BVN go through on production: what Anchor does with a phone it did not get at sign up is still unobserved.
- BVN records with no phone still need the typed phone and code. How often Dojah returns no phone is unknown.

## Released and what the first live runs showed (2026-12-25)
Released to production as PR 228 (`9a3834d6`), deploy green, health 200. Two real users went through it:

| Check | Second user (`6a573b31`, BVN phone equals login phone, hand made Anchor customer from 1 Dec linked by SQL) | Third user (`7013b34a`, BVN phone differs from login phone) |
|---|---|---|
| Our row | `active`, 9 Payment Service Bank number | `kyc_rejected`, reason `rejected` (Anchor gave no detail) |
| Anchor verification | TIER_1 `approved` (BVN item approved) | TIER_1 `rejected` (BVN item rejected, no reason text) |
| Customer phone at Anchor equals BVN phone | yes | yes (our phone update worked) |
| Name at Anchor matches Timpbills name (token check) | yes | yes |

- **Account numbers arrive by themselves for accounts our code opens.** Second user: KYC submitted 23:20:01 UTC, deposit account created 23:20:07, account number entry `ACTIVE` created 23:20:11, no dashboard click. Only the account Anchor staff made by hand on 22 Dec had no number. (Assumes nobody pressed the dashboard button in those 4 seconds.)
- **Open question, not a bug yet:** the third user was rejected with the BVN phone already on the Anchor customer, but only after we *updated* the phone (the customer was created earlier, with the login phone). Anchor's guide says the phone given at customer creation must match the BVN. Hypothesis, unproven: the check uses the creation-time phone, so an update does not count. New users are not affected by this hypothesis: the BVN phone is known before the customer is created, so it is sent at creation. Other possible causes: date of birth, gender or name spelling against the BVN record.
- **How the second user was unblocked:** their new customer was rejected `bvn_in_use` because the same person already had a hand made customer from 1 Dec. A one-off script (dry run first, then apply) linked their row to that customer and restored the original email. No code path links customers automatically, on purpose.

## Follow-ups (added 2026-12-25)
- Third user: get Anchor's reason for the rejection (customer id from the row), or retry with a fresh customer created with the BVN phone from the start, which also tests the new-user path.
- Each rejected verification may be a paid KYC check: confirm pricing with Anchor before repeated retries.

