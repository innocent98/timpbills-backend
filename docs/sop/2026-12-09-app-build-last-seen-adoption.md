# SOP: last seen app build, adoption count and the update warning (finding h) (2026-12-09)

> Status: PR open against `develop` (branch `feature/app-build-last-seen`). Parts 1, 2 and the runbook are in; part 3 (the `app_update` notice kind) waits for PR #87 (`--user-id` on the same script) to merge. Production unchanged until the next develop to main release.

## What shipped
| Part | What | State |
|---|---|---|
| 1 | The auth gate records each user's last app build, platform and time (`users.last_seen_app_build`, `last_seen_app_platform`, `last_seen_at`), at most once an hour per user | in the PR |
| 2 | `scripts/app_build_adoption.py`: read only totals of active users by platform and build bucket, with a go/no-go line against 5% | in the PR |
| 3 | `app_update` notice kind in `scripts/send_anchor_notices.py`: one push + email, then one reminder | after #87 merges |
| 4 | Runbook Stage 2b (the sequence) and the draft R1 store release note | in the PR |

## Why
Store builds at or before 1.2.7+10 send no `X-App-Version` header. When `min_app_build_*` is raised they get a 426, which their app shows as "We are confirming your payment... do not pay again" and then blocks retries offline. That screen cannot be changed from the server or by a new build, so those users must be told elsewhere before the minimum goes up. The backend also had no per-user build, so it could neither target "users still on an old build" nor measure adoption to know when raising is safe. Adebayo (2026-12-09): store release note, push and email; defaults approved 13:50 WAT: 7 days lead, reminder at 3, go when under 5% of last 30 day active users are still pre-R1 or 14 days after both stores carry R1. Plan: `timp/docs/ledgers/2026-12-10-anchor-phase7-cutover/finding-h-plan.md`.

## How
**Recording** (`app/services/app_build_tracker.py`, called from `get_current_user` in `app/api/deps.py`):
- `get_current_user` already loads the user row, so the decision "write or not" is made from that row: write when `last_seen_at` is NULL or older than 1 hour, or when the parsed build or the platform differs from the stored one. No extra read on any request. One small `UPDATE` plus commit at most once an hour per user (or on a change).
- A missing or unparseable `X-App-Version` is stored as a NULL build with a fresh `last_seen_at`: an active pre-R1 build. Platform is stored only if it is `ios` or `android` (case and spaces ignored); pre-R1 apps send none, so their platform is NULL.
- Best effort: any error is logged (`app_build_tracker: could not record last seen build`), the session is rolled back and the request carries on. A failing write never fails or slows a request beyond the failed attempt.
- Only authenticated requests that reach the end of `get_current_user` record. A rejected token, a disabled account or a missing user records nothing.
- Build parsing reuses `app_version_gate.parse_build`, so the gate and the tracker agree on what counts as missing.

**Why not a Redis or in-process cache for the hourly limit:** the stored `last_seen_at` is the limit, so it holds across workers and restarts and needs no second store. Rejected: an extra Redis round trip per request.

**Trade-off, multi-device users:** a user with two phones on different builds who alternates in under an hour causes a write per switch (the build "changed"). That is one tiny UPDATE and rare. The recorded build is the build of the most recent change, not the maximum.

**Commit on the request session:** the write commits the request's own session after the user is loaded and before the route runs. Nothing else has written by then (auth only reads). After the commit the user instance is expired, so the first attribute read refetches once; this happens only on the hourly write.

**Adoption script:** counts `last_seen_at` in the last 30 days, live users only (not deleted, `is_active`), grouped by platform (`ios`, `android`, `unknown`) and bucket (`pre_r1`, `r1_plus`, `below_target`). `blocked = pre_r1 + below_target` is what a raise would lock out; GO means `blocked / active < threshold` (default 5%, exactly 5.0% is NO-GO; zero active users is NO-GO). It never prints ids, emails or phone numbers.

## What's involved
| Path | Change |
|---|---|
| `app/db/models/user.py` | three nullable columns, index on `last_seen_at` |
| `alembic/versions/202612110001_user_last_seen_app_build.py` | adds the columns and `ix_users_last_seen_at`; one head, down revision `202612100002` |
| `app/services/app_build_tracker.py` | `record_last_seen`, `RECORD_INTERVAL` |
| `app/api/deps.py` | `get_current_user` reads `X-App-Version` / `X-App-Platform` and calls the tracker |
| `scripts/app_build_adoption.py` | the adoption count |
| `docs/deployment/anchor-cutover-runbook.md` | Stage 2b sequence, draft R1 store release note, flag order and step 2.9 changed so the minimum is not raised before warning users |
| tests | `tests/services/test_app_build_tracker.py`, `tests/api/test_last_seen_app_build.py`, `tests/scripts/test_app_build_adoption.py` |

No new endpoint and no response shape change, so no FE guide. The mobile app sends the headers already (R1).

## Verification
- TDD: each test file was run red first (module missing), then green. Tracker and API tests: 18 passed. Adoption script tests: 9 passed. Bounded neighbours (logout, credential change revocation, min app version, biometric API): 100 passed. `ruff check` clean on touched files; `mypy` clean on the new service. CI runs the full suite.
- Migration on a scratch Postgres (local Homebrew instance, Docker daemon was off): `alembic upgrade head`, `downgrade -1` (columns gone), `upgrade head` again (three columns and the index back). `alembic heads` shows one head. `alembic check` still reports older drift on other tables; nothing about `last_seen_*`.
- Not exercised live: no staging capture of the recorded columns yet (it needs this branch deployed to staging).

## Operate
- Deploy: migration runs with the normal release; the columns are nullable so the old code keeps working during the rollout. Recording starts when the new code serves requests.
- Early numbers mislead: a user appears only after opening the app on the new code, so `active_total` grows for days and the 30 day window is complete only 30 days after deploy. Wait for `active_total` to plateau before trusting the percentage.
- Run: `docker compose exec -T api python scripts/app_build_adoption.py --target-build 11`.

## Roll back
Revert the PR; the columns can stay (harmless, nullable). To drop them: `alembic downgrade -1` (drops `ix_users_last_seen_at` and the three columns, data is lost, nothing else reads it).

## Follow-ups
- [ ] Part 3: `app_update` notice kind after #87 merges (the runbook steps 2b.4 and 2b.5 depend on it).
- [ ] Capture a staging response with the columns populated once deployed.
- [ ] Android old-build behaviour of the 426 is still unverified (phase 7 follow-up).
