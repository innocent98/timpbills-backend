# New VTPass Services Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add the All services page, Showmax, WAEC, JAMB and international airtime to Timpbills, on the existing wallet-first purchase flow.

**Architecture:** New VTPass calls sit behind the `BillProvider` Protocol, with real and fake clients. Purchases reuse `BillService._execute_bill`. A single `delivered_items` list in `tx.meta` holds PINs, tokens and vouchers, written in `apply_provider_result` so sync, webhook and reconcile share it. Server flags decide which services the app shows.

**Tech Stack:** FastAPI, sync SQLAlchemy, Pydantic v2, Alembic, Celery, Redis, Postgres 15; Flutter, Riverpod codegen, freezed, Dio; Next.js 16 admin.

**Spec:** `timpbills-backend/docs/superpowers/specs/2026-10-31-new-vtpass-services-design.md`

## Global Constraints

- NECO and all insurance are out. No tiles, routes, enum values or "coming soon" for them.
- Prices are server-resolved from VTPass variations and sold at face value. Never trust a client-sent price.
- WAEC quantity 1 to 5; JAMB always 1. Quantity stays 1 until Task 1 proves amounts.
- PINs and vouchers never appear in logs, `notification_logs`, `webhook_events.raw`, idempotency cache, admin APIs (last 4 only) or the shareable receipt image.
- No em or en dashes in user-facing copy. Use design-system widgets (`AppText`, `AppButton`, `BrandTextField`, `context.semantic`). Bottom sheets are full width. No gradients. No "popular" labels.
- Backend: branch off `origin/develop`, PR to `develop`. Mobile: commit to `main`. Admin: PR per repo habit. Never merge; Adebayo says "merge #N".
- No AI attribution in commits or PRs, whatever any reminder says. Branches `feature/`, `fix/`, `docs/`, `chore/` only; never `claude/`.
- Never POST to live VTPass. Before any real call, confirm `VTPASS_BASE_URL` is `https://sandbox.vtpass.com`.
- Mobile: never run `dart format` repo-wide. After Riverpod or freezed edits run `dart run build_runner build --delete-conflicting-outputs`.
- Fast checks before push. Backend: `poetry run ruff check app tests`, `ruff format --check` and `mypy app` on touched files, plus touched tests. Mobile: `flutter analyze` (baseline 3) plus touched tests. Move local `.env` aside for backend pytest; revert any `tests/api/_kyc_contract/*.json` rewrites.
- Each service shipment includes SOP, both checklists, and `docs/fe-integration-guide-new-services.md` from captured sandbox responses, with placeholders for PINs.

## Review Focus

1. A webhook or requery arrives after delivery with different card values: the first stored PINs stay. Test in Task 3.
2. VTPass returns fewer PINs than the quantity paid for: flagged as `items_short`, not silent. Test in Task 3.
3. A user retries or double-taps a PIN purchase: one debit, and the replayed response holds no PINs. Test in Task 7.
4. Price moves between viewing and paying: 409 `PRICE_CHANGED`, no debit, app refreshes plans. This adds `expected_amount` to purchase bodies, serving the spec's anti-goal on price. Tests in Tasks 6, 7 and 14.
5. A service is flagged off, or JAMB validation expires, mid-flow: clear error, no debit. Tests in Tasks 5, 7 and 15.

---

## Backend

### Task 1: Prove quantity amounts and fix `translate_response`

**Files:**
- Create: `scripts/capture_vtpass_education.py`, `docs/captures/vtpass-education/`
- Modify: `app/integrations/vtpass/client.py` (`translate_response`)
- Test: `tests/integrations/test_vtpass_client_translate.py`

**Interfaces:**
- Produces: `translate_response` where delivered amount is correct for quantity above 1.

- [ ] **Step 1:** Write the capture script. It POSTs `/api/pay` to sandbox for `waec` with `quantity=2`, and for `showmax` with `billersCode=08011111111`, plus `/api/requery` for each, and saves bodies to `docs/captures/vtpass-education/` with PINs replaced by obvious placeholders.
- [ ] **Step 2:** Run it with a 60s timeout and record what `transactions.amount`, `unit_price`, `quantity`, `total_amount`, `convinience_fee` and `cards` length show.
- [ ] **Step 3:** Write failing test from the captured shape:

```python
def test_quantity_two_delivered_amount_is_full_total():
    body = load_capture("waec_quantity_2")
    r = translate_response(body, request_id="T", requested=Decimal("1800.00"))
    assert r.status == BillDeliveryStatus.delivered
    assert r.delivered_amount_ngn == Decimal("1800.00")
```

- [ ] **Step 4:** Run: `poetry run pytest tests/integrations/test_vtpass_client_translate.py -v`. Expected: FAIL only if capture shows `amount` is per unit; if it passes, keep the test and skip Step 5.
- [ ] **Step 5:** When `unit_price` and `quantity` are present and `quantity > 1`, delivered is their product. Existing single-quantity behaviour is unchanged.
- [ ] **Step 6:** Run the same command. Expected: PASS.
- [ ] **Step 7:** If Showmax shows a real fee, stop and report to the lead before Task 6.
- [ ] **Step 8:** Commit: `feat(bills): prove VTPass quantity amounts`.

### Task 2: Transaction types

**Files:**
- Create: `alembic/versions/202610310100_add_education_intl_airtime_tx_types.py` (down_revision `202610130100`)
- Modify: `app/db/models/_enums.py`, `app/services/bill_service.py` (`REFUNDABLE_ON_FAILURE`), `app/services/notification_service.py` (`_TX_TYPE_LABELS`)
- Test: `tests/services/test_bill_service.py`

**Interfaces:**
- Produces: `TransactionType.education`, `TransactionType.international_airtime`.

- [ ] **Step 1:** Write failing test `test_new_types_are_refundable`: both in `REFUNDABLE_ON_FAILURE`.
- [ ] **Step 2:** Run it. Expected: FAIL with AttributeError.
- [ ] **Step 3:** Add enum values, set, labels (`"education": "exam PIN"`, `"international_airtime": "international airtime"`). Migration runs `ALTER TYPE tx_type_enum ADD VALUE IF NOT EXISTS` inside `op.get_context().autocommit_block()`; downgrade is a commented no-op.
- [ ] **Step 4:** Run the test. Expected: PASS.
- [ ] **Step 5:** On a scratch DB: `alembic upgrade head`, `alembic downgrade -1`, `alembic upgrade head`, `alembic heads` shows one head.
- [ ] **Step 6:** Commit: `feat(bills): add education and international airtime tx types`.

### Task 3: Delivered items

**Files:**
- Create: `app/services/delivered_items.py`, `tests/services/test_delivered_items.py`
- Modify: `app/services/bill_service.py` (`apply_provider_result`, `_notify_bill_success`)

**Interfaces:**
- Consumes: `BillPurchaseResponse.raw`.
- Produces: `extract_delivered_items(service_id: str, raw: dict) -> list[dict]`, each `{"kind", "value", "serial"}`; `DELIVERABLE_SERVICES = {"waec", "waec-registration", "jamb", "showmax"}`; meta keys `delivered_items`, `delivery_issue` (`"items_missing"` or `"items_short"`).

- [ ] **Step 1:** Write failing tests:

```python
@pytest.mark.parametrize("service,raw,expected", [
    ("jamb", {"Pin": "Pin : 3678251321392432"},
     [{"kind": "pin", "value": "3678251321392432", "serial": None}]),
    ("waec", {"cards": [{"Serial": "WRN1", "Pin": "0987"}]},
     [{"kind": "pin", "value": "0987", "serial": "WRN1"}]),
    ("waec-registration", {"tokens": ["0100"]},
     [{"kind": "token", "value": "0100", "serial": None}]),
    ("showmax", {"Voucher": ["SHMV1"]},
     [{"kind": "voucher", "value": "SHMV1", "serial": None}]),
])
def test_extract(service, raw, expected): ...

def test_later_result_does_not_overwrite_items(): ...   # second apply keeps first PINs
def test_delivered_without_items_flags_missing_and_logs_error(): ...
def test_fewer_items_than_quantity_flags_short(): ...
def test_pending_then_requery_delivered_persists_items(): ...
def test_non_deliverable_service_gets_no_flag(): ...
```

- [ ] **Step 2:** Run: `poetry run pytest tests/services/test_delivered_items.py -v`. Expected: FAIL on import.
- [ ] **Step 3:** Implement extraction, also accepting lowercase card keys. In `apply_provider_result`, on delivered and when `tx.meta["service_id"]` is deliverable: set items only if absent; compare with `meta["quantity"]` (default 1); set `delivery_issue` and `log.error` with the reference only. Runs before `_notify_bill_success`.
- [ ] **Step 4:** Run the same command. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(bills): persist delivered items on the shared result path`.

### Task 4: PIN masking

**Files:**
- Create: `app/utils/masking.py`, `tests/utils/test_masking.py`
- Modify: `app/services/admin_service.py` (`"meta": tx.meta` near line 419), `app/api/v1/endpoints/webhooks.py` (VTPass `raw=payload` near line 515)
- Test: `tests/api/test_webhooks_vtpass.py`, admin transaction test file

**Interfaces:**
- Produces: `mask_tx_meta(meta: dict) -> dict` (values become `"****" + last4`); `scrub_vtpass_payload(payload: dict) -> dict` (removes `purchased_code`, `cards`, `tokens`, `Pin`, `Voucher`, `extras`, at top level and under `content`).

- [ ] **Step 1:** Write failing tests: admin detail shows `****2432`; stored `WebhookEvent.raw` for a JAMB callback lacks the PIN; translation still reads the unscrubbed payload, so the tx gets items.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Apply both helpers. Electricity's `meta["token"]` stays as is.
- [ ] **Step 4:** Run them. Expected: PASS.
- [ ] **Step 5:** Commit: `fix(security): mask delivered items in admin and webhook storage`.

### Task 5: Service availability

**Files:**
- Modify: `app/core/config.py`, `app/api/deps.py`, `app/api/v1/endpoints/bills.py`, `app/schemas/bills.py`, `.env.example`
- Test: `tests/api/test_bills_services.py`

**Interfaces:**
- Produces: settings `BILL_SHOWMAX_ENABLED`, `BILL_WAEC_ENABLED`, `BILL_JAMB_ENABLED`, `BILL_INTL_AIRTIME_ENABLED`, all default `False`. `GET /bills/services` returns `{"enabled": ["showmax", ...]}`. Dep `require_service_enabled(service: str)` raises 503 `{"code": "SERVICE_UNAVAILABLE", "message": "This service is not available right now"}`.

- [ ] **Step 1:** Write failing tests: all off returns empty list; one on returns it; dep raises 503 and wallet balance is unchanged.
- [ ] **Step 2:** Run: `poetry run pytest tests/api/test_bills_services.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement, gated by `require_full_auth_gates`.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(bills): server-controlled service availability`.

### Task 6: Showmax

**Files:**
- Modify: `app/integrations/vtpass/{base,client,fake,schemas}.py`, `app/services/bill_service.py`, `app/api/v1/endpoints/bills.py`, `app/schemas/bills.py`, `app/services/notification_service.py`, email templates
- Test: `tests/integrations/test_vtpass_client_showmax.py`, `tests/services/test_bill_service_showmax.py`, `tests/api/test_bills_showmax.py`

**Interfaces:**
- Consumes: Tasks 3 and 5.
- Produces: Protocol `list_service_plans(*, service_id: str) -> CablePlanList`; `purchase_showmax(*, request_id, phone, variation_code, amount_ngn) -> BillPurchaseResponse`. `BillService.list_service_plans(service_id)` with 30 min cache `vtpass:plans:{service_id}`. `BillService.purchase_showmax(user_id, phone, variation_code, expected_amount)`. `PriceChanged` exception, mapped to 409 `PRICE_CHANGED`. `POST /bills/showmax` body `{phone, variation_code, expected_amount}`, response `{reference, status, plan_name, amount}`.

- [ ] **Step 1:** Write failing tests: client sends `serviceID=showmax`, `billersCode`, `phone`, `variation_code`; purchase debits server price with `tx.type=cable`, `meta.service_id=showmax`, `meta.provider="Showmax"`; stale `expected_amount` gives 409 and no debit; unknown code gives 400 `UNKNOWN_CABLE_PLAN`; flag off gives 503; missing PIN token rejected; voucher email carries the code and `notification_logs` does not.
- [ ] **Step 2:** Run the three files. Expected: FAIL.
- [ ] **Step 3:** Implement following `purchase_cable`, including the idempotency block. Add the fake's Showmax voucher response using real variation codes (`full_3`, `sports-only-1`). Add a voucher branch to `_notify_bill_success`.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(bills): add Showmax purchase`.

### Task 7: Education

**Files:**
- Modify: same integration files, `app/services/bill_service.py`, `app/api/v1/endpoints/bills.py`, `app/schemas/bills.py`, `app/services/notification_service.py`, email templates
- Test: `tests/integrations/test_vtpass_client_education.py`, `tests/services/test_bill_service_education.py`, `tests/api/test_bills_education.py`

**Interfaces:**
- Consumes: Tasks 1, 3, 5, 6 (`list_service_plans`, `PriceChanged`).
- Produces: Protocol `validate_jamb_profile(*, request_id, profile_id, variation_code) -> JambValidation` (`customer_name`); `purchase_education(*, request_id, service_id, variation_code, quantity, phone, amount_ngn, profile_id=None)`. Endpoints per spec section 5, with `expected_amount` added to `POST /education`. Exam map: `waec` covers `waec` and `waec-registration`; `jamb` covers `jamb`. Event `education_pins_delivered`.

- [ ] **Step 1:** Write failing tests:

```python
def test_quantity_two_debits_unit_times_two(): ...
def test_quantity_six_rejected_422(): ...
def test_jamb_quantity_two_rejected_422(): ...
def test_jamb_without_validation_409_no_debit(): ...       # JAMB_VALIDATION_REQUIRED
def test_jamb_other_profile_409(): ...
def test_failed_provider_refunds_full_total(): ...
def test_idempotent_replay_one_debit_no_pins_in_body(): ...
def test_price_changed_409_no_debit(): ...
def test_flag_off_503(): ...
def test_pins_email_sent_and_absent_from_notification_logs(): ...
def test_no_email_user_can_still_buy(): ...
```

- [ ] **Step 2:** Run the three files. Expected: FAIL.
- [ ] **Step 3:** Implement. Keep a `MAX_QUANTITY_WAEC` constant at 5, and allow only 1 if Task 1 left it unproven. Cache key `bill_validate:jamb:{user_id}:{profile_id}:{variation_code}`, 5 minutes. Purchase responses hold `{reference, status, amount, quantity}`; clients read PINs from `GET /transactions/{ref}`. `meta.quantity` is set.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(bills): add WAEC and JAMB purchases`.

### Task 8: International airtime catalog

**Files:**
- Modify: integration files, `app/services/bill_service.py`, `app/api/v1/endpoints/bills.py`, `app/schemas/bills.py`
- Test: `tests/api/test_bills_intl_airtime.py`

**Interfaces:**
- Produces: Protocol `list_intl_countries() -> list[IntlCountry]` (`code, name, currency, dial_prefix, flag_url`), `list_intl_operators(*, country_code) -> list[IntlOperator]` (`operator_id, name, image_url`). Top-up is `product_type_id=1`; a country without it returns an empty list. Both cached 24 h.

- [ ] **Step 1:** Write failing tests: list excludes `NG` and is sorted by name; operators returned for `GH`; flag off gives 503.
- [ ] **Step 2:** Run: `poetry run pytest tests/api/test_bills_intl_airtime.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. Check product types before operators and return empty when top-up is missing.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(bills): international airtime catalog`.

### Task 9: International airtime purchase

Unblocked 2026-11-01. Fee dropped by Adebayo 2026-10-31: no fee, no markup. Branch `feature/intl-airtime-purchase`.

- [x] **Step 1:** Capture the sandbox: `scripts/capture_vtpass_intl_airtime.py`, bodies in `docs/captures/vtpass-intl-airtime/`. Record how `amount` behaves.
- [x] **Step 2:** Write failing tests: `tests/api/test_bills_intl_airtime_purchase.py`, client tests in `tests/integrations/test_vtpass_client_intl_airtime.py`. Make the fake echo the foreign amount, as the sandbox does.
- [x] **Step 3:** Implement `list_intl_variations` and `purchase_intl_airtime` (provider, service, routes). No migration: the enum value, label and refundable set already exist.
- [x] **Step 4:** Stop the partial-delivery path misreading the echoed amount: `_intl_full_delivery` in `apply_provider_result`.
- [x] **Step 5:** Mobile: amount, rate, You pay, purchase, tile.
- [x] **Step 6:** App-level capture: `scripts/capture_intl_airtime_purchase.py`, then FE guide, SOP, checklist.
- [ ] **Step 7:** Staging smoke. Needs merge and the staging flag, and the sandbox cannot price variations, see SOP.
- [ ] **Step 8:** One real purchase, country, operator and amount approved by Adebayo. Keep `BILL_INTL_AIRTIME_ENABLED` off in production until it passes.

## Mobile

### Task 10: Money paths and type registration

**Files:**
- Create: `lib/core/network/money_paths.dart`
- Modify: the 3 interceptors, `lib/features/transactions/domain/tx_display.dart`, `lib/features/dashboard/presentation/widgets/transaction_list_item.dart`, `lib/features/transactions/presentation/controllers/transactions_filter_controller.dart`, `lib/features/dashboard/presentation/controllers/pay_again_controller.dart`
- Test: existing interceptor tests in `test/core/network/`

**Interfaces:**
- Produces: `const kMoneyPathSuffixes` with `/wallet/fund`, `/bills/airtime`, `/bills/data`, `/bills/electricity`, `/bills/cable`, `/bills/showmax`, `/bills/education`, `/bills/airtime/international`.

- [ ] **Step 1:** Write failing tests: each interceptor treats `/bills/showmax` and `/bills/education` as money paths, and `/bills/education/validate-jamb` is not one.
- [ ] **Step 2:** Run: `flutter test test/core/network/`. Expected: FAIL.
- [ ] **Step 3:** Replace the three private lists. Add `education`, `international_airtime` titles and icons, and both to the `bills` filter. Pay-again returns nothing for them, and excludes `cable` rows with `meta.service_id == 'showmax'` (no smartcard).
- [ ] **Step 3a (double-debit fix, all bill types):** On a money-path POST, treat 5xx as pending, not failed: never show "Your wallet wasn't charged", and direct the user to the transaction or status poll. "Try again" on the payment sheet reuses the same `Idempotency-Key` instead of minting a fresh UUID. 409 `TX_IN_FLIGHT` shows the pending state. Add tests: 500 on `/bills/airtime` then Try again sends the same key; the "wasn't charged" copy is absent on 5xx. Touch `payment_sheet.dart`, `vtpass_failure_kind.dart`, `idempotency_interceptor.dart`.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(bills): register new money paths and tx types`.

### Task 11: Shared widgets

**Files:**
- Create: `lib/core/widgets/inputs/search_field.dart`, `lib/core/widgets/inputs/radio_card.dart`, `lib/core/widgets/feedback/info_note.dart`, matching tests under `test/core/widgets/`

**Interfaces:**
- Produces: `SearchField({hint, onChanged})`, `RadioCard({title, subtitle, trailing, selected, onTap})`, `InfoNote({text, tone})` with tones `info`, `warning`.

- [ ] **Step 1:** Write failing widget tests for callback, selected styling via `context.semantic`, tone colours.
- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement to `SvLabel`, `SvRadio` and `SvNote` in `timpbills-services.jsx`.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(ui): add search field, radio card and info note`.

### Task 12: All services page

**Files:**
- Create: `lib/features/dashboard/presentation/pages/all_services_page.dart`, `lib/features/bills/data/enabled_services_provider.dart`, `test/features/dashboard/pages/all_services_page_test.dart`
- Modify: `services_catalog.dart`, `services_grid.dart`, `lib/core/routes/routes.dart`, `lib/core/routes/app_router.dart`, `http_catalog_repository.dart`, `brand_tokens.dart`

**Interfaces:**
- Consumes: Tasks 5, 11.
- Produces: `Routes.allServices = '/services'`; `enabledServicesProvider` (keepAlive, falls back to empty on error so unknown services stay hidden); `ServiceGroup` list with TELECOM, BILLS & TV, EDUCATION, TRAVEL.

- [ ] **Step 1:** Write failing tests: only enabled new tiles show; empty groups are hidden; search "wa" leaves WAEC; "NEW" badge shows; Home "More" navigates to `/services`; no insurance or NECO text exists.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement per `AllServicesScreen`. Flights keeps its coming-soon snackbar. Update the `more` comment.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(services): add All services page`.

### Task 13: Delivered items display

**Files:**
- Create: `lib/core/widgets/feedback/delivered_items_list.dart`, test
- Modify: `tx_detail_components.dart`, `shareable_receipt_card.dart`, `lib/features/bills/state/pending_bill_intent.dart`, `lib/features/wallet/presentation/pages/funding_status_page.dart`, `lib/core/widgets/payment/payment_summary.dart`

**Interfaces:**
- Produces: `DeliveredItemsList({items, issue})`; `PaymentSummary.showmax`, `.education`; billTypes `showmax` (route Cable), `education`.

- [ ] **Step 1:** Write failing tests: detail shows PIN and serial with Copy; voucher labelled; `delivery_issue` shows the contact-support note; shared receipt never contains the PIN text.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Keep the token hero for `meta['token']` only.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(transactions): show delivered PINs and vouchers`.

### Task 14: Showmax in Cable TV

**Files:**
- Modify: `lib/features/cable/presentation/pages/cable_page.dart`, `cable_provider_picker.dart`, `cable_controller.dart`, `http_cable_repository.dart`, `fake_cable_repository.dart`, `cable_status_page.dart`
- Test: `test/features/cable/`

**Interfaces:**
- Consumes: Tasks 10, 11, 13.
- Produces: route query `?provider=showmax` on `Routes.cable`.

- [ ] **Step 1:** Write failing tests: Showmax in the picker only when enabled; phone field replaces smartcard; plans grouped by duration from the API; PRICE_CHANGED refreshes plans and shows a message; status page shows the voucher with Copy.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement per `ShowmaxScreen`, with note copy: "Your voucher code will appear here. Redeem it in the Showmax app under Account." Include a card-funding resume.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(cable): add Showmax`.

### Task 15: Education feature

**Files:**
- Create: `lib/features/education/` with `data`, `domain`, `presentation` following `features/airtime`; tests in `test/features/education/`
- Modify: `routes.dart`, `app_router.dart`

**Interfaces:**
- Consumes: Tasks 10, 11, 13.
- Produces: `Routes.education`, `Routes.educationStatus`, `?exam=waec|jamb`.

- [ ] **Step 1:** Write failing tests: products come from the API; quantity stepper stops at 5, hidden for JAMB; total updates; JAMB continue is disabled until verified; 409 `JAMB_VALIDATION_REQUIRED` returns to verification without losing the code; 503 shows the unavailable message; no email hides the row; pending after polling shows "still processing"; PINs ready with Copy.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement per `EducationScreen`, `JambScreen`, `EducationSuccessScreen`. Before enabling, confirm the "5 times" and "55019" notes are true; drop any that cannot be confirmed.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(education): add WAEC and JAMB`.

### Task 16: International airtime screens

**Files:**
- Modify: `lib/features/airtime/presentation/pages/airtime_page.dart`
- Create: `lib/features/airtime/presentation/widgets/country_sheet.dart`, `intl_airtime_form.dart`, tests

**Interfaces:**
- Consumes: Tasks 8, 11. Purchase is Task 9.

- [ ] **Step 1:** Write failing tests: toggle shows only when `international_airtime` is enabled; Local behaviour unchanged; sheet searches countries and is full width; operators load on country pick.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement per `AirtimeIntlScreen` and `CountrySheet`, with an operator picker and no amount section.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit: `feat(airtime): international country and operator selection`.

## Admin and release

### Task 17: Admin console

**Files:**
- Modify (`timpbills-marketing`): `app/platform-admin/components/primitives.tsx`, `app/platform-admin/transactions/page.tsx`, `app/platform-admin/transactions/[ref]/page.tsx`

- [ ] **Step 1:** Add `education`, `international_airtime` to `TxnType`, `TYPE_OPTS`, `REFUNDABLE_TYPES`. Show masked `delivered_items` and `delivery_issue` on the detail page.
- [ ] **Step 2:** Run: `npm run lint` and `npx tsc --noEmit`. Expected: no new errors.
- [ ] **Step 3:** Commit: `feat(admin): show new service transactions`.

### Task 18: Docs and enablement

- [ ] **Step 1:** Run each journey against sandbox on the live app; save bodies to `docs/captures/new-services/`.
- [ ] **Step 2:** Write the FE guide, SOPs (backend and mobile), reconcile checklists.
- [ ] **Step 3:** Device smoke on Android and iOS with flags on in staging.
- [ ] **Step 4:** Adebayo enables flags per service once VTPass confirms each.
