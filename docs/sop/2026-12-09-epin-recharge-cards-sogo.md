# SOP: recharge cards (ePIN) through Sogo (2026-12-09)

## What shipped
Users buy airtime recharge cards as **packs of 10 cards**, delivered as one sealed image per pack, from their wallet through Sogo bills. The same screen has an Exam PIN tab (WAEC, existing VTPass purchase). Behind `BILL_EPIN_ENABLED` (default off; the exam tab keeps `BILL_WAEC_ENABLED`).
- **Branch:** `feature/sogo-epin`, PR to `develop` (not merged by the author). Built on #100 (betting: the `epin` enum value and the Sogo bills finaliser) and #95 (item encryption), both merged.
- **Plan:** `docs/superpowers/plans/2026-12-10-sogo-betting-epin.md` (N1, N9, N10, N13).
- **FE guide:** `docs/fe-integration-guide-sogo-betting-epin.md`, Part 2. **Captures:** `docs/captures/epin/`, `scripts/capture_epin.py`.

## Why
Recharge cards are a Nigerian staple and Sogo pays 0.5% to 3% commission on them (feeds the Earn engine later). A card image is a bearer secret worth real money, so the work is mostly about storing and showing it safely.

## How
| Decision | Why / rejected alternative |
|---|---|
| Reuse `BillService._execute_bill` through `purchase_epin`, and the generalised `SogoBillFinaliser` / `SogoSweepSpec` from the betting slice | One debit and refund path; webhook is the source of truth, a 404 alone never refunds, completed is never reversed |
| Price = face value × 10 × packs, fee 0 (N1 shows the face value, Sogo's discount is our commission) | `expected_amount` mismatch is 409 `PRICE_CHANGED` before any debit |
| Stock checked before the debit (`GET /v1/bills/epin-stock`, Redis cache 60 s, key `epin:stock`). Unreadable stock is a temporary error, never "empty" | An out-of-stock order never creates a transaction. Rejected: charge first, refund on failure |
| Card images are **sealed at rest**: `app/core/sealed_bytes.py` (AES-256-GCM, item key ring from PR #95, AAD = key id + transaction reference, blob `v1|key_id|nonce|ct`). Table `epin_packs` holds ciphertext only | Rejected: base64 in `transaction.meta` (leaks to admin views, idempotency cache, webhook payloads, logs). The AAD binds a blob to its order |
| No key outside dev-like envs: seal refuses (`ItemCryptoNotConfigured`) and the purchase is not made; dev stores marked plaintext | Config validator already requires keys in staging and production |
| Sogo sends the cards with the 201 sometimes and not in the webhook. Sealed in the purchase call when present (best effort, never fails the purchase); otherwise `fetch_epin_packs` pulls them with `GET /v1/transactions/{ref}` after completion | The webhook body omits `epin_cards` |
| `meta.packs_status`: `delivered` (all packs sealed), `pending` (completed, images still coming), `ops_review` (still missing after 24 h, `needs_ops_review`). Never an automatic refund after `success` | A delivered card cannot be taken back; ops decides |
| Image download only to the configured Sogo host with our bills key (`_own_url` scheme and host check); inline `data:image/webp` first, 8 MB cap, `Content-Type` must be an image | A hostile `download_url` must not receive our key |
| `GET /bills/epin/{reference}/packs/{index}/image`: bearer only (N10, no PIN to view), owner only, 404 for every failure (no existence leak), `Cache-Control: no-store`, `nosniff` | Rejected: PIN re-entry to view (decided N10). The owner filter is mutation-checked by a test |
| Limits (N9): ₦20,000 per order, ₦50,000 and 5 orders per rolling 24 h over pending, processing and success, none in the first 24 h of the account; per-user lock `epin:purchase_lock:{user}` (120 s, fail closed) | Cards are cash-like and resellable |
| Exam tab is a facade over the existing `purchase_education` (WAEC and WAEC registration only; JAMB excluded) | No second education purchase path. NECO and NABTEB are not in VTPass (checked 2026-12-09), so no tab entry |
| Masking: `epin_cards` is a secret key in `app/utils/masking.py`; the purchase response, idempotency cache and webhook raw never hold card data; push copy has no card data | |
| 9mobile maps to Sogo `t2mobile` | Sogo's network code |
| A pack is identified by Sogo's pack id (`uq_epin_packs_tx_pack`), `idx` is assigned at insert, a lost write race is a no-op (savepoint) | Found by the Opus review: with `idx` from list position, a reordered or partial list stored one pack twice, missed another and still marked the order `delivered` |
| Only `image/webp`, `image/png`, `image/jpeg` are accepted from Sogo (no SVG), checked before sealing | An SVG served inline from our origin is active content |
| Opus adversarial review of the secret storage (no critical or high): fixed pack identity, image type allow-list, exam tab malformed input now 422 (was 500), pack index range (404), sealing race. Also added a pre-debit check that sealing is possible (no key: 503, nothing charged) | Low findings left: purchase lock TTL 120 s can expire during a slow Sogo call (limits still hold because the tx row is committed before the call); image download is read whole before the 8 MB check (trusted host) |

## What's involved
- **Integration:** `app/integrations/sogo/{client,fake,schemas}.py` (`epin_stock`, `epin_buy`, `epin_image`, `decode_data_uri`, `SogoEpinStock`).
- **Core / DB:** `app/core/sealed_bytes.py`, `app/db/models/epin_pack.py`, migration `alembic/versions/202612190001_epin_packs.py` (down revision `202612180005`, the tier-limits migration of #130, last in the migration line; renumbered from `202612140001`, which the AML stack uses).
- **Services:** `app/services/epin_service.py`, `app/services/bill_service.py` (`purchase_epin`, `_epin_provider_call`, `_seal_sync_packs`), `app/services/sogo_bill_finaliser.py` (`packs_status`, `notify_epin_ready`), `notification_service.py` (`epin_ready`).
- **API:** `app/api/v1/endpoints/epin.py`, `app/schemas/epin.py`: `GET /bills/epin/catalog`, `POST /bills/epin`, `GET /bills/epin/{reference}/packs/{index}/image`. `SERVICE_FLAGS["epin"]` in `app/api/deps.py`.
- **Workers:** `app/workers/tasks/sogo_bill_tasks.py` (`reconcile_epin`, `fetch_epin_packs`, `fetch_pending_epin_packs`), beat `reconcile-epin-every-2min`, `fetch-pending-epin-packs-every-2min`.
- **Config:** `BILL_EPIN_ENABLED`, `EPIN_MAX_PER_TX_NGN`, `EPIN_DAILY_LIMIT_NGN`, `EPIN_DAILY_MAX_COUNT`, `EPIN_MIN_ACCOUNT_AGE_HOURS`, `EPIN_STOCK_TTL_SECONDS`; plus `ITEM_ENCRYPTION_KEYS` and `ITEM_ACTIVE_KEY_ID` from PR #95.

## Verification
Local, touched files only: `tests/api/test_epin.py`, `tests/workers/test_epin_tasks.py`, `tests/core/test_sealed_bytes.py`, `tests/integrations/test_sogo_epin_client.py` (99 together), plus the betting, Sogo integration and gift card tests that share the finaliser. Ruff clean. Migration: single head `202612190001` after merging develop; fresh-DB upgrade, downgrade to `202612180005`, upgrade again on a scratch Postgres 16. Captured against the running app (`scripts/capture_epin.py`, scratch Postgres and Redis, fake Sogo, real encryption key). CI runs the full suite.
Not verified live: Sogo's real stock body, real card images and their retention, the download URL, the bills webhook body. Those need the staging sandbox and a first real purchase.

## Operate / roll back
- On: set `ITEM_ENCRYPTION_KEYS` / `ITEM_ACTIVE_KEY_ID` first (staging requires them), then `BILL_EPIN_ENABLED=true`. Rotate keys by adding a new id and switching `ITEM_ACTIVE_KEY_ID`; old blobs still open.
- Off: flag false; in-flight orders still finish through the webhook and both sweeps. Delivered packs stay viewable only while the flag is on for the catalogue; the image endpoint does not check the flag.
- Rollback: revert the PR. The `epin_packs` table stays (downgrade drops it, which deletes the sealed images: only do that if no real order exists).
- A key that is lost makes every sealed pack unreadable: keep the ring in the secrets store with a backup.

## Follow-ups
- Staging captures against the Sogo sandbox, then replace the fake-Sogo caveats in the FE guide.
- Confirm Sogo's card retention and whether `download_url` needs a different key; if retention is short, fetch images eagerly at completion (already done) and consider a re-fetch path.
- Support tool to see a user's pack without exposing it in admin views (today admin sees only `packs_status` and `pack_count`).
- Retention policy for sealed images (purge after N months?) needs Adebayo's decision.
- Defer image downloads out of the purchase request (fetch task only) and stream with a size cap; raise the purchase lock TTL or renew it.
- Betting follow-ups that also apply: late Anchor settle with no Sogo call, flagged-for-ops stuck tx leaves the sweep.
- NECO and NABTEB exam PINs: not offered by VTPass; needs another provider.
