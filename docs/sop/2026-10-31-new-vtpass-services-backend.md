# SOP: new VTPass services - Showmax, WAEC, JAMB, international airtime catalog (2026-10-31)

## What shipped
Backend support for four newer VTPass products plus the money-path hardening they forced, all on `feature/new-vtpass-services` (not pushed or merged yet; PR targets `develop`).
* Showmax: `GET /bills/showmax/plans`, `POST /bills/showmax` (voucher).
* Education: `GET /bills/education/products`, `POST /bills/education/validate-jamb`, `POST /bills/education` for `waec`, `waec-registration`, `jamb` (PINs).
* International airtime: country and operator catalog only (`GET /bills/airtime/international/{countries,operators}`). Purchase (plan Task 9) is NOT built; it is blocked on one approved real purchase to learn VTPass's real response and pricing.
* `GET /bills/services`: which of the above the server currently allows.
* Cross-cutting: delivered items (PINs, tokens, vouchers) stored on `tx.meta`, masked everywhere except the owner's detail view, redacted in Sentry; 24h in-flight idempotency sentinel; status-aware parsing of VTPass `000/044`.
Commit range `956679c..HEAD` (review fixes at the end: `c640509`, `48e349e`, `308c04b`, `eac8bcc`, `473f86b`).

## Why
Adebayo wants Showmax, exam PINs and international airtime on sale. These products deliver a secret the user must be able to read back, and they exposed three live-path risks: a code `000` response can still be `pending` (sandbox capture), a crash after the wallet debit let a same-key retry debit twice, and PINs would have leaked into admin APIs, `webhook_events.raw` and Sentry.

## How
| Decision | Why / rejected alternative |
|---|---|
| All services behind env flags `BILL_SHOWMAX_ENABLED`, `BILL_WAEC_ENABLED`, `BILL_JAMB_ENABLED`, `BILL_INTL_AIRTIME_ENABLED`, **all off by default** | Ship dark; enable per service after VTPass confirms live availability. Off means 503 `SERVICE_UNAVAILABLE` before any idempotency or debit work. |
| Server resolves price; client sends `expected_amount`; mismatch is 409 `PRICE_CHANGED` with `details.current_amount` | Never trust a client price. |
| `translate_response` reads `content.transactions.status` for `000`, `044` and `001`: `delivered` or empty is delivered, `failed` or `reversed` is failed, anything else is pending | Sandbox answers `000` with status `pending` for simulated-pending numbers (captures `showmax_pending_*`, `waec_pending_*`). Before this fix those were finalised as delivered with no item. |
| Code `001` with an empty nested status is pending (only `000`/`044` treat empty as delivered) | A requery envelope with no status has not confirmed anything. |
| VTPass webhook dedupe keys on `transactionId`; a later callback for the same transaction is dropped, so reconcile (requery) is the route to the items after an `awaiting_items` webhook. Reconcile finalises on the next delivered requery, as `items_missing` if there are still none, and that is terminal | Dedupe stops replays, but it also hides a late callback that carries the items. |
| `purchased_code` fallback for `jamb` and `waec-registration` needs the `:` separator; no colon yields no item | A bare value is not the documented format and must not be stored as a PIN. |
| Webhook: a delivered payload for a PIN service with no extractable items leaves the tx `processing` (event marked processed); reconcile requeries | Finalising would strand the buyer with a paid tx and no code. `purchased_code` parsing added as a fallback for the real captured formats (`Pin : ..`, `Token: ..`, `Serial No:.., Pin: ..` joined by `\|\|`). Showmax has no `purchased_code` fallback (format not observed). |
| Delivered items persisted once, under the tx row lock, first write wins | Replays and late webhooks must never replace what the user saw. `delivery_issue` (`items_missing` / `items_short`) flags gaps and logs at ERROR. |
| In-flight idempotency sentinel TTL is **24h**, kept on unexpected errors, released only on known pre-debit errors | A crash after the debit must not allow a second debit with the same key. Cost: that purchase cannot be retried with the same key for 24h; the reconcile worker owns the tx. Rejected: the old 60s window (double debit). |
| Sentinel also carries `tx.reference` (`IdempotencyService.set_reference`, via `BillService.on_tx_created`); 409 `TX_IN_FLIGHT` returns it as `error.details.reference` when known | The client can poll the transaction instead of waiting blind. `lookup_or_acquire` return shape is unchanged; the reference is read with `in_flight_reference`. |
| Plan lookups (cable change, data, education, Showmax) map both `ProviderTemporaryFailure` and `ProviderPermanentFailure` to 503 `VTPASS_UNAVAILABLE` and release the key | A permanent error used to reach `except Exception`: 500 and a key held for 24h with no tx. |
| PIN, token and voucher emails only to verified addresses; push always sent | Decision 10 in the spec. Unverified users read items in the app. |
| `waec-registration` quantity capped at 1; `waec` 5; `jamb` 1 (`max_quantity` in the products response) | Quantity 2 was proven only for `waec` (captures `waec_quantity_2_*`). |
| Showmax `phone` normalised to `0XXXXXXXXXX` in the schema (accepts `+234` / `234`), else 422 | VTPass takes the local form; also keeps the idempotency hash stable. |
| Failure email `reason` is fixed generic copy | Provider or exception text never reaches the customer. |

## What's involved
* Migration `alembic/versions/202610310100_add_education_intl_airtime_tx_types.py`: adds `education` and `international_airtime` to `tx_type_enum`.
* `app/api/v1/endpoints/bills.py` (routes, `_tx_in_flight`, `_track_reference`), `app/api/deps.py` (`SERVICE_FLAGS`, `require_service_enabled`, `ensure_service_enabled`), `app/core/config.py` (flags).
* `app/services/bill_service.py`, `app/services/delivered_items.py`, `app/services/idempotency_service.py`, `app/integrations/vtpass/{client,fake,base,schemas}.py`, `app/schemas/bills.py`.
* `app/api/v1/endpoints/webhooks.py` (awaiting-items branch), `app/workers/tasks/reconcile_tasks.py` (locked meta write), `app/utils/masking.py`, `app/core/sentry_setup.py`, `app/services/admin_service.py` (masked items), email templates `education_pins_delivered.*`, `showmax_voucher_delivered.*`.
* Captures: `docs/captures/vtpass-education/` via `scripts/capture_vtpass_education.py` (sandbox only; aborts unless base URL is exactly `https://sandbox.vtpass.com`).

## Verification
* TDD per item. Unit and API tests for each branch: `tests/integrations/test_vtpass_client_translate.py` (000/044/001 x pending, failed, reversed, delivered, empty, plus the real captures), `tests/api/test_webhooks_vtpass.py`, `tests/services/test_delivered_items.py`, `tests/api/test_bills_*.py`, `tests/services/test_idempotency_reference.py`.
* Sandbox captures prove: `jamb` merchant-verify and pay (`000`, `delivered`), `waec-registration` pay (`000`, `delivered`), `showmax` and `waec` with `201000000000` (`000`, status `pending`, requery also `pending`), `waec` quantity 2 amount.
* Task 18 (2026-10-31): the app was run for real (local uvicorn, scratch Postgres and Redis, all four flags on and then off, **fake provider**) and 39 request/response pairs were captured by `scripts/capture_new_services.py` into `docs/captures/new-services/`. They cover `GET /bills/services`, Showmax, WAEC, JAMB, the international catalog, the admin detail, `PRICE_CHANGED`, `SERVICE_UNAVAILABLE`, `TX_IN_FLIGHT` (sentinel pre-seeded in Redis), replay and 422s. These are **not** sandbox or live captures; the fake decides item values and counts. The FE guide labels every row as app capture (fake), sandbox capture or not captured.
* What the captures corrected in the FE guide: schema-level 422s are `VALIDATION_ERROR` with `details` as a list (not `INVALID_EDUCATION_REQUEST`); `error.details` is `null`, not absent; Showmax transactions have `type: "cable"`; the education purchase response also carries `quantity`.
* Not reached through the app: the pending path, a real crash after debit, a non-empty `unavailable_services`, email/push delivery, a real Showmax voucher or webhook.

## Operate / roll back
* Run `alembic upgrade head` before deploying. **Old images hit `LookupError` on `education` rows once any exist** (SQLAlchemy enum has no such member), which breaks transaction listing for the user who owns one. Roll the code forward, or keep the flags off so no `education` row is ever created, until every replica runs the new image.
* **The enum downgrade is a no-op** (Postgres cannot drop enum values); rolling back the code leaves the values in place. Roll back by turning the flags off and redeploying the old image only if no `education` rows exist.
* Enable per service by setting the env flag; `GET /bills/services` reflects it. Flags are read from env, so changing one needs a redeploy or env reload.
* **Showmax fee (decided): the fee is dropped for launch.** Showmax is priced at the plan price (captured: `amount` `8400.00`, `fee` `0.00`) and any VTPass fee is absorbed by us. Sandbox figures: a 100 naira convenience fee, with commission netting VTPass cost to 8416 on an 8400 plan, about 16 naira loss per sale.
* **Production availability: VTPass answers "Service is Not Valid" for `showmax`, `jamb` and `waec-registration`** (reported to this task by the lead). Keep `BILL_SHOWMAX_ENABLED`, `BILL_JAMB_ENABLED` off until VTPass confirms the live account can sell them; `waec` (result checker) is not in that list. `BILL_WAEC_ENABLED` also covers `waec-registration`, so enabling it exposes the registration product too.
* A crash after the wallet debit holds the idempotency key for **24h**; the user sees 409 `TX_IN_FLIGHT` (with `details.reference` when known). Reconcile finalises the tx.
* Keep `BILL_INTL_AIRTIME_ENABLED` off in production until one real purchase passes; see `2026-11-01-intl-airtime-purchase.md`.

## Follow-ups
* **Known bug, pre-existing, not fixed here:** `bill_service` commits `failed` before the refund credit; a `KycCapExceeded` on the credit rolls the refund back, the tx is already final, reconcile skips it and the user loses the money. Rare; needs its own fix.
* International airtime purchase: built in `2026-11-01-intl-airtime-purchase.md`; one approved real purchase still needed.
* Showmax `purchased_code` / webhook voucher shape unverified (production also rejects the service today).
* Mobile and admin consoles (Tasks 10 to 17). The mobile behaviour for retry, idempotency key reuse and the pending outcome is documented in the `timpbills` repo: `docs/sop/2026-10-31-payment-outcome-idempotency.md`.
* A stuck unknown nested status (logged as a warning with request_id and the status word) has no age cap and no alert; it requeries indefinitely.
* `meta.token` is written only in the sync purchase path, so an electricity tx finalised by reconcile may lack a stored token.
* Confirm whether `log.error` for `delivery_issue` alerts ops.
* Parked: Sentry free-text redaction does not catch escaped JSON, `pin.code=` or `pin -> x`; structured event fields are redacted by key.
* A nested status other than delivered/failed/reversed (for example a new VTPass word for success) is treated as pending; reconcile will keep requerying. Watch for stuck `processing` rows after enabling.
* **Mask `serial`** in `app/utils/masking.py` (`mask_tx_meta` leaves it as is; the admin detail returns result checker serials in clear, captures [38], [39]).
* **`KycCapExceeded` on refund:** same item as the known bug above (refund credit rolls back after the tx is final); needs its own fix before volume.
* **Reconcile the electricity token:** same item as the `meta.token` gap above; a reconcile-finalised electricity tx may lack the token.
* **No age cap on an unknown VTPass status:** same item as the stuck unknown nested status above; add a maximum age and an alert.
* **PINs in Celery args:** delivered PINs and vouchers should not travel as Celery task arguments (broker and result-backend exposure); pass the transaction reference and read the items inside the task.
* **Redis sentinel key loss** (`app/services/idempotency_service.py:108`): if the sentinel or cache key is lost (eviction, Redis restart) between `SET NX` and `GET`, the code acquires again with no in-flight protection, so a retry after key loss can debit twice. Needs a DB-side uniqueness guard on the idempotency key, not only Redis.

## Update 2026-11-01: more items than quantity

The sandbox returned 3 WAEC cards for quantity 1. Every item is kept, the user is charged for the quantity, and `_persist_delivered_items` now logs a warning with the reference and counts, no item values. Check this warning on the first real WAEC sale.

## Update 2026-11-01: visible Showmax service fee

Adebayo withdrew the decision to absorb the VTPass fee: at a flat 100 naira fee and 1% commission, a plan under 10,000 naira loses money (sandbox figures; the live fee is unconfirmed).

| Decision | Why |
|---|---|
| `BILL_SHOWMAX_SERVICE_FEE`, default 100.00, added to the plan price | Visible, and changeable by env without an app build. The default is non-zero so a missing env cannot sell at a loss. |
| `tx.amount` is the full debit, `tx.fee` is the part of it that is ours, `meta.plan_price` is the plan price | Every refund path already refunds `tx.amount`, so a failed purchase returns the fee with no extra code. |
| VTPass receives the plan price; delivered-amount checks use `amount - tx.fee` | Comparing delivery with the total would read the fee as a shortfall and auto-refund it on every success. Webhook `requested` uses the same net figure. |
| A real partial refunds the plan shortfall only | The fee is kept on a partial delivery. |
| `expected_amount` is the total; plans return `service_fee` and `total_amount` | A client sending the plan price gets 409 `PRICE_CHANGED` with the total, before any debit. |

To change the fee: edit `.env.staging` or `.env.production`, re-encrypt, deploy. Set 0.00 to remove it. `BILL_SHOWMAX_SERVICE_FEE` applies to new purchases only.

Follow-up: confirm the real fee and commission with VTPass, and on the first live sale.

