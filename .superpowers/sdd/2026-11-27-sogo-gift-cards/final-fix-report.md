
# Final review fix report (single fix agent)

Command (all green, 102 passed): `bash .superpowers/sdd/2026-11-27-sogo-gift-cards/run-tests.sh tests/workers/test_gift_card_tasks.py tests/api/test_webhooks_sogo.py tests/services/test_gift_card_finalise.py tests/api/test_admin_requery_gift_card.py tests/api/test_admin_requery.py tests/api/test_admin_refunds.py tests/core/test_config_gift_cards.py`. `ruff check app tests`: All checks passed.

| Finding | Change | Tests |
|---|---|---|
| C1 | `_is_definitive_rejection`: allow-list only; codes with idempotency/duplicate/conflict, empty code, any other 400/422 hold and count toward 5 replays. After re-lock, a rejection on an acknowledged tx flags ops (`replay_rejected_after_ack`), no refund | inverted any-code test (parametrized: weird/None/idempotency/duplicate/conflict hold); ops flag after 5; concurrent ack no refund |
| I1 | `admin_trigger_refund` 409 `GIFT_CARD_IN_FLIGHT` for pending/processing gift cards; finaliser `completed` with a refund row -> `ops_review`, no success, no code fetch | admin 409 (pending, processing); finaliser ops review |
| I2 | reconcile: ORDER BY created_at, skip `needs_ops_review` (as_boolean, valid on SQLite and Postgres), per-row try/except with rollback and WARNING (type name only); same isolation + ORDER BY in the pending-code sweep | ops-flagged skipped, oldest first, row error isolated (both sweeps) |
| m1 | tx with no key and no reference, age >= 30 min: flagged once (`no_key_never_sent`) | flagged once, not revisited |
| m2 | webhook `InvalidStateTransition`: `db.rollback()`, reload/re-add the event, then mark processed | staged refund not committed |
| m7 | `provider_event_id = "sogo:<id>"` (insert and dedupe lookup) | collision with another provider; existing test adjusted |
| m8 | `_requery_gift_card` catches KycCapExceeded/InsufficientBalance: rollback, returns current status (200) | requery over cap not 500 |
| m9 | pydantic validator 0 <= x <= 100 | rejects -1, -0.01, 100.01, 250; accepts 0, 2.5, 100 |

Not fixed (out of the brief): m3-m6, m10-m12, optional Redis single-flight lock around reconcile.
