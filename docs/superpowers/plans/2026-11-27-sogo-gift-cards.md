# Gift cards (buy) on Sogo: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Users buy gift cards from their Timpbills wallet through Sogo, approve with PIN or biometrics, and read the code in the app.

**Architecture:** Reuse `BillService._execute_bill` (pending tx, spend lock, wallet debit under `FOR UPDATE`, Payment row, processing, provider call, re-lock, refund-as-row). New: a Sogo integration package, a gift card service (catalogue, pricing, velocity, finalisation), a signed webhook, a separate reconcile sweep and code-fetch task. Mobile adds a feature folder `lib/features/gift_cards/` that reuses the payment sheet, status-page polling and `DeliveredItemsList`.

**Tech stack:** FastAPI, sync SQLAlchemy, alembic, httpx, Celery beat, Redis; Flutter, riverpod codegen, freezed, dio, go_router.

**Spec:** `docs/superpowers/specs/2026-11-27-sogo-gift-cards-design.md` (read it first; section numbers below refer to it).

## Global constraints

- Backend worktree `/Users/adebayovictor/Documents/mobile/timp/timpbills-backend-sogo`, branch `feature/sogo-gift-cards`; mobile repo `/Users/adebayovictor/Documents/mobile/timp/timpbills`, branch `main`.
- Commits: no AI attribution of any kind (no `Co-Authored-By`, no "Generated with"). Stage explicit files only. Mobile: never stage `*.g.dart` hash noise you did not cause or `ios/Runner.xcodeproj/project.pbxproj`; never `dart format` the repo (format only files you touch). Never push.
- Local checks only: backend `poetry run ruff check app tests`, `poetry run ruff format --check <touched files>`, `poetry run mypy <touched app files>` (advisory, add no new errors), and `pytest` on the touched test files only. NEVER the full suite, e2e or coverage. Backend tests run with the poetry venv `timpbills-backend-X2DnoDEm-py3.14` (`/Users/adebayovictor/Library/Caches/pypoetry/virtualenvs/timpbills-backend-X2DnoDEm-py3.14/bin/python -m pytest ...`) and env `SECRET_KEY=ci-test-secret-key-do-not-use-in-prod` plus the other env vars in `.github/workflows/ci.yml` test job. Pytest may rewrite `tests/api/_kyc_contract/*.json`: revert, never commit. Mobile: `flutter analyze` on touched files and `flutter test <touched test files>`.
- Never log, print or put in exceptions: Sogo keys, webhook secret, gift card codes, PINs, claim URLs.
- Money is `Decimal` quantized to `0.01`. Markup fee rounds UP to the kobo (`ROUND_CEILING`).
- Service id / flag key: `gift_card`; setting `BILL_GIFT_CARDS_ENABLED` (default `False`).
- User-facing copy: no em or en dashes. Mobile: design-system components only (`AppText`, `AppButton`, `BrandTextField`, `BillCard`, `BillChipGrid`, `context.semantic`), full-width bottom sheets (`width: double.infinity` root, `isScrollControlled`, `useRootNavigator`, transparent background).

## Review focus

1. A Sogo `completed` arrives twice (webhook retry plus reconcile) → exactly one success transition, codes written once, one push.
2. Sogo `failed` then `refunded` for the same tx → exactly one refund row and one wallet credit.
3. Purchase request replayed with the same Idempotency-Key while the first is still in the Sogo call → 409 `TX_IN_FLIGHT`, one debit, one Sogo call.
4. Sogo returns 5xx or times out on buy → tx stays `processing`, no refund; a 404 alone never refunds; after 30 min unacknowledged, reconcile replays the buy with the same key and refunds only on a definitive Sogo rejection; 404 after a 201 never refunds or replays.
5. A gift card element with unexpected keys → stored as best effort, no crash, no value in logs; admin view masks `value`, `pin`, `url`.

Each line has a test in the owning task (marked RF1 to RF5).

---

## Backend

### Task B1: Settings, tx type, migration, flag

**Files:** modify `app/core/config.py`, `app/db/models/_enums.py`, `app/api/deps.py` (`SERVICE_FLAGS`), `app/services/notification_service.py` (`_TX_TYPE_LABELS` → `"Gift card"`), `app/api/v1/endpoints/transactions.py` (type filter accepts `gift_card`); create `alembic/versions/202611270100_add_gift_card_tx_type.py` (revises the current head; check with `alembic heads`). Test: `tests/api/test_bills_services.py`, `tests/core/test_config_gift_cards.py`.

**Produces:** settings from spec 5.2 with exact defaults (`SOGO_BASE_URL="https://sandbox.sogo.africa/v1"`, `SOGO_SECRET_KEY: str | None = None`, `SOGO_WEBHOOK_SECRET: str | None = None`, `GIFT_CARD_MARKUP_PERCENT=Decimal("0")`, `GIFT_CARD_ALLOWED_COUNTRIES=""`, `GIFT_CARD_ALLOWED_PRODUCT_IDS=""`, `GIFT_CARD_MAX_PER_TX_NGN=Decimal("200000")`, `GIFT_CARD_DAILY_LIMIT_NGN=Decimal("300000")`, `GIFT_CARD_DAILY_MAX_COUNT=5`, `GIFT_CARD_MIN_ACCOUNT_AGE_HOURS=24`, `GIFT_CARD_MAX_QUANTITY=5`); helpers `settings.gift_card_allowed_countries() -> set[str]` (upper-cased) and `settings.gift_card_allowed_product_ids() -> set[int]` (empty set = no restriction); `TransactionType.gift_card = "gift_card"`; `SERVICE_FLAGS["gift_card"] = "BILL_GIFT_CARDS_ENABLED"`.

- [ ] Tests: `test_services_lists_gift_card_when_flag_on` (`GET /bills/services` → `"gift_card" in data.enabled`), `test_services_hides_gift_card_by_default`, `test_allow_list_parsing` (`" us, gb ,"` → `{"US","GB"}`; `"18270, 5"` → `{18270, 5}`; `""` → `set()`).
- [ ] Run them, see them fail; implement; run them, see them pass.
- [ ] Migration: `ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS 'gift_card'` inside `op.get_context().autocommit_block()`, no-op downgrade (copy `202610310100`). Check: `alembic heads` shows one head.
- [ ] Commit `feat(gift-cards): settings, tx type and service flag`.

### Task B2: Sogo integration package

**Files:** create `app/integrations/sogo/{__init__.py,errors.py,schemas.py,client.py,fake.py,factory.py,signature.py}`; test `tests/integrations/test_sogo_client.py`, `tests/integrations/test_sogo_signature.py`.

**Produces:**
- `errors.py`: `SogoTemporaryError(Exception)`, `SogoPermanentError(Exception)` with attributes `code: str | None`, `http_status: int`; `SogoNotFound(SogoPermanentError)`. Messages carry only code and status, never bodies.
- `schemas.py` (pydantic, frozen): `SogoCountry{code: str, name: str, flag_url: str | None}`; `SogoProduct{id: int, name: str, brand: str, country_code: str, currency: str, logo_url: str | None, denomination_type: Literal["fixed","range"], fixed_amounts: list[Decimal], min_amount: Decimal | None, max_amount: Decimal | None, redeem_instructions: str | None}`; `SogoQuote{product_id: int, amount: Decimal, quantity: int, unit_price_ngn: Decimal}`; `SogoTransaction{reference: str, idempotency_key: str | None, status: Literal["processing","completed","failed","refunded","cancelled"], amount_ngn: Decimal | None, failure_reason: str | None, gift_card_codes: list[dict]}`.
- `client.py` `class SogoClient` with async methods `list_countries() -> list[SogoCountry]`, `list_products(*, country_code: str | None, search: str | None) -> list[SogoProduct]`, `calculate(*, product_id: int, amount: Decimal, quantity: int) -> SogoQuote`, `buy(*, product_id, amount, quantity, expected_amount_ngn: Decimal, idempotency_key: str) -> SogoTransaction`, `get_transaction(reference_or_key: str) -> SogoTransaction`. Shared `httpx.AsyncClient` like `vtpass/client.py`; timeouts 10 s for reads and `get_transaction`, 30 s for `buy`; header `Authorization: Bearer {SOGO_SECRET_KEY}`; `Idempotency-Key` only on `buy`. Amounts sent as JSON numbers in major units.
- Response normalisation is tolerant because Sogo does not document shapes (spec 3): accept a list at top level or under `data`, `countries`, `products`, `transaction`; product keys `id|product_id`, `name|product_name`, `brand|brand_name`, `country_code|country.code`, `currency|recipient_currency`, `logo|logo_url|image|image_url`, `fixed_amounts|denominations|fixed_recipient_denominations`, `min_amount|min|min_recipient_denomination`, `max_amount|max|max_recipient_denomination`, `redeem_instructions|redemption_instructions|instructions`; status from `status` or `status.value`. Products that cannot be parsed are skipped with a WARNING naming the missing key only.
- Error mapping: 2xx → parse; 404 → `SogoNotFound`; 400/401/403/422 with an `error.code` → `SogoPermanentError(code)`; 409 `idempotency_request_in_progress`, 429, 5xx, transport errors, non-JSON → `SogoTemporaryError`. On `buy`, 401/403 are permanent (no transaction can exist).
- `signature.py`: `verify_sogo_signature(raw_body: bytes, header: str | None, secret: str) -> bool` (`"sha256=" + hmac_sha256_hex`, `hmac.compare_digest`, False on missing/malformed header).
- `fake.py` `FakeSogoClient` with a seeded catalogue (2 countries US and GB; 3 products: one fixed `[10, 25, 50, 100]` USD Amazon id 18270, one range 5 to 500 USD Steam, one GBP fixed), deterministic quote `unit_price_ngn = amount * 1634` for USD and `* 2050` for GBP, and hooks keyed by idempotency key: `will_fail_buy(key, code)`, `will_timeout_buy(key)`, `set_transaction(key_or_ref, SogoTransaction)`; `buy` default returns `processing` with reference `SBXGC` + 8 chars. Records `buy_calls`.
- `factory.py`: `select_sogo_client()`, `get_fake_sogo()`, `reset_fake_sogo()`, same eligibility rule as `vtpass/factory.py` (fake when env is fake-eligible and forced or `SOGO_SECRET_KEY` missing; raise if forced outside eligible envs).

- [ ] Tests (patch `_http` like `tests/integrations/test_vtpass_client_education.py`): `test_buy_sends_idempotency_key_and_expected_amount`, `test_buy_201_returns_processing_with_reference`, `test_buy_422_insufficient_funds_is_permanent` (`code == "insufficient_funds"`), `test_buy_409_in_progress_is_temporary`, `test_buy_500_and_timeout_are_temporary`, `test_get_transaction_404_raises_not_found`, `test_products_parse_fixed_and_range_and_skip_bad`, `test_error_messages_never_contain_body` (body containing `"SECRET-CODE-123"` absent from `str(exc)`), signature `test_valid`, `test_wrong_secret`, `test_missing_prefix`, `test_missing_header`.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): Sogo client, fake and webhook signature`.

### Task B3: Catalogue, pricing and quote endpoints

**Files:** create `app/services/gift_card_service.py` (catalogue part), `app/schemas/gift_cards.py`, `app/api/v1/endpoints/gift_cards.py` (router mounted at `/bills/gift-cards`, register it where `bills` is registered); test `tests/api/test_gift_cards_catalogue.py`, `tests/services/test_gift_card_pricing.py`.

**Consumes:** B1 settings, B2 `select_sogo_client`.
**Produces:**
- `price_gift_card(unit_price_ngn: Decimal, quantity: int, markup_percent: Decimal) -> GiftCardPrice{unit_price_ngn, cost_ngn, fee, total}` (pure).
- `class GiftCardService(db, redis, sogo)`: `list_countries()`, `list_products(country_code, search)`, `get_product(product_id, country_code) -> SogoProduct` (raises `GiftCardProductNotFound` when absent or not allow-listed), `validate_amount(product, amount)` (raises `InvalidGiftCardAmount`), `quote(product_id, country_code, amount, quantity, *, live: bool) -> GiftCardPrice`.
- Caches: `sogo:countries` and `sogo:products:{country}` 600 s, `sogo:calc:{product}:{amount}:{qty}` 60 s; `live=True` bypasses the quote cache. Redis errors are best effort; empty catalogues are never cached.
- Endpoints (each `Depends(require_service_enabled("gift_card"))`): `GET /countries` → `{"data":{"countries":[...]}}`; `GET /products?country_code=&search=` → `{"data":{"products":[...]}}`; `POST /quote {product_id, country_code, amount, quantity}` → `{"data":{unit_price_ngn, cost_ngn, fee, total, quantity, amount, currency}}`. Errors: 400 `UNKNOWN_GIFT_CARD_PRODUCT`, 422 `INVALID_GIFT_CARD_AMOUNT`, 422 validation for quantity outside `1..GIFT_CARD_MAX_QUANTITY`, 503 with the existing provider-unavailable code used by other bill catalogues on `SogoTemporaryError`. Response envelope and error helpers: copy the education endpoints.

- [ ] Tests: `test_price_zero_markup` (unit 163400, qty 1, 0% → fee 0, total 163400.00), `test_price_markup_rounds_up` (unit 1000.01, qty 3, 2.5% → cost 3000.03, fee 75.01, total 3075.04), `test_countries_filtered_by_allow_list` (`GIFT_CARD_ALLOWED_COUNTRIES="US"` → only US), `test_products_filtered_by_allowed_ids`, `test_products_cached` (second call makes no Sogo call), `test_quote_rejects_amount_not_in_fixed_list` (Amazon 30 → 422), `test_quote_range_bounds` (Steam 4 → 422, 500 → ok), `test_quote_quantity_6_rejected`, `test_catalogue_503_when_flag_off`, `test_catalogue_provider_down_503`.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): catalogue, pricing and quote`.

### Task B4: Purchase (money path)

**Files:** modify `app/services/bill_service.py` (add `purchase_gift_card`, a `gift_card` branch in `apply_provider_result` delegating to B5), `app/services/gift_card_service.py` (velocity), `app/api/v1/endpoints/gift_cards.py` (purchase route); test `tests/api/test_gift_cards_purchase.py`, `tests/services/test_gift_card_velocity.py`.

**Consumes:** B2 client, B3 `GiftCardService.get_product/validate_amount/quote`, `price_gift_card`.
**Produces:**
- `SOGO_IDEMPOTENCY_NAMESPACE = uuid.UUID("6f1d3c2a-9b7e-4c55-8a10-3e2f5d7b9c41")` and `sogo_idempotency_key(reference: str) -> str` (`str(uuid5(ns, reference))`) in `gift_card_service.py`.
- `GiftCardService.check_velocity(user, total: Decimal) -> None` raising `GiftCardLimitExceeded(reason)` with reason in `per_tx | daily_amount | daily_count | account_age`; window rolling 24 h over this user's `gift_card` txs in `pending|processing|success`.
- `BillService.purchase_gift_card(*, user, product_id: int, country_code: str, amount: Decimal, quantity: int, expected_amount: Decimal) -> BillResult`: product + amount + velocity + live quote (raise `PriceChanged` when `total != expected_amount`), all before a tx exists; meta per spec 5.1 including `sogo_idempotency_key` computed after `TransactionService.create`: set it inside `provider_fn` before the Sogo call and `flush`. `_execute_bill(tx_type=gift_card, amount=total, fee=fee, meta=..., provider_fn=...)`. `provider_fn(reference)` calls `sogo.buy(..., expected_amount_ngn=total - fee, idempotency_key=sogo_idempotency_key(reference))` and returns `BillPurchaseResponse(request_id=reference, transaction_id=<sogo reference>, status=pending, code="sogo_processing", requested_amount_ngn=total - fee, delivered_amount_ngn=0, ...)`; maps `SogoPermanentError` → `ProviderPermanentFailure(f"sogo:{code}")` and `SogoTemporaryError` → `ProviderTemporaryFailure`. Log ERROR (no body) when code is `insufficient_funds`.
- `apply_provider_result` gift_card branch, pending: store `meta.sogo_reference`, `meta.sogo_acknowledged=True`, `meta.sogo_status="processing"`; stay processing.
- Route `POST /bills/gift-cards` body `GiftCardPurchaseRequest{product_id: int, country_code: str (2 letters, upper-cased), amount: Decimal > 0, quantity: int 1..5, expected_amount: Decimal > 0}`; same structure as `purchase_education` (`require_idempotency_key`, `require_full_auth_gates`, `require_pin_token`, `ensure_service_enabled("gift_card")`, `idem.hash_body(endpoint="/bills/gift-cards")`, `lookup_or_acquire`, `_track_reference`, error mapping, `idem.store`), limiter `30/minute`. Response `{"data":{reference, status, amount, quantity}}` with 201 like education. Errors: 422 `GIFT_CARD_LIMIT` with `details.reason`, 409 `PRICE_CHANGED`, plus all existing bill error codes (insufficient balance, spend lock, PIN).

- [ ] Tests: `test_purchase_debits_and_stays_processing` (wallet down by total, tx `processing`, `meta.sogo_reference` set, fake `buy_calls[0].expected_amount_ngn == total - fee`, `idempotency_key == sogo_idempotency_key(reference)`), `test_purchase_markup_fee_recorded` (2% → `tx.fee`), `test_purchase_price_changed_no_tx`, `test_purchase_requires_pin_token` (401 `PIN_TOKEN_REQUIRED`), `test_purchase_insufficient_balance_no_sogo_call`, `test_purchase_permanent_error_refunds` (fake `will_fail_buy(..., "insufficient_funds")` → tx `failed`, one refund row, wallet restored), `test_purchase_timeout_holds` (RF4: `will_timeout_buy` → `processing`, no refund row), `test_purchase_replay_same_key_returns_cached`, `test_purchase_in_flight_409` (RF3: sentinel held → 409 `TX_IN_FLIGHT`, `len(buy_calls) == 1`), `test_purchase_flag_off_503`; velocity `test_per_tx_limit`, `test_daily_amount_limit_counts_processing`, `test_daily_count_limit`, `test_failed_txs_not_counted`, `test_new_account_blocked`.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): wallet purchase via Sogo`.

### Task B5: Finalisation, codes, refunds, masking, notification (money path)

**Files:** modify `app/services/gift_card_service.py` (finaliser), `app/services/delivered_items.py`, `app/utils/masking.py`, `app/services/notification_service.py`, `app/workers/tasks/notification_tasks.py` if events are registered there; test `tests/services/test_gift_card_finalise.py`, `tests/services/test_delivered_items.py`, `tests/utils/test_masking.py`.

**Produces:**
- `parse_gift_card_codes(raw: list) -> list[dict]` in `delivered_items.py`: per element `{"kind":"gift_card","value": first of code|card_code|redemption_code|card_number|pin_code, "serial": card_number|serial|serial_number when not used as value, "pin": pin|card_pin|pin_code when not used as value, "url": claim_url|url|redemption_url|link, "expires_at": expiry|expires_at|expiry_date}`; drop elements with no value and no url; a string element becomes `{"kind":"gift_card","value": s}`; log key names only on a skipped element.
- `class GiftCardFinaliser(db, tx_service, wallet, bill_service)` with:
  - `apply_sogo_status(tx: Transaction, status: str, *, sogo_reference: str | None, source: str) -> str` (caller holds the row lock; returns an outcome string). Rules (spec 5.7): `processing` → store ack, hold; `completed` → if not final: transition `success`, `codes_status="pending"`, `meta.sogo_status="completed"`, enqueue `fetch_gift_card_codes.delay(tx.reference)` after commit, return `completed`; if already success → `already_processed`; `failed|refunded|cancelled` → if not final: transition `failed`, `_refund_and_credit(amount=tx.amount)`, failure notification, return `refunded`; if tx is `success` → set `needs_ops_review`, ERROR log, return `ops_review`; if tx already failed/refunded → `already_processed`.
  - `store_codes(tx: Transaction, raw_codes: list) -> bool`: under lock, first write wins; writes `delivered_items`, `codes_status="delivered"`, sends `gift_card_delivered` push once (guard `meta.codes_notified`); returns False when nothing parsable (leaves `pending`).
- Masking: `mask_tx_meta` also masks `pin` and `url` on every delivered item (`_mask_value`, `url` → `****` only); `scrub_vtpass_payload` / a new `scrub_sogo_payload` removes `gift_card_codes` (add to `_SECRET_KEYS` as `gift_card_codes`).
- Notification `NotificationEvent.gift_card_delivered`: push title "Gift card ready", body "Your {brand} gift card is ready. Open the app to see it."; no email body with the code (push only, spec 5.6). Failure uses the existing `bill_failure_refund`.

- [ ] Tests: `test_completed_marks_success_and_enqueues_fetch`, `test_completed_twice_is_idempotent` (RF1: second call `already_processed`, one `TransactionEvent` to success), `test_failed_then_refunded_one_refund` (RF2: one refund row, wallet credited once), `test_refunded_after_success_goes_to_ops_review` (no refund row), `test_store_codes_first_write_wins_and_notifies_once`, `test_store_codes_nothing_parsable_keeps_pending`; delivered items `test_parse_code_pin_url`, `test_parse_card_number_only`, `test_parse_unknown_keys_skipped_without_values_in_log` (RF5, `caplog` text lacks the value), `test_parse_string_element`; masking `test_mask_gift_card_item_value_pin_url`, `test_scrub_removes_gift_card_codes`.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): finalise Sogo outcomes and store codes`.

### Task B6: Webhook (money path)

**Files:** modify `app/api/v1/endpoints/webhooks.py`; test `tests/api/test_webhooks_sogo.py`.

**Consumes:** B2 `verify_sogo_signature`, B5 `GiftCardFinaliser.apply_sogo_status`.
**Produces:** `POST /webhooks/sogo` (limiter like VTPass, 60/minute): read raw body; 500 `{"error":"not_configured"}` if `SOGO_WEBHOOK_SECRET` unset; 401 on bad signature; `ping` → 200; dedupe `WebhookEvent(provider="sogo", provider_event_id=payload["id"], event_type=payload["event"], raw=scrub_sogo_payload(payload))` (IntegrityError → 200 `deduped`); find tx `type=gift_card` by `meta.sogo_idempotency_key == data.idempotency_key`, else `meta.sogo_reference == data.reference` (use SQLAlchemy JSON element comparison that works on SQLite and Postgres); unknown → 200 `unknown_reference`; lock `FOR UPDATE` with `populate_existing`; map event `transaction.completed|failed|refunded|cancelled` → status `completed|failed|refunded|cancelled`; call `apply_sogo_status(source="webhook")`; commit; mark event processed; 200 `{"ok":true,"outcome":...}`. `KycCapExceeded` on the refund credit → rollback, 422 (Sogo retries), like VTPass.

- [ ] Tests: `test_bad_signature_401`, `test_unset_secret_500`, `test_ping_200`, `test_completed_marks_success`, `test_duplicate_event_deduped` (same `id` twice → one success event), `test_failed_refunds_once` then `transaction.refunded` with a new event id → still one refund row (RF2), `test_unknown_reference_200`, `test_lookup_by_sogo_reference_fallback`, `test_stored_raw_has_no_codes`.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): signed Sogo webhook`.

### Task B7: Reconcile sweep, code fetch, admin requery (money path)

**Files:** create `app/workers/tasks/gift_card_tasks.py`; modify `app/workers/celery_app.py` (beat: `reconcile-gift-cards-every-2min`, `fetch-pending-gift-card-codes-every-2min`), `app/services/admin_service.py` (`_requery_bill` routes `gift_card` to the Sogo path); test `tests/workers/test_gift_card_tasks.py`, `tests/api/test_admin_requery_gift_card.py`.

**Produces:**
- `reconcile_gift_cards()` (Celery task, `asyncio.run` like `reconcile_pending_bills`): `gift_card` txs in `pending|processing` older than 30 s, limit 50; commit before each await; lookup `get_transaction(sogo_reference or sogo_idempotency_key)`; re-lock with `populate_existing`, skip final; apply `apply_sogo_status(source="reconcile")`. `SogoNotFound` NEVER refunds by itself (spec 5.7): acknowledged → hold; unacknowledged and age ≥ 30 min → `replay_buy(tx)` = `sogo.buy(...)` with the SAME `sogo_idempotency_key` and the body rebuilt from meta (`product_id`, `face_amount`, `quantity`, `expected_amount_ngn = tx.amount - tx.fee`); a returned transaction → store `sogo_reference`, `sogo_acknowledged=True`, apply its status (usually hold); `SogoPermanentError` with code in `{"insufficient_funds","validation_failed","out_of_stock","price_changed","invalid_product","product_not_found","amount_exceeds_expected"}` or any 400/422 Sogo error → refund via `apply_sogo_status(status="failed")` reason `sogo_replay_rejected:{code}`; other permanent (401/403 auth/KYB) or temporary → hold, increment `meta.sogo_replay_attempts`; at 5 attempts or 6 h → `needs_ops_review` + ERROR, no refund. Under 30 min → hold. `SogoTemporaryError` or held for 6 h → `meta.needs_ops_review=True` + ERROR once (`_flag_held_for_ops` pattern), no refund. Gift cards stay OUT of `REFUNDABLE_ON_FAILURE`; add a test that `TransactionType.gift_card not in REFUNDABLE_ON_FAILURE`.
- `fetch_gift_card_codes(reference: str)` task: skip unless `codes_status == "pending"`; Redis throttle `sogo:poll:{reference}` `SET NX EX 10`; `get_transaction(sogo_reference)`; `store_codes`. `fetch_pending_gift_card_codes()` sweep: success txs with `codes_status=="pending"`; older than 24 h → `codes_status="ops_review"`, `needs_ops_review`, ERROR once; else `fetch_gift_card_codes(reference)` inline.
- Admin requery for `gift_card`: same lookup + `apply_sogo_status(source="admin")`; if success with codes pending, try `fetch_gift_card_codes` inline.

- [ ] Tests: `test_reconcile_completed_finalises`, `test_reconcile_processing_holds`, `test_reconcile_404_unacknowledged_after_30min_replays_same_key` (fake `buy_calls[-1].idempotency_key` equals the original, body equal), `test_replay_returns_transaction_holds_and_acknowledges` (no refund row), `test_replay_definitive_error_refunds_once`, `test_replay_temporary_holds_then_ops_review_after_5` (no refund row), `test_reconcile_404_unacknowledged_before_30min_holds`, `test_reconcile_404_acknowledged_never_refunds_or_replays` (RF4; simulates sandbox always-404 after a 201), `test_reconcile_temporary_6h_flags_ops_no_refund`, `test_gift_card_not_in_vtpass_sweep_set`, `test_fetch_codes_stores_and_notifies`, `test_fetch_codes_throttled`, `test_pending_codes_24h_ops_review`, admin `test_requery_gift_card_completed`.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): reconcile sweep, code fetch and admin requery`.

### Task B8: Docs and live captures (lead session, not a subagent)

- [ ] `scripts/capture_gift_cards.py`: runs against the local API with Sogo sandbox keys, writes request/response JSON to `docs/captures/gift-cards/` (placeholders for ids and tokens).
- [ ] SOP `docs/sop/2026-11-27-gift-cards-sogo.md`, master checklist section, `docs/fe-integration-guide-gift-cards.md` with captured bodies and a verification table (codes retrieval marked not verified live).
- [ ] `.env.example` lines for every new setting (no values).

---

## Mobile (`timpbills`, commit on `main`, never push)

### Task M1: Data layer, routes, tile

**Files:** create `lib/features/gift_cards/domain/gift_card_repository.dart`, `lib/features/gift_cards/data/{http_gift_card_repository.dart,fake_gift_card_repository.dart,gift_card_repository_provider.dart}`, `lib/features/gift_cards/data/dto/{gift_card_country.dart,gift_card_product.dart,gift_card_quote.dart,gift_card_purchase.dart}`; modify `lib/core/routes/routes.dart` (`giftCards='/bills/gift-cards'`, `giftCardBrand='/bills/gift-cards/brand'`, `giftCardStatus='/bills/gift-cards/status'`), `lib/core/routes/app_router.dart` (placeholder pages until M2 to M4), `lib/core/network/money_paths.dart` (`'/bills/gift-cards'` only), `lib/features/dashboard/presentation/widgets/services_catalog.dart` (`kGiftCardEntry`, in the group that already holds `kWeysureEntry`, placed before it; `'gift_card'` in `kShippedServiceIds`), doc comments in `enabled_services_provider.dart` and `catalog_repository.dart`. Tests: `test/features/gift_cards/http_gift_card_repository_test.dart`, `test/core/network/money_paths_test.dart`, `test/features/dashboard/pages/all_services_page_test.dart`.

**Produces:** `abstract class GiftCardRepository { Future<List<GiftCardCountry>> countries(); Future<List<GiftCardProduct>> products({String? countryCode, String? search}); Future<GiftCardQuote> quote(GiftCardQuoteRequest); Future<GiftCardPurchaseResponse> purchase(GiftCardPurchaseRequest); }`; DTO fields mirror backend B3/B4 JSON (snake_case); `GiftCardProduct.isRange`, `fixedAmounts`, `minAmount`, `maxAmount`; `giftCardRepositoryProvider` (keepAlive); fake with call logs and one-shot errors like `FakeEducationRepository`.
- `kGiftCardEntry`: `id 'gift_card'`, label `'Gift cards'`, icon `Icons.card_giftcard_rounded`, `serviceFlag 'gift_card'`, `isNew: true`, `routeOrNull: Routes.giftCards`, a tint from `BrandTokens`.

- [ ] Tests: `purchase posts to /bills/gift-cards with expected_amount`, `products passes country_code`, money path `'/bills/gift-cards'` is a money path and `'/bills/gift-cards/quote'` is not, all services `shows Gift cards in the Weysure group before Weysure when enabled`, `hides Gift cards when flag off`.
- [ ] `dart run build_runner build --delete-conflicting-outputs` only if new freezed/riverpod files need it; stage only generated files for new sources.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): data layer, routes and services tile`.

### Task M2: Brand list page

**Files:** create `lib/features/gift_cards/presentation/pages/gift_cards_page.dart`, `lib/features/gift_cards/presentation/widgets/gift_card_country_sheet.dart`, controllers `lib/features/gift_cards/presentation/controllers/{gift_card_country_provider.dart,gift_card_products_provider.dart}`; test `test/features/gift_cards/gift_cards_page_test.dart`.

Country chip at top (opens the full-width country sheet with search; default first allowed country, `US` if present), search field, 3-column brand grid (`BillCard` with logo `Image.network` + fallback icon, brand name), shimmer while loading, `ErrorRetryView` on error, empty state "No gift cards for this country yet". Tap → `context.push(Routes.giftCardBrand, extra: product)`.

- [ ] Tests: `renders brands for default country`, `changing country reloads products`, `search filters by name`, `error shows retry`.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): brand list page`.

### Task M3: Brand detail, quote, confirm, pay

**Files:** create `lib/features/gift_cards/presentation/pages/gift_card_brand_page.dart`, `lib/features/gift_cards/presentation/widgets/gift_card_confirm_sheet.dart`; modify `lib/core/widgets/payment/payment_summary.dart` (`PaymentSummary.giftCard({required String brand, required String countryName, required String faceValue, required int quantity, required double amount})`); test `test/features/gift_cards/gift_card_brand_page_test.dart`.

Header with logo, brand, region line "Works in {country} only". Fixed amounts → `BillChipGrid` of `"{currency} {amount}"`; range → `AmountInput` with min/max hint. Quantity stepper 1 to 5. Debounced (400 ms) quote → "You pay ₦X" (`InfoNote` when markup fee > 0: "Includes ₦Y service fee"). Continue → confirm sheet: brand, large region text "Only works in {country}", face value x quantity, total, note "Gift cards cannot be refunded once the code is delivered.", checkbox "I understand this card only works in {country}" gating the Pay button. Pay → `showPaymentSheet<GiftCardPurchaseResponse>(statusRoute: Routes.giftCardStatus, summary: PaymentSummary.giftCard(...), submit: ...)`; success → `context.go('${Routes.giftCardStatus}?ref=...')`. Errors: `PRICE_CHANGED` re-quotes and shows the new price; `GIFT_CARD_LIMIT` shows a message by reason (`per_tx` "That is above the limit for one gift card purchase.", `daily_amount`/`daily_count` "You have reached today's gift card limit. Try again tomorrow.", `account_age` "Gift cards unlock 24 hours after you sign up."); `SERVICE_UNAVAILABLE` invalidates `enabledServicesProvider`. Wallet balance below total → show "Top up wallet" button to `Routes.fundWallet` instead of Pay (no auto-resume in v1).

- [ ] Tests: `fixed denominations render as chips`, `range validates bounds`, `quote shows you pay`, `pay disabled until region confirmed`, `submits expected_amount equal to quote total`, `price changed re-quotes`, `limit error shows message`.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): denomination, quote and confirm flow`.

### Task M4: Status, reveal, history

**Files:** create `lib/features/gift_cards/presentation/pages/gift_card_status_page.dart`; modify `lib/core/widgets/feedback/delivered_items_list.dart` (`gift_card` kind: label "Gift card code", optional rows Card number, PIN, Claim link, each with Copy; `parseAll` reads `pin`, `url`), `lib/features/transactions/domain/tx_display.dart` (`gift_card` → `"{brand} gift card"`), `lib/features/dashboard/presentation/widgets/transaction_list_item.dart` (icon `card_giftcard`), `lib/features/transactions/presentation/controllers/transactions_filter_controller.dart` (bills list), `lib/features/transactions/presentation/widgets/shared/tx_detail_components.dart` (rows Brand, Region, Face value), `lib/features/transactions/presentation/widgets/transaction_detail_view.dart` ("How to redeem" from `meta.redeem_instructions` and "Your code is on its way" when `codes_status == 'pending'`); tests `test/features/gift_cards/gift_card_status_page_test.dart`, `test/core/widgets/feedback/delivered_items_list_test.dart`, `test/features/transactions/domain/tx_display_test.dart`.

Status page = `EducationStatusPage` polling cadence (3 s for 30 s, then 15 s, 2 min deadline). Classify: failed/refunded → failed ("Your money is back in your wallet." when a refund exists); success with items → ready (reveal codes + How to redeem); success with `codes_status` pending → "Your code is on its way. We will notify you when it is ready." with "View transaction"; processing → still processing copy.

- [ ] Tests: `ready shows code with copy`, `success with pending codes shows on its way`, `failed shows refund copy`, `gift card item renders pin and claim link`, `title uses brand`.
- [ ] Fail, implement, pass. Commit `feat(gift-cards): status, reveal and history`.

### Task M5: Mobile docs (lead session)

- [ ] SOP `docs/sop/2026-11-27-gift-cards.md`, checklist section in `docs/checklist/master-build-checklist.md`. Commit.
