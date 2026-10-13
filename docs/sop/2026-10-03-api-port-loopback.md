# Fix: API port was reachable from the internet over plain HTTP

## What shipped
Publish the API container port on loopback only:
`"127.0.0.1:${API_PORT:-8000}:8000"` (was `"${API_PORT:-8000}:8000"`).
PR #26 `fix/api-port-loopback` -> develop (f5baaf8, merge 044fea5), then
PR #27 develop -> main (4c51ba7). PR #25 targeted main directly and was closed
(backend PRs go to develop first).

## Why (root cause)
Docker writes its own iptables rules for published ports, so they bypass ufw.
With no host address on the mapping, Docker bound `0.0.0.0`, and prod (:8000)
and staging (:8001) answered plain HTTP from the internet. Two problems:
- Traffic skipped TLS and nginx entirely.
- Through docker-proxy the TCP peer could appear as the bridge gateway, which is
  inside the trusted-proxy list (`TRUSTED_PROXY_IPS`, `172.16.0.0/12`). A direct hit could then forge
  `X-Forwarded-For` and dodge the IP-based rate limits.

Found during the session-resilience security review; confirmed live by hitting
`http://<server-ip>:8000` and `:8001` from outside the host before the fix.

## How
Bind the published port to `127.0.0.1` in `docker-compose.prod.yml`. Host nginx
already proxies to `127.0.0.1:${API_PORT}`, and CD health checks use localhost,
so real traffic is unchanged.

Rejected alternative: ufw `DOCKER-USER` chain rules. More moving parts, easy to
lose on a host rebuild, and the compose file is the natural owner of the bind.

## What's involved
- `docker-compose.prod.yml` `api.ports` (shared by prod and staging, which differ
  only by `API_PORT`).
- No app code, no migration, no env change.

## Verification
Verified live 2026-10-03 after the main deploy:
- `curl -m 5 http://<server-ip>:8000/api/v1/health` and `:8001` -> no response.
- `https://<prod-api-domain>/api/v1/health` and the staging domain -> 200.

## Operate / roll back
Roll back by reverting the one line and redeploying, but that re-exposes the
port; prefer fixing forward. If a tool on another host ever needs the API
directly, route it through nginx rather than re-publishing the port.

## Follow-ups
- [ ] Confirm the real client IP reaches the rate limiter on staging (tracked in
      `2026-10-03-session-resilience-backend.md`).
