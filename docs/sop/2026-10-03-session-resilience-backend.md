# Session resilience (backend): refresh reuse interval, rate-limit fixes, receipt customer name

## What shipped
Branch `fix/session-resilience` (unpushed, no PR yet), three changes from
`docs/superpowers/specs/2026-10-03-session-resilience-and-token-receipt-design.md`
("Backend changes"):
1. **C. Refresh rotation reuse interval** for `/auth/refresh` and `/auth/pin-login`.
2. **F. Rate limiting:** standard 429 envelope, per-user `/auth/pin-login` bucket,
   scoped forwarded-IP trust so the real client IP reaches the limiter.
3. **Electricity receipt data:** `customer_name` copied into `tx.meta`.

Commits: `git log --oneline develop..fix/session-resilience`.

## Why
- Users were bounced to full phone+password login on glitches. One server-side
  cause: a refresh whose response was lost (weak signal) was retried with the
  now-rotated-out token, which looked like replay and ran `revoke_all`, killing
  every session. Also, the old token was revoked *before* the new pair was saved,
  so a Redis/DB failure mid-way burned the only valid token.
- Rate limiting keyed on `request.client.host`. Behind host nginx -> Docker bridge
  the peer is the bridge gateway (172.x.0.1), and gunicorn's default
  `forwarded_allow_ips` (127.0.0.1) ignores `X-Forwarded-For`, so every user
  shared one IP bucket. 429s also used slowapi's plain-string body, which mobile
  cannot classify.
- The electricity receipt needs the customer name, which only exists in the
  5-minute meter-validation cache.

## How
**C. Reuse interval.** On a successful rotation the new pair is cached as JSON at
`refresh_grace:{user_id}:{old_jti}` (`SET NX`, TTL `REFRESH_REUSE_GRACE_SECONDS`,
default 60, `0` disables). When the presented jti is not valid:
- grace entry present AND its cached refresh jti is still live -> return the cached
  pair (after the user lookup + `tokens_revoked_at` check, and for pin-login after
  the full PIN verification and lockout accounting);
- otherwise the old behaviour: `revoke_all` + `INVALID_TOKEN`.

Order is now: user lookup + `tokens_revoked_at` -> mint -> save new jti -> claim
grace -> revoke old jti (`commit_rotation`). Concurrent duplicates: `SET NX` picks
a winner; the loser revokes its own new jti and returns the winner's pair, so one
live refresh jti remains. `RedisTokenStore.revoke_all` also deletes
`refresh_grace:{user_id}:*`, which covers logout-everywhere, password change/reset,
phone change, account deletion and admin disable (all call `revoke_all`).
Rejected: a client-side retry only (does not fix lost responses on first try);
returning a cached pair whose refresh jti was already rotated again (hands out a
dead token).

**F. Rate limiting.**
- 429 handler in `app/middleware/error_handler.py`:
  `{success:false, data:null, error:{code:"RATE_LIMITED", message, details:{retry_after_seconds}}, request_id}`
  plus a `Retry-After` header (computed from slowapi window stats; `details` is
  `null` if that cannot be computed). Replaces slowapi's default handler in `main.py`.
- `/auth/pin-login` is keyed `pin-login:{sub}` where `sub` comes from the
  **verified** refresh token (signature, expiry, `typ=refresh` via `decode_token`);
  anything else falls back to IP. An unverified decode was rejected in review:
  a forged token carrying a victim's `sub` could exhaust the victim's bucket.
  The key is set by the `pin_login_bucket` dependency because slowapi key
  functions are sync and cannot read the request body.
- Forwarded IPs: `TRUSTED_PROXY_IPS=127.0.0.1,::1,172.16.0.0/12` in
  `docker-compose.prod.yml` (env-overridable); image default loopback-only.
  Read by `app/core/gunicorn_worker.py`, not gunicorn: gunicorn 23 rejects
  CIDRs in `FORWARDED_ALLOW_IPS` (this crash-looped staging on 2026-10-12, see
  `2026-10-12-gunicorn-trusted-proxy-cidr.md`).
  **Why not `*`:** the API port is published on all interfaces
  (`"${API_PORT:-8000}:8000"` = 0.0.0.0, and Docker bypasses ufw), and under `*`
  uvicorn takes the LEFTMOST `X-Forwarded-For` entry, which a client can forge
  because nginx uses `$proxy_add_x_forwarded_for` (appends). With a scoped list
  uvicorn takes the rightmost untrusted hop, i.e. what nginx appended. Direct
  external hits to the published port keep their public source IP (DNAT), which is
  not in the list, so their XFF is ignored.

**Receipt.** `BillService.purchase_electricity` reads
`bill_validate:meter:{user_id}:{service_id}:{meter_number}` before debiting and
sets `meta["customer_name"]`. Miss, Redis error, or corrupt entry -> skipped with
a warning, purchase proceeds. The address is never stored.

## What's involved
| Area | Files |
|---|---|
| Grace + store | `app/services/token_store.py` (`claim_grace`, `get_grace`, `commit_rotation`, `load_grace_pair`, `revoke_all`), `app/services/auth_service.py` (`refresh`, `_load_user_or_raise`), `app/services/pin_service.py` (`pin_login`), `app/core/config.py` (`REFRESH_REUSE_GRACE_SECONDS`) |
| Rate limit | `app/core/limiter.py` (`pin_login_key`, `pin_login_bucket`), `app/api/v1/endpoints/auth.py`, `app/middleware/error_handler.py`, `app/main.py` |
| Infra/docs | `docker-compose.prod.yml`, `Dockerfile` (prod stage ENV), `docs/deployment/DEPLOYMENT_GUIDE.md` |
| Receipt | `app/services/bill_service.py` (`_cached_meter_customer_name`) |
| Tests | `tests/api/test_refresh_reuse_interval.py`, `tests/api/test_rate_limit_envelope.py`, `tests/services/test_bill_service_electricity.py`; updated for the new semantics: `tests/api/test_refresh_token.py`, `tests/services/test_auth_service_refresh_replay.py`, `tests/e2e/test_auth_full_flows.py` |

No migration. New Redis keyspace: `refresh_grace:{user_id}:{old_jti}`.
Behaviour change for mobile/FE: a duplicate refresh within 60s now returns 200 with
the same pair instead of 401; 429 bodies now carry `error.code = RATE_LIMITED`.

## Verification
TDD (tests red first). Local reproduction of `ci.yml`: `ruff check app tests`
clean; `ruff format --check` and `mypy app` are `continue-on-error` in CI and fail
repo-wide at baseline (241 files / ~523 errors); no new mypy errors in touched
files; full `pytest` results in the hand-back report. Tests cover: duplicate and
concurrent refresh -> same pair/one live jti; replay after window -> `revoke_all`;
replay after `revoke_all` / password reset / `tokens_revoked_at` -> `INVALID_TOKEN`;
failure while saving the new pair does not burn the old token (refresh and
pin-login); pin-login grace replay still verifies PIN and counts attempts; 429
envelope + `Retry-After`; per-sub bucketing; forged token cannot consume a
victim's bucket; scoped trust ignores a forged leftmost XFF.
Not verified live: real nginx -> Docker peer address (assumed bridge gateway in
172.16.0.0/12).

## Operate / roll back
- Deploy: pull the compose change; the API container gets `TRUSTED_PROXY_IPS`.
  After deploy, call the API from a mobile-data phone and confirm the access log
  shows the caller's public IP, not `172.x.0.1`. If the Docker bridge uses a range
  outside 172.16.0.0/12 (e.g. 192.168.x), set `TRUSTED_PROXY_IPS` in the env file
  to include it (never `*`).
- Disable the grace without a deploy-time code change: `REFRESH_REUSE_GRACE_SECONDS=0`.
- Roll back: revert the commits; grace keys expire on their own (60s).
- API port is now published on loopback only (`"127.0.0.1:${API_PORT:-8000}:8000"`).
  It was on 0.0.0.0, which bypassed ufw and let docker-proxy present the bridge gateway
  as the peer, so a direct hit could forge `X-Forwarded-For` (found by the security review).
  After deploy, confirm from outside the host: `curl -m 5 http://<server-ip>:8000/api/v1/health`
  must time out or be refused, while `https://<api-domain>/api/v1/health` still answers.

## Follow-ups
- [ ] Verify the real forwarded IP on staging after deploy.
- [x] Bind `API_PORT` to 127.0.0.1 in `docker-compose.prod.yml` (done 2026-10-03).
- [ ] Mobile side (spec A, B, D, E, G, H) and share/receipt UI are separate work.
- [ ] Grace-cached pair sits in Redis for 60s (refresh JWTs, same trust as the
      refresh keyspace); acceptable, noted for the security review.
