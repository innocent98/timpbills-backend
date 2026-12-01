# Anchor BaaS Phase 1: Foundations Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the backend a safe Anchor client, encrypted BVN/NIN storage, and a signed Anchor webhook receiver live on staging, so phases 2 to 7 build on proven plumbing.

**Architecture:** A new `app/integrations/anchor/` package mirrors `app/integrations/sogo/` (client, fake, factory, signature, errors, schemas). Transfers are only ever sent through one helper that looks up by reference before sending, so a timeout can never cause a double payout. A small `app/core/pii_crypto.py` does AES-256-GCM with a key ring plus an HMAC blind index. `POST /webhooks/anchor` verifies, dedupes into `webhook_events` and acknowledges; event handling arrives in later phases.

**Tech Stack:** FastAPI, sync SQLAlchemy, httpx (async), `cryptography` (already a dependency, `>=44`), pytest, Celery (not used in this phase).

**Spec:** `/Users/adebayovictor/Documents/mobile/timp/docs/specs/2026-12-01-anchor-baas-design.md` (sections 4, 5.1, 5.7, 7, 10 phase 1, 12). Evidence: `timp/docs/research/2026-12-01-anchor-api-notes.md` and `timp/docs/research/anchor-sandbox-captures/2026-12-01/` (cite capture numbers in tests).

## Global Constraints

- Branch `feature/anchor-phase1-foundations` off `origin/develop`; one PR to `develop`; never merge (the lead merges on Adebayo's "merge #N"). No `claude/` branch names.
- No AI attribution in commits or the PR body (no Co-Authored-By, no "Generated with").
- Local checks only: `poetry run ruff check app tests`, `poetry run ruff format --check app tests`, `poetry run mypy app` (no new errors), plus the touched test files. Never the full suite, a shard, e2e or coverage on this Mac. Venv `timpbills-backend-X2DnoDEm-py3.14`; CI env vars from `.github/workflows/ci.yml`.
- Sandbox base `https://api.sandbox.getanchor.co`, live `https://api.getanchor.co`. Auth header `x-anchor-key`. Amounts in kobo.
- Never log, print, store unencrypted, or return BVN, NIN, `ANCHOR_API_KEY`, `ANCHOR_WEBHOOK_SECRET`, `PII_ENCRYPTION_KEYS`.
- Fake client only in `FAKE_ELIGIBLE_ENVS` (same rule as `app/integrations/sogo/factory.py`).
- Webhook bodies never go to Sentry (`_NO_BODY_PATH_FRAGMENT = "/webhooks/"` already covers `/webhooks/anchor`).

## Review Focus

1. Anchor returns 502/503 or times out on a transfer create: the helper must look the reference up before any resend and must never send attempt N+1 while attempt N exists and is not `FAILED` (sandbox outage, cap 29).
2. A failed transfer arrives as HTTP 201 with `status: "FAILED"` and `failureReason` (caps 114-133): the client must return it as a FAILED result, never as success and never raise as a transport error.
3. Duplicate reference returns 400 "Transfer with reference ... already exists" (caps 32, 34): treat as "look it up", not as a failure.
4. A webhook with a valid signature delivered twice (AtLeastOnce): second delivery returns 200 `deduped` and writes nothing.
5. A PII ciphertext written under key id `k1` must still decrypt after `k2` becomes the active key (rotation).

---

### Task 1: Settings and PII encryption

**Files:**
- Modify: `app/core/config.py` (add settings next to the `SOGO_*` block)
- Create: `app/core/pii_crypto.py`
- Modify: `app/core/sentry_setup.py` (`_REDACT_SUBSTRINGS`: add `"anchor_key"`, `"x-anchor"`)
- Test: `tests/core/test_pii_crypto.py`

**Interfaces:**
- Produces settings: `ANCHOR_BASE_URL: str = "https://api.sandbox.getanchor.co"`, `ANCHOR_API_KEY: str | None = None`, `ANCHOR_WEBHOOK_SECRET: str | None = None`, `ANCHOR_ENABLED: bool = False`, `PII_ENCRYPTION_KEYS: str | None = None` (format `k1:<base64 32 bytes>,k2:<...>`), `PII_ACTIVE_KEY_ID: str = "k1"`, `PII_BLIND_INDEX_KEY: str | None = None`.
- Produces: `encrypt_pii(plaintext: str) -> str` (returns `"<key_id>:<base64(nonce||ciphertext)>"`), `decrypt_pii(token: str) -> str`, `blind_index(value: str) -> str` (hex HMAC-SHA256 with `PII_BLIND_INDEX_KEY`, input stripped), `PiiCryptoNotConfigured(RuntimeError)`.

- [ ] **Step 1: Write failing tests** in `tests/core/test_pii_crypto.py`: `test_round_trip` (`decrypt_pii(encrypt_pii("22222222200")) == "22222222200"`); `test_ciphertext_differs_each_call` (two encrypts of the same value differ); `test_token_has_key_id_prefix` (`startswith("k1:")`); `test_rotation_old_key_still_decrypts` (encrypt with active `k1`, switch active to `k2` with both keys present, decrypt succeeds, new encrypts start `k2:`); `test_tampered_token_raises` (flip one byte -> raises `ValueError`); `test_blind_index_stable_and_keyed` (same input same hex; different key different hex; `" 222 "` equals `"222"`); `test_missing_keys_raise_not_configured`. Use `monkeypatch` on `settings`.
- [ ] **Step 2: Run** `poetry run pytest tests/core/test_pii_crypto.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** with `cryptography.hazmat.primitives.ciphers.aead.AESGCM`, 12-byte random nonce, key ring parsed from `PII_ENCRYPTION_KEYS` (each key must decode to 32 bytes, else `PiiCryptoNotConfigured`). Add the settings and Sentry substrings.
- [ ] **Step 4: Run** the test file. Expected: PASS.
- [ ] **Step 5: Commit** `feat(pii): AES-GCM key-ring encryption and blind index for BVN/NIN`.

### Task 2: Anchor client core, errors and fake

**Files:**
- Create: `app/integrations/anchor/__init__.py`, `errors.py`, `schemas.py`, `client.py`, `fake.py`, `factory.py`
- Test: `tests/integrations/test_anchor_client.py`, `tests/integrations/test_anchor_fake.py`

**Interfaces:**
- Produces errors: `AnchorError(Exception)` with `.status: int`, `.detail: str`; `AnchorUnavailable(AnchorError)` (timeouts, 502/503/504, connection errors, after retries); `AnchorDuplicateReference(AnchorError)` (400 whose detail contains "already exists").
- Produces schemas (pydantic): `TransferStatus = Literal["PENDING","COMPLETED","FAILED","REVERSED"]`; `TransferResult(id: str, reference: str, status: TransferStatus, amount_kobo: int, failure_reason: str | None, kind: Literal["BOOK","NIP"])`; `Balance(available_kobo: int, ledger_kobo: int, hold_kobo: int, pending_kobo: int)`; `OrgAccount(id: str, account_type: str)`.
- Produces `AnchorClient` (async) methods: `list_org_accounts(account_type: str | None = None) -> list[OrgAccount]`; `get_balance(account_id: str) -> Balance`; `create_book_transfer(*, source_account_id: str, destination_account_id: str, amount_kobo: int, reference: str, reason: str) -> TransferResult`; `get_transfer_by_reference(reference: str) -> TransferResult | None` (None on 404). Private `_request(method, path, json=None) -> dict` adds `x-anchor-key`, `Content-Type: application/json`, timeout 20 s, and retries ONLY idempotent GETs up to 3 times with backoff 0.5/1/2 s on `AnchorUnavailable` conditions. POSTs are never retried inside `_request`.
- Produces `FakeAnchorClient` with the same methods plus test hooks `fail_next(status: int)`, `set_balance(account_id, kobo)`, and in-memory transfers keyed by reference (duplicate reference raises `AnchorDuplicateReference`).
- Produces `select_anchor_client() -> AnchorClient | FakeAnchorClient`, `get_fake_anchor()`, `reset_fake_anchor()` (same env rule as Sogo; fake when no `ANCHOR_API_KEY` in fake-eligible envs).

- [ ] **Step 1: Write failing tests** in `test_anchor_client.py` using `httpx.MockTransport` with bodies copied from captures: `test_book_transfer_completed_parses` (cap 71: status `COMPLETED`, amount in kobo); `test_failed_transfer_is_result_not_error` (cap 114: HTTP 201 `FAILED`, `failure_reason == "INSUFFICIENT_BALANCE"`); `test_duplicate_reference_raises_duplicate` (cap 32); `test_get_by_reference_404_returns_none`; `test_get_retries_on_503_then_succeeds` (two 503 then 200, 3 calls); `test_post_not_retried_on_503` (one call, raises `AnchorUnavailable`); `test_auth_header_sent_and_never_logged` (assert header present; `caplog` text has no key value); `test_balance_parses` (cap 15/45 shape `{"data":{"availableBalance",...}}`); `test_list_org_accounts_filters` (cap 17). In `test_anchor_fake.py`: duplicate reference, insufficient balance gives FAILED, `fail_next(503)` raises `AnchorUnavailable`.
- [ ] **Step 2: Run** both files. Expected: FAIL.
- [ ] **Step 3: Implement** the modules (shared `httpx.AsyncClient` with limits like `sogo/client.py`, plus `shutdown_http()` registered where Sogo's is).
- [ ] **Step 4: Run** both files. Expected: PASS.
- [ ] **Step 5: Commit** `feat(anchor): async client core, errors, schemas, fake and factory`.

### Task 3: Safe transfer sender

**Files:**
- Create: `app/integrations/anchor/safe_send.py`
- Test: `tests/integrations/test_anchor_safe_send.py`

**Interfaces:**
- Consumes: Task 2 client methods.
- Produces: `async def send_book_transfer_safely(client, *, base_reference: str, source_account_id: str, destination_account_id: str, amount_kobo: int, reason: str, max_attempts: int = 3) -> TransferResult`. References are `f"{base_reference}-a{n}"`, n from 1. Algorithm: for each n, look up `-a{n}`; if found and status != `FAILED`, return it; if found and `FAILED`, continue to n+1 only when the failure is retryable (no retry for `INSUFFICIENT_BALANCE`, `ACCOUNT_FROZEN`, `ACCOUNT_FROZEN_DESTINATION`: return the FAILED result); if not found, create. On `AnchorUnavailable` during create, look up the same reference (with the GET retries) and return it if present; if still absent, raise `AnchorUnavailable` (caller leaves the tx `processing` for the reconciler). On `AnchorDuplicateReference`, look it up and return it. The NIP variant arrives in phase 6 and reuses this loop.

- [ ] **Step 1: Write failing tests** (against `FakeAnchorClient`): `test_first_attempt_success`; `test_timeout_then_found_returns_existing_no_second_send` (create raises `AnchorUnavailable` after the fake recorded the transfer: one transfer exists, result COMPLETED); `test_timeout_and_absent_raises_unavailable`; `test_existing_pending_not_resent`; `test_insufficient_balance_not_retried`; `test_duplicate_reference_resolves_by_lookup`; `test_retryable_failure_uses_next_reference` (attempt `-a1` FAILED with a generic reason, `-a2` created).
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement** per the interface.
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** `feat(anchor): lookup-before-send transfer helper`.

### Task 4: Webhook signature and receiver

**Files:**
- Create: `app/integrations/anchor/signature.py`
- Modify: `app/api/v1/endpoints/webhooks.py` (new route after the Sogo route)
- Test: `tests/integrations/test_anchor_signature.py`, `tests/api/test_webhooks_anchor.py`

**Interfaces:**
- Produces: `verify_anchor_signature(raw_body: bytes, header: str | None, secret: str) -> str | None` returning which form matched: `"b64_of_hex"` (base64 of the lowercase hex HMAC-SHA1 digest, as in all Anchor code samples), `"b64_of_raw"` (base64 of raw digest), `"hex"`; `None` when none match. Constant-time comparisons.
- Produces route `POST /api/v1/webhooks/anchor`, `@limiter.limit("60/minute")`, header `x-anchor-signature`. Unset secret: 500 `not_configured` (like Sogo). Bad signature: 401 `INVALID_SIGNATURE`. Non-JSON: 400 `MALFORMED_WEBHOOK`. Event id from `payload["id"]` or `payload["data"]["id"]` (docs show both bare and `{"data":...}`); type likewise from `type`. Insert `WebhookEvent(provider="anchor", provider_event_id=f"anchor:{id}", event_type=type, raw=<payload>)`; on `IntegrityError` rollback and return 200 `{"ok": true, "deduped": true}`. Log the matched signature form at INFO (form name only). Return 200 `{"ok": true}`. Dispatch is a no-op registry `ANCHOR_EVENT_HANDLERS: dict[str, Callable]` for later phases; unknown types are stored and acknowledged.
- Stored raw payloads: drop any key whose name contains `bvn` or `nin` before storing (reuse the Sogo scrub helper if it fits).

- [ ] **Step 1: Write failing tests**: signature tests for each of the three forms, wrong secret, missing header, tampered body. Endpoint tests: valid event 200 and one `webhook_events` row; duplicate delivery 200 `deduped` and still one row; bad signature 401; no secret 500; wrapped `{"data":{...}}` payload parsed; BVN-like key scrubbed from stored raw.
- [ ] **Step 2: Run** both files. Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** both files. Expected: PASS.
- [ ] **Step 5: Commit** `feat(anchor): signed webhook receiver with dedupe`.

### Task 5: PR, staging deploy and the real signature

**Files:**
- Modify: `.env.staging.enc` (via `./scripts/env.sh encrypt staging`), `.env.example` (names only, no values)
- Create: `docs/sop/<date>-anchor-phase1-foundations.md`, checklist entry in `docs/checklist/` master file

- [ ] **Step 1:** Run local checks (Global Constraints). Push the branch, open the PR to `develop`, get one Opus review of the diff (crypto + webhook auth are security-critical), fix findings, CI green. Stop: report to the lead; do not merge.
- [ ] **Step 2 (after the lead merges on Adebayo's word):** Adebayo registers `https://staging-api.timpbills.com/api/v1/webhooks/anchor` in the Anchor sandbox dashboard (AtLeastOnce) and puts the webhook token in `.env.staging` as `ANCHOR_WEBHOOK_SECRET`. Generate `PII_ENCRYPTION_KEYS` (`k1:` + base64 of 32 random bytes) and `PII_BLIND_INDEX_KEY`, add them and confirm `ANCHOR_API_KEY` is present in `.env.staging`, encrypt with `.env.key`, verify by decrypt-and-compare, commit only the `.enc` on a `chore/anchor-staging-env` branch PR to `develop`.
- [ ] **Step 3:** After deploy, trigger a real event (sandbox dashboard Simulate Transfer into a test account, or a sandbox book transfer). Expected: a `webhook_events` row with `provider="anchor"` and the logged signature form. Save the payload (secrets and PII redacted) to `docs/fe-integration-captures/anchor/` and note the matched form.
- [ ] **Step 4:** Follow-up commit removing the non-matching forms from `verify_anchor_signature` and its tests; note retries observed if any.
- [ ] **Step 5:** Write the SOP and checklist entry (no FE guide: no app-facing endpoint in this phase; say so in the SOP).
