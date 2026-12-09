# SOP: Dependency security bump for Semgrep Guardian findings (2026-12-09)

> Status: PR to `develop` from `chore/deps-security-bump`. Needed before the Anchor production release.

## What shipped
Three constraint changes in `pyproject.toml` clear the advisories that have a fixed release. Two flagged packages (python-jose, ecdsa) have no fix upstream and are not bumped.

| Package | Old (lock) | New (resolved 2026-12-09) | Advisories cleared |
|---|---|---|---|
| starlette (via fastapi) | 0.46.2 | 1.10.0 | CVE-2025-54121 / GHSA-2c2j-9gv5-cj73 (fixed 0.47.2), CVE-2025-62727 / GHSA-7f5h-v6xp-fcq8 (0.49.1), CVE-2026-48710 / GHSA-86qp-5c8j-p5mr (1.0.1), CVE-2026-48817 / GHSA-x746-7m8f-x49c and CVE-2026-48818 / GHSA-wqp7-x3pw-xc5r (1.1.0), CVE-2026-54282 / GHSA-jp82-jpqv-5vv3 (1.3.0), CVE-2026-54283 / GHSA-82w8-qh3p-5jfq (1.3.1) |
| fastapi | 0.115.14 | 0.133.1 | none itself; first line whose starlette bound allows 1.x |
| python-multipart | 0.0.20 | 0.0.34 | CVE-2026-24486 / GHSA-wp53-j4wj-2cfg (0.0.22), CVE-2026-40347 / GHSA-mj87-hwqh-73pj (0.0.26), CVE-2026-42561 / GHSA-pp6c-gr5w-3c5g (0.0.27), CVE-2026-53537/53538/53539 / GHSA-vffw-93wf-4j4q, GHSA-6jv3-5f52-599m, GHSA-5rvq-cxj2-64vf (0.0.30), CVE-2026-53540 / GHSA-v9pg-7xvm-68hf (0.0.31) |
| black (dev) | 24.10.0 | 26.12.0 | CVE-2026-32274 / GHSA-3936-cmfr-pm3m (26.3.1), CVE-2026-31900 / GHSA-v53h-f6m7-xcgm (26.3.0) |
| python-jose | 3.5.0 | unchanged | **not fixed**: CVE-2024-33663 / GHSA-3qf3-8w2g-rqmx, no release past 3.5.0 |
| ecdsa | 0.19.2 | unchanged | **not fixed**: CVE-2024-23342 / GHSA-wj6h-64fc-37mp, maintainers call it out of scope |

Advisory data: OSV (api.osv.dev), queried 2026-12-09. OSV reports no open advisories for the four new versions.

## Why
Semgrep Guardian flagged vulnerable pins. Production images are built from `pyproject.toml` (`poetry.lock` is gitignored; the Dockerfile copies `poetry.lock*` optionally), so the **constraints** decide what ships. `fastapi ^0.115` forced `starlette <0.47`, and `python-multipart ^0.0.20` meant exactly 0.0.20 (caret on `0.0.x` pins one patch), so neither could move without a constraint change.

## How
- `fastapi = ">=0.133.0,<0.134"`: 0.133.0 is the first release whose starlette bound drops the `<1.0` cap (0.129 to 0.132 cap it). Staying on one minor keeps the jump as small as the advisories allow.
- `python-multipart = ">=0.0.31,<0.1"` and `black = ">=26.3.1,<27"`: lowest versions that clear every listed advisory, with room for later patches.
- Starlette is transitive; the resolver lands on the latest 1.x (1.10.0), which also carries later fixes. No separate pin added.
- Black is a dev tool only. CI formats with `ruff format`, never black, so the 24 to 26 jump cannot change CI's format check.
- **python-jose**: not exploitable here as used. Every `jwt.decode` in `app/core/security.py` and `app/core/limiter.py` passes an explicit `algorithms=[...]` and an HMAC string secret, never a DER public key. The advisory needs unrestricted algorithms plus a public key. Replacing the library (PyJWT) is a separate change.
- **ecdsa**: pulled in by python-jose; the flaw is a signing-side timing attack on P-256. The app only signs HS256 with python-jose, which does not use ecdsa signing.

## What's involved
`pyproject.toml` only (three constraint lines). `poetry.lock` is untracked, so CI and Docker re-resolve from the new constraints. New transitive package: `annotated-doc`; black gains `pytokens`.

## Verification
- `poetry run ruff check app tests`: passes. `ruff format --check` and `mypy app` could not be judged locally (local env is Python 3.14 and its mypy fails parsing a dependency; format output equals pre-change because ruff is unchanged). CI is the authority.
- Tests, named files only, CI-like env on SQLite: `tests/core/test_security.py`, `test_limiter_storage.py`, `test_token_issued_at_or_before.py`, `tests/api/test_avatar_upload.py` (multipart), `test_auth_flow.py`, `test_min_app_version.py` (middleware), `test_logout.py`, `tests/test_health.py`: 91 passed, 1 skipped.
- Full suite, e2e: CI.

## Operate / roll back
Revert the three `pyproject.toml` lines. Watch the first staging deploy for upload endpoints (avatar, KYC) and the 426 middleware.

## Follow-ups
- Decide whether to migrate python-jose to PyJWT, which clears both the python-jose and ecdsa findings (ecdsa is only a python-jose dependency).
- Starlette 1.x deprecation warnings: `HTTP_413_REQUEST_ENTITY_TOO_LARGE` and `HTTP_422_UNPROCESSABLE_ENTITY` constants in app code; rename to `..._CONTENT_TOO_LARGE` / `..._UNPROCESSABLE_CONTENT`.
- Consider tracking `poetry.lock` so scans and builds see the same versions.
