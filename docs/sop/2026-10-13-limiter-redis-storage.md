# SOP: rate-limit counters moved to shared Redis (2026-10-13)

## What shipped
The slowapi `Limiter` in `app/core/limiter.py` now stores counters in Redis
(`settings.REDIS_URL`) instead of per-process memory. Branch
`fix/limiter-redis-storage` -> `develop` (PR linked from the branch).

## Why
Pre-existing gap. With the default in-memory storage each gunicorn worker kept
its own counters, so the effective limit was `limit x workers` (the biometric
guide already noted "per-worker limiter"). Money, OTP and auth endpoints were
looser than their declared limits and a client could spread attempts across
workers.

## How
| Piece | Decision |
|---|---|
| `build_limiter(storage_uri=None, key_prefix="")` | Factory so the wiring is testable. Resolution order: explicit arg, `RATELIMIT_STORAGE_URI`, `REDIS_URL`. |
| `Settings.RATELIMIT_STORAGE_URI` (new, optional) | Unset in every real environment, so prod/staging use `REDIS_URL`. Exists so tests can opt out of Redis. |
| `tests/conftest.py` | `os.environ.setdefault("RATELIMIT_STORAGE_URI", "memory://")` before app import. Tests keep isolated in-process counters; no leakage into the shared test Redis, and the existing `limiter.reset()` / `limiter.enabled` fixtures behave as before. |
| Redis outage | Not swallowed (slowapi default). Redis is already a hard dependency (token store, idempotency, PIN lockout), so failing closed matches the rest of the stack. Rejected: `swallow_errors=True` (silently disables brute-force protection during an outage). |
| Sync client | `limits` uses the sync redis client; one sub-millisecond round-trip per limited request. Accepted. |

## What's involved
- `app/core/limiter.py` (factory + `limiter = build_limiter()`)
- `app/core/config.py` (`RATELIMIT_STORAGE_URI`)
- `tests/conftest.py`, `tests/core/test_limiter_storage.py`

No migration, no new env var required in deployments.

## Verification
- `tests/core/test_limiter_storage.py`: app limiter honours the setting; unset falls back to a Redis storage; two limiter instances (two "workers") sharing one Redis spend a single budget (needs Redis, runs in CI).
- Full suite green locally against Postgres 15 + Redis 7, ruff clean, mypy/format error counts unchanged.

## Operate / roll back
Counters appear in Redis under the `LIMITER/` prefix and expire with their window. Rollback: revert the commit (back to per-worker memory) or set `RATELIMIT_STORAGE_URI=memory://` as an emergency switch.

## Follow-ups
- `/me`-style 429 `Retry-After` values now come from Redis window stats; verify on staging after deploy with a burst against an auth endpoint.
