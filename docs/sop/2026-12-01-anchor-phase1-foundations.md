# SOP: Anchor BaaS phase 1, foundations (2026-12-01)

> DRAFT. Written when the PR opened. Steps 2 to 5 of plan Task 5 (staging secrets, webhook registration, the first real event, removing the unused signature forms) are not done yet and will update this doc.

## What shipped
Plumbing only, no user-visible change, no migration, no app-facing endpoint:
- Encrypted storage primitives for BVN/NIN (`app/core/pii_crypto.py`).
- An Anchor API client, a fake for tests, and one helper that sends book transfers only after looking the reference up (`app/integrations/anchor/`).
- A signed `POST /api/v1/webhooks/anchor` receiver that verifies, dedupes into `webhook_events` and acknowledges. It stores events but handles none yet.
- **Branch:** `feature/anchor-phase1-foundations`, one PR to `develop` (PR link added when opened).
- **Spec:** `timp/docs/specs/2026-12-01-anchor-baas-design.md` (sections 4, 5.1, 5.7, 7, 10 phase 1). **Plan:** `docs/superpowers/plans/2026-12-01-anchor-phase1-foundations.md`.
- **FE guide:** none. There is no app-facing endpoint in this phase.

## Why
Timpbills has no banking licence. Anchor holds one real account per user and is the source of truth for money; our wallet balance mirrors Anchor confirmations. Later phases move money, so the base must already be safe against the spec's anti-goals: a transfer re-sent blindly after a timeout (double payout), and raw BVN/NIN in logs or plaintext columns.

## How
| Decision | Why / rejected alternative |
|---|---|
| AES-256-GCM, key ring `PII_ENCRYPTION_KEYS` (`k1:<b64>,k2:<b64>`), token `"<key_id>:<b64(nonce+ct)>"`, key id bound as associated data | Rotation: decrypt picks the key by the token's id, so k1 data still reads after k2 is active. Rejected: Fernet (no associated data, no key id) |
| Blind index = HMAC-SHA256 hex over the stripped value, separate `PII_BLIND_INDEX_KEY` (32+ chars) | Duplicate-BVN checks without decrypting; separate key so one leak does not expose both |
| Hardening after Opus review: duplicate key ids in the ring raise, the unknown-key-id error is a fixed string (never echoes caller input), ring parse cached by raw string | Typo during rotation must not silently shadow a key; logs must not carry attacker-influenced text |
| Client retries only idempotent GETs (3 times, 0.5/1/2 s). POSTs are never retried inside `_request` | A blind POST retry is the double-payout path |
| A failed transfer arrives as HTTP 201 `status: "FAILED"`; the client returns it as a FAILED `TransferResult`, never raises | Captures 114 to 133 |
| 400 "already exists" (any case) raises `AnchorDuplicateReference`; callers look it up | Captures 32, 34 |
| `send_book_transfer_safely`: reference `<base>-a<n>`; look up before every send; never send n+1 while n exists and is not FAILED; INSUFFICIENT_BALANCE, ACCOUNT_FROZEN, ACCOUNT_FROZEN_DESTINATION are not retried; after `max_attempts` retryable failures the last FAILED is returned | Plan Review Focus 1 to 3, spec 5.1 |
| On a create that times out, returns 502/503/504, or any status 500 or above or 408: look the same reference up; return it if found, else raise `AnchorUnavailable` (outcome unknown, caller leaves the tx `processing`) | An unknown outcome must never be reported as a definite failure (automated security review caught the 500/408 gap). 429 and other 4xx stay plain `AnchorError` (request rejected) |
| Webhook signature accepts three forms (`b64_of_hex`, `b64_of_raw`, `hex`), all `hmac.compare_digest`, over the exact raw body bytes, checked before any DB or JSON work; the matched form is logged | Anchor docs contradict themselves (prose vs all four code samples); step 4 of Task 5 removes the forms the first real event does not match |
| Stored `webhook_events.raw` is scrubbed of identity keys by token (`bvn`, `bvn*`, `nin`, `nin<digits>`, `nin number/no/num/id`, camelCase aware), not by substring | "running", "terminal", "ninety" must survive |
| Post-signature malformed input (NaN, deep nesting, non-scalar id) is a 400, not a 500 | Only the secret holder can send it, but it must not crash the route |
| Response uses the project `success()` envelope like the Sogo route, not the plan's bare `{"ok": true}` | Consistency with `webhooks.py`; Anchor only needs a 200 |
| Fake client only in `FAKE_ELIGIBLE_ENVS`; production without a key never falls back to the fake | Same rule as Sogo |

## What's involved
- `app/core/config.py` (`ANCHOR_BASE_URL`, `ANCHOR_API_KEY`, `ANCHOR_WEBHOOK_SECRET`, `ANCHOR_ENABLED`, `PII_ENCRYPTION_KEYS`, `PII_ACTIVE_KEY_ID`, `PII_BLIND_INDEX_KEY`), `.env.example` (names only).
- `app/core/pii_crypto.py`; `app/core/sentry_setup.py` redact list (`anchor_key`, `anchor_api`, `x-anchor`, `pii_`).
- `app/integrations/anchor/`: `client.py`, `fake.py`, `factory.py`, `errors.py`, `schemas.py`, `safe_send.py`, `signature.py`.
- `app/api/v1/endpoints/webhooks.py` (Anchor route after the Sogo route), `app/utils/masking.py` (`scrub_anchor_payload`).
- Tests: `tests/core/test_pii_crypto.py`, `tests/integrations/test_anchor_{client,fake,safe_send,signature}.py`, `tests/api/test_webhooks_anchor.py`.
- No migration (`alembic heads` single before and after).

## Verification
- Local, only the touched files: `pytest` on the six new test files plus `test_webhooks_sogo.py` as a regression, `ruff check app tests`, ruff format on the new files, mypy on the new package. No live Anchor call anywhere; the client tests use `httpx.MockTransport` with shapes copied from sandbox captures 15, 17, 29, 32, 34, 71, 114.
- CI runs the full suite on the PR.
- Reviews: Opus on PII crypto (approved, hardening applied) and on the webhook (approved, parsing and scrub fixes applied); Sonnet on the client and the transfer helper (one vacuous test fixed); one final Opus review of the whole branch.

## Operate / roll back
- Nothing is enabled: `ANCHOR_ENABLED=false`, no app calls the client yet, and the webhook returns 500 `not_configured` until `ANCHOR_WEBHOOK_SECRET` is set. Revert the PR to remove it; there is no data to undo.
- Key rotation: add `k2:<b64 32 bytes>` to `PII_ENCRYPTION_KEYS`, set `PII_ACTIVE_KEY_ID=k2`, keep `k1` until every value is re-encrypted. Never remove a key that still has data.

## Follow-ups
- **Before any handler that moves money is registered** (Phase 3): the event row is committed before the handler runs, so a failing handler leaves a `processed=False` row and every redelivery returns `deduped`; the handler never re-runs. Each money handler must run in the same transaction as the insert or be replayable from `processed=False` rows, return `deduped` only for processed rows, and be idempotent on the Anchor transfer id. `processed` is set True only after a registered handler succeeds.
- Webhook replays are only stopped by `webhook_events` rows (the signature has no timestamp): never prune them.
- Webhook has no app-level body size cap (same as Sogo, Paystack): confirm nginx `client_max_body_size`.
- `shutdown_http()` for the Anchor client exists but is not registered anywhere (same as Sogo's); wire both into app shutdown.
- Settings secrets are plain `str`, not `SecretStr` (project-wide).
- **Probe before phase 2 calls the helper:** `GET /transfers/by-reference/<unknown>` has no capture, so "404 means absent" is assumed (the client and the fake both return None). `send_book_transfer_safely` does this lookup before every first send. If Anchor answers 400 or an empty 200 instead, every transfer would fail safe (no money moves) but would break. Capture it in the sandbox and add it to the captures folder.
- A transfer found by reference whose amount differs from the request raises `AnchorReferenceConflict` (a reused base reference must never be reported as this payout). An "already exists" answer whose lookup finds nothing is an unknown outcome (`AnchorUnavailable`), never a plain rejection.
- BVN and NIN share one blind-index key with no domain prefix: equal digit strings give the same index, so never put both in one column.
- Event ids have no length bound (unbounded column); only reachable with a valid signature.
- Task 5 steps 2 to 5: register the staging URL in the Anchor dashboard, set `ANCHOR_WEBHOOK_SECRET`, `PII_ENCRYPTION_KEYS`, `PII_BLIND_INDEX_KEY` in `.env.staging`, capture the first real event, remove the unmatched signature forms, finalize this SOP.
