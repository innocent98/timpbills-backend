# SOP: gunicorn crash on CIDR trusted-proxy list (staging, 2026-10-12)

## What shipped
Trusted-proxy list moved from gunicorn's `FORWARDED_ALLOW_IPS` to our own
`TRUSTED_PROXY_IPS`, applied to uvicorn by a small worker subclass
`app/core/gunicorn_worker.py::TrustedProxyUvicornWorker`. Branch
`fix/gunicorn-forwarded-cidr` → `develop`.

## Why
PR #28 (session resilience, merged to `develop` as `b4ec2b5`) set
`FORWARDED_ALLOW_IPS=127.0.0.1,::1,172.16.0.0/12` in `docker-compose.prod.yml`.
The staging deploy (CD run 38316416205) then failed its health check: the API
container crash-looped with

```
Error: '172.16.0.0/12' does not appear to be an IPv4 or IPv6 address
```

Root cause: gunicorn 23.0.0 reads `FORWARDED_ALLOW_IPS` as its own
`--forwarded-allow-ips` setting and validates each entry with
`ipaddress.ip_address()`, which rejects networks. uvicorn 0.32's proxy-headers
middleware accepts CIDRs, but with `-k uvicorn.workers.UvicornWorker` gunicorn
parses the value first, so the master dies before uvicorn ever sees it.
Tests run the ASGI app without gunicorn, so CI stayed green.

Prod was never affected: the change had not reached `main`.

## How
- `TrustedProxyUvicornWorker` sets `CONFIG_KWARGS["forwarded_allow_ips"]` from
  `TRUSTED_PROXY_IPS` (default `127.0.0.1,::1`). `UvicornWorker` applies
  `CONFIG_KWARGS` after gunicorn's value, so uvicorn gets the CIDR list and
  gunicorn keeps its loopback default (unused for ASGI).
- Trust semantics are unchanged from PR #28: loopback + Docker bridge range,
  never `*`; uvicorn takes the rightmost untrusted `X-Forwarded-For` hop.
- Rejected: pinning a compose network subnet and listing the gateway IP
  (gunicorn would accept it), because staging and prod share one compose file
  under different project names, so the gateway differs per stack and drifts
  if a network is recreated.

## What's involved
| File | Change |
|---|---|
| `app/core/gunicorn_worker.py` | New worker subclass |
| `docker-compose.prod.yml` | `command` uses the new worker; env `TRUSTED_PROXY_IPS` replaces `FORWARDED_ALLOW_IPS` |
| `Dockerfile` | Runtime CMD uses the new worker; `ENV TRUSTED_PROXY_IPS="127.0.0.1,::1"` |
| `tests/core/test_gunicorn_worker.py`, `tests/core/_client_ip_app.py` | Boot real gunicorn with the worker and assert resolved client IPs |
| `tests/api/test_rate_limit_envelope.py` | Static guard: compose/Dockerfile use the worker and never set gunicorn's `FORWARDED_ALLOW_IPS` |
| Docs | SOPs `2026-10-03-session-resilience-backend.md`, `2026-10-03-api-port-loopback.md`, `docs/deployment/DEPLOYMENT_GUIDE.md` |

Note: the compose `command:` overrides the Dockerfile CMD, so both must name the
worker. The encrypted staging and production env files set neither variable.

## Verification
- Reproduced: `gunicorn.config.Config().set("forwarded_allow_ips", "127.0.0.1,::1,172.16.0.0/12")`
  raises the same error as staging; uvicorn's `_TrustedHosts` with the same list
  trusts `172.18.0.1` and not `8.8.8.8`.
- New tests boot real gunicorn (1 worker) and pass:
  - CIDR list boots; peer 127.0.0.1 trusted; `X-Forwarded-For: 6.6.6.6, 41.58.1.2`
    resolves to `41.58.1.2` (forged leftmost entry ignored).
  - Peer not in the list: XFF ignored, client stays `127.0.0.1`.
  - Variable unset: loopback default applies.
- Local CI reproduction (ruff, alembic, full pytest) before push.
- After merge (#29, `62f7d24`): staging CD run 38319430979 green including the
  staging API E2E job; `/api/v1/health` 200; container `Up (healthy)` on image
  `62f7d24`.
- Client IP live on staging (2026-10-13): a request sent with a forged
  `X-Forwarded-For: 6.6.6.6` was logged with the caller's public IP, not `6.6.6.6`
  and not `172.x`. Staging DNS points at the VPS directly (no CDN), so that IP is
  the real caller. The only `172.18.0.1` entries are CD's localhost health check.

## Operate / roll back
- Widen trust (e.g. a bridge outside 172.16.0.0/12): set `TRUSTED_PROXY_IPS` in
  the env file. Never `*`. Never move it back to `FORWARDED_ALLOW_IPS`.
- Roll back: revert this commit **and** the compose `environment:` block from
  PR #28 together; reverting only this commit reintroduces the crash.

## Follow-ups
- A container boot smoke in CI (start the built image with the compose env and
  hit `/health`) would catch this class of failure before deploy.
