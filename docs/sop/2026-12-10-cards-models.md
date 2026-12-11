# SOP: Virtual card tables, settings and flag (virtual cards plan Task C2, 2026-12-10)

> Status: **PR open to `develop`, not merged** (branch `feature/cards-models`, stacked on `feature/cards-anchor-client`). Migration `202612230001` (off `202612200003`, the develop head on 2026-12-10). The flag `cards_enabled` defaults to off; nothing creates a card yet. Production untouched.

## What shipped
The storage and settings for virtual cards: four tables, three transaction types, five editable settings with bounds, an env setting for Anchor's card product, and a reader (`card_settings`) whose flag fails closed.

## Why
Tasks C3 to C8 need somewhere to record a card, the money moving between the wallet and the card, Anchor's card payments and the "Report a problem" cases. The plan (section 4.2) fixes the shape; the limits come from decisions C3, C5, C6 and C8.

## How
- **No card secrets, by construction (decision C7).** No column for a card number, CVV, expiry or PIN. `test_card_model_has_no_secret_columns` checks every column of the four tables against those words; only `masked_pan` (BIN and last four at most) is allowed.
- **One live card per user (C4)** is a partial unique index on `cards.user_id` where status is not `terminated` or `failed`, declared for Postgres and SQLite (the unit suite runs on SQLite).
- **Two freeze columns** (`user_frozen_at`, `compliance_frozen_at`) instead of one state flag, so lifting one never lifts the other (Review Focus 3).
- **Fee refunded at most once (Review Focus 4):** `cards.fee_refund_transaction_id` is unique, so one refund row can belong to one card only. C3 adds the "exactly once" logic on top.
- **`card_transfers` is an outbox like `anchor_book_transfers`**: `amount_kobo` as an integer (the plan said naira; kobo matches the existing outbox and the Anchor edge), our `reference` unique (Anchor's idempotency key), one row per transaction.
- **`card_payments` is a read model** in naira (`NUMERIC(14,2)`), keyed by `anchor_payment_id` for upserts. `status` is not constrained: a status Anchor adds later must be recorded, not rejected. Card payments never become `transactions` rows (they spend the card, not the wallet).
- **`card_payment_reports`**: one open case per payment (partial unique index on `open` and `with_anchor`).
- **Transaction types** `card_fee`, `card_funding`, `card_unfunding`, added to `tx_type_enum` with literal `ALTER TYPE` statements (Semgrep Guardian flagged an f-string version). A fee refund is an ordinary `refund` row made by `refund_router.credit_refund` (idempotent per original, the refund data model every other refund uses), so it needs no type of its own.
  - `card_funding` joins `outbound_limit_service.COUNTED_TYPES` (C8); unfunding and the fee use no limit.
  - AML facts directions: fee and funding `out`, unfunding `in` (`DIRECTION_BY_TYPE` must cover every type).
  - Statement labels "Card fee", "Added to card", "Moved from card"; unfunding is a credit.
  - Manual admin refunds refuse all three (409 `SETTLED_BY_CARD_SERVICE`): only the card services settle card money, so a manual refund would pay twice.
- **Settings** (`EDITABLE_SETTINGS`, changed through the existing approval flow):

| Key | Default | Bounds |
|---|---|---|
| `cards_enabled` | `false` | bool |
| `card_creation_fee` | 1000.00 | 0 to 10,000 |
| `card_monthly_funding_limit` | 200000.00 | 1,000 to 5,000,000 |
| `card_min_funding` | 100.00 | 100 to 10,000, and not above the monthly limit |
| `card_min_tier` | `tier_2` | `tier_2` or `tier_3` |

- `ANCHOR_CARD_PRODUCT_NAME` is an **env** setting (per environment, given by Anchor), not a row: the settings table has no free text type, and a product name is not something an admin should change by approval.
- **Rejected:** Postgres enums for card status and direction (a new state would need an `ALTER TYPE` each time; check constraints match the newer AML tables); a `last4` regex check (`~` is Postgres only and breaks `create_all` on SQLite; `length(last4) = 4` is used and the client keeps digits only); `balance_cached >= 0` (a settlement above the authorisation could make Anchor report a negative balance, and a cache refresh must never fail on that).

## What's involved
| File | Change |
|---|---|
| `app/db/models/card.py` | new: `Card`, `CardTransfer`, `CardPayment`, `CardPaymentReport` |
| `alembic/versions/202612230001_virtual_cards.py` | new migration |
| `app/db/models/_enums.py`, `app/db/models/__init__.py` | three transaction types; model import |
| `app/services/card_settings.py` | new: `load()`, `cards_enabled()`, `CardSettings.tier_allows()` |
| `app/services/app_setting_admin_service.py` | five settings |
| `app/core/config.py` | `ANCHOR_CARD_PRODUCT_NAME` |
| `app/services/outbound_limit_service.py` | `card_funding` counted |
| `app/services/transaction_facts_service.py`, `statement_service.py`, `admin_manual_refund_service.py` | new types wired |
| `tests/db/test_card_models.py`, `tests/services/test_card_settings.py` | new tests |

## Verification
- Migration on a scratch Postgres 15: one head (`202612230001`), upgrade, downgrade, upgrade; `\d cards` shows the partial unique index and checks.
- `pytest tests/db/test_card_models.py tests/services/test_card_settings.py tests/services/test_transaction_facts_service.py tests/services/test_outbound_limits_from_settings.py tests/api/test_admin_refunds.py`: 104 passed.
- `ruff check` clean on touched files; new files `ruff format` clean (`statement_service.py` and `admin_manual_refund_service.py` were not format clean on develop and were left as they were apart from the new lines).

## Operate / roll back
Nothing to operate while `cards_enabled` is off. Roll back by reverting the PR and `alembic downgrade 202612200003` (drops the four tables; only safe with no cards, plan section 9). The enum values stay; nothing uses them after a revert.

## Follow-ups
- Other open PRs also add migrations off `202612200003` (scan to pay, cashback, pockets, AML holds): whoever merges second re-chains `down_revision`.
- Spend summary categories for card money are decided in C4 and C5 (whether money added to a card counts as spending, or only card payments do).
