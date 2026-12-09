# SOP: delivered items encrypted at rest, per-provider webhook dedupe (2026-12-09)

> Status: PR open to `develop` (branch `feature/gift-card-encryption-at-rest`), not merged.
> **Before merge / deploy:** (1) `ITEM_ENCRYPTION_KEYS` must be in the staging and prod `.env`, or the API will not boot and the deploy's `alembic upgrade head` fails; (2) this PR's migrations chain off `202612110001`, same as the Termii PR's `202612110002`, so merge that one first and then re-point `202612110003.down_revision` to `202612110002` (one line), or Alembic will see two heads.

## What shipped
| | Change |
|---|---|
| 1 | Every delivered item (education PINs, WAEC registration tokens, Showmax vouchers, gift-card codes) is stored encrypted. Existing rows are sealed by a data migration. |
| 2 | `webhook_events` dedupes per `(provider, provider_event_id)` instead of on `provider_event_id` alone. |
| 3 | Card-funded purchase auto-resume: **not built, decision recorded below.** |

## Why
- (1) A DB dump, a backup or a read-only SQL session exposed every code users had paid for, in the clear (`transactions.meta.delivered_items`). PINs and gift-card codes are bearer secrets.
- (2) Paystack and VTPass store their raw event ids. A Paystack id equal to a VTPass id made the second webhook look like a replay and it was dropped as `deduped`, which for a payment would mean a lost credit. Sogo and Anchor were already namespaced by prefix.

## How
**Encryption.**
- `app/core/item_crypto.py`: AES-256-GCM, random 12-byte nonce, token `"<key_id>:<base64(nonce||ciphertext+tag)>"`, key id bound as associated data. Same construction as `pii_crypto`, but a **separate key ring** (`ITEM_ENCRYPTION_KEYS`, `ITEM_ACTIVE_KEY_ID`) so one leaked ring does not expose the other data. Rotation: add `k2`, flip `ITEM_ACTIVE_KEY_ID`; old tokens still decrypt.
- A sealed item keeps `kind`, `serial` and `expires_at` readable and moves `value`, `pin`, `url` into one envelope: `{"kind": "pin", "serial": "WRN1", "enc": "k1:..."}`. Rejected: encrypting the whole list as one string (breaks every `meta.get("delivered_items") or []` reader and the masking code) and per-field ciphertexts (many tokens, no benefit).
- An item with no `enc` is legacy plaintext and is read as is, so the code can ship before the migration runs and a half-migrated table is safe.
- Write points seal: `bill_service._persist_delivered_items` (both branches) and `GiftCardCodeStore.store_codes`. Read points reveal: `GET /transactions/{reference}` (owner view, so the response shape is unchanged), the Showmax and education emails (decrypted only to build the email), and `mask_tx_meta` for the admin view (still shows the last four of a PIN; gift cards stay fully masked as before). List views never carried items.
- A key that cannot decrypt an item does not 500 the transaction: the item comes back with `value/pin/url = null` and `"unavailable": true`, and an ERROR is logged with the kind only.
- **No key outside dev-like environments:** boot fails (`Settings` validator, names only, never echoes key material); `seal_items` also refuses to store plaintext if reached without a key. Dev and test with no key store plaintext so local work needs no setup.

**Data migration `202612110004`** (`app/services/delivered_items_backfill.py`): keyset batches of 200 over rows with `meta ? 'delivered_items'`, row-locked, one `UPDATE` per changed row. Idempotent (already-sealed items skipped). Reversible: downgrade decrypts back to the exact prior JSON, and aborts without writing if any item cannot be decrypted. With no key outside dev it raises before changing anything. An empty DB (CI fresh-DB) needs no key.

**Webhook uniqueness `202612110003`:** unique constraint `uq_webhook_events_provider_event_id` on `(provider, provider_event_id)`; the old global unique index becomes a plain index. The new rule is strictly looser, so no data can violate it. Downgrade refuses (clear error) if two providers now share an id.

**Auto-resume decision (not built).** Wanted: user is short, tops up by card, and the purchase completes by itself. It needs a server-side purchase intent (own table, expiry, idempotency, re-quote when the price moved during the top-up, a notification, a refund path if the top-up is under the price) and card funding is being retired for Anchor wallets (`CARD_FUNDING_RETIRED`). That is not small. The app can resume client-side by re-submitting the same quote once the funding webhook has credited the wallet, with no backend change. Revisit only if card funding stays for a segment.

## What's involved
`app/core/item_crypto.py`, `app/core/item_keyring.py` (pure parser, so the config validator can use it), `app/core/config.py`, `app/services/delivered_items.py` (`seal_items`, `reveal_items`, `seal_meta`, `reveal_meta`), `app/services/delivered_items_backfill.py`, `app/services/bill_service.py`, `app/services/gift_card_service.py`, `app/api/v1/endpoints/transactions.py`, `app/utils/masking.py`, `app/db/models/webhook_event.py`, `alembic/versions/202612110003_*`, `202612110004_*`, `.env.example`.

## Verification
- Tests (touched-area only, run locally; CI runs the rest): `tests/core/test_item_crypto.py`, `test_config_item_keys.py`, `tests/services/test_delivered_items_seal.py`, `test_delivered_items_at_rest.py`, `test_delivered_items_backfill.py`, `tests/db/test_webhook_event_uniqueness.py`, plus the existing masking, transactions, admin, gift-card, showmax, education and config tests. The config tests that build a production `Settings` now include a placeholder key.
- Migrations on a scratch Postgres (deleted afterwards), with seeded rows: upgrade sealed all 3 plaintext rows and left an unrelated airtime row byte-identical; a second upgrade changed nothing; **downgrade restored the exact original JSON for every row**; re-upgrade sealed again; webhook constraint accepted the same id from two providers and rejected a repeat within one provider; downgrade of the webhook migration refused with a cross-provider duplicate and succeeded once it was removed. This run also caught a real bug (a uuid keyset starting at `""`), fixed before commit.
- Staging read-only check: 112 `webhook_events`, 112 distinct ids, 112 distinct `(provider, id)` pairs, so no duplicates; 3 transactions hold delivered items (education 2, cable 1), so the migration is tiny.
- **Not verified live:** an end-to-end purchase against the deployed staging app with a key set (needs the staging `.env` change). The FE-visible `unavailable: true` marker is a failure-path shape, not live-captured.

## Operate / roll back
1. Generate a key: `openssl rand -base64 32`; set `ITEM_ENCRYPTION_KEYS=k1:<that>` and `ITEM_ACTIVE_KEY_ID=k1` in the env file of **each** environment, and keep the key in the team's secret store. **Losing the key loses every sealed code.** Back it up separately from the database backups.
2. Deploy; the migration seals existing rows. Check: `select count(*) from transactions where meta ? 'delivered_items' and meta::text not like '%"enc"%';` should be 0.
3. Roll back: `alembic downgrade -2` decrypts and restores the old unique index (needs the same key). Code that reads sealed items needs this PR; do not roll the code back without downgrading first, or detail pages would show the envelope instead of codes.
4. Rotate: add `k2` to the ring, set `ITEM_ACTIVE_KEY_ID=k2`; old rows still decrypt. A re-seal under `k2` needs a small script (follow-up).

## Follow-ups
- FE: when a delivered item has `unavailable: true`, show "We can't show this code right now. Contact support" instead of an empty code.
- Key-rotation re-seal script (decrypt with any key, encrypt with the active one).
- Electricity `token` in `tx.meta` is also a bearer secret and is not sealed here (scope was `delivered_items`); decide separately.
- Admin "reveal full code" is not offered; support sees masked values as before.
