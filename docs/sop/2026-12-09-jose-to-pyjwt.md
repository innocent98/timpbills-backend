# SOP: python-jose replaced by PyJWT (2026-12-09)

> Status: PR open to `develop` (branch `chore/jose-to-pyjwt`), not merged. No config, env or migration changes.

## What shipped
JWT signing and verification moved from `python-jose` to `PyJWT`, with the token format and claims unchanged, so every access, refresh and pin-setup token already issued stays valid across the deploy and a rollback. Also renamed two deprecated Starlette constants. `python-jose` and its `ecdsa`, `rsa`, `pyasn1` tail leave the dependency tree.

## Why
`python-jose` is unmaintained and carries open advisories with no fixed release (CVE-2024-33663 algorithm confusion, CVE-2024-33664 JWE DoS; `ecdsa` CVE-2024-23342). The earlier bump ([deps SOP](2026-12-09-deps-security-bump.md)) judged them not exploitable as used (explicit `algorithms`, HMAC string secret) and left the swap for later. This is that swap.

## How
- `app/core/security.py`: `import jwt` (PyJWT); `PyJWTError` replaces `JWTError`. Same `HS256`, same claims (`sub`, `jti`, `iat`, `exp`, `iat_ms`, `typ`, `bsid`, `scope`), same `SECRET_KEY`.
- The seven modules that caught `JWTError` now catch `PyJWTError` (`app/api/deps.py`, `token_store`, `pin_service`, `biometric_service`, `p2p_recipient_service`, `bank_transfer_lookup_service`, `limiter`).
- **Behaviour differences found by running both libraries side by side, and what we did:**

| Case | python-jose | PyJWT | Decision |
|---|---|---|---|
| `iat` ahead of this server's clock | accepted | `ImmatureSignatureError` | **`verify_iat` off** (`_DECODE_OPTIONS`). Otherwise replicas whose clocks differ, or a session re-minted with an explicit `issued_at`, would sign users out |
| `exp` equal to the current second | accepted | rejected | Accept PyJWT's stricter rule (one second) |
| Non-string `sub` / `jti` | `JWTClaimsError` | `InvalidSubjectError` / `InvalidJTIError` | Same outcome: a `PyJWTError`, token refused |
| `None` / non-string token | `AttributeError` (a 500 risk) | `DecodeError` | Better: now a clean 401 |
| `alg: none`, wrong alg | refused | refused | Same |
| Header and payload encoding | `{"alg":"HS256","typ":"JWT"}`, ints for `iat`/`exp` | byte-identical header segment, identical payload | Same compact JWS |

- Starlette: `HTTP_413_REQUEST_ENTITY_TOO_LARGE` to `HTTP_413_CONTENT_TOO_LARGE` (`users.py`), `HTTP_422_UNPROCESSABLE_ENTITY` to `HTTP_422_UNPROCESSABLE_CONTENT` (`error_handler.py`). Same numbers, no response change.
- `pyproject.toml`: `pyjwt = ">=2.10.1,<3"` replaces `python-jose`. `poetry.lock` is untracked, so CI and Docker re-resolve.

## What's involved
`app/core/security.py`, `app/core/limiter.py`, `app/api/deps.py`, `app/services/{token_store,pin_service,biometric_service,p2p_recipient_service,bank_transfer_lookup_service}.py`, `app/middleware/error_handler.py`, `app/api/v1/endpoints/users.py`, `pyproject.toml`, `scripts/capture_biometric_login.py` (import only), and the tests that minted tokens with `jose`.

## Verification
- `tests/core/test_jwt_compat_with_jose_tokens.py`: **tokens minted by python-jose 3.5.0 before the change** (fixed in the file, placeholder secret) decode under PyJWT with identical claims (access, refresh with `bsid` and `iat_ms`, pin-setup); the revocation-stamp comparison reads their `iat_ms`; expired, tampered, garbage, `alg: none`, wrong-alg tokens are refused; a future-`iat` token is accepted; tokens we mint have the same header and claim set.
- Rollback direction checked by hand with both libraries installed: a PyJWT-minted token decodes under python-jose (output in the PR).
- Existing suites that touch tokens, run locally by file: core, refresh token, rate-limit envelope, pin, biometric, p2p recipient, bank lookup, auth deps and users. CI runs the rest.
- `import jose` fails in the synced environment; the dependency tree no longer lists `python-jose`, `ecdsa`, `rsa` or `pyasn1`.

## Operate / roll back
Deploy as normal. No session is invalidated. Roll back by reverting the PR: tokens minted by PyJWT stay valid under python-jose (same format).

## Follow-ups
- `poetry.lock` decision is in the PR 6 SOP.
- `verify_iat` stays off to match prior behaviour; revisit only with a clock-skew policy.
