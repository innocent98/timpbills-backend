# Anchor purchase debit: re-check the transaction under a row lock before sending

**What shipped:** `AnchorMoneyService._debit_locked` now locks the `Transaction` row (`SELECT ... FOR UPDATE`) after the Master account lookup and refuses to send if the transaction is no longer `pending`. Branch `fix/anchor-debit-pending-recheck` (PR to `develop`). Found by the cards builder's Opus review of PR #156; the cards sweeper fixed its own lease there, and this fixes the shared spine.

## Why

`_debit_locked` (the shared purchase debit: bills, the bank transfer fee, and the card fee on the cards branch) does this:

1. reads the wallet and the deposit account;
2. calls `self._db.commit()` to end the read before an HTTP call;
3. looks up the Master account (`get_master_account_id`);
4. checks for an existing debit `AnchorBookTransfer`, inserts a `sending` row, commits;
5. calls `send_book_transfer_safely` (money leaves the customer's deposit account).

Nothing between 2 and 5 re-checked that the transaction was still `pending`. If a sweeper or another path failed the transaction during the lookup, the book transfer was still sent, so money moved against a failed transaction. The result was `unknown` or a late debit that only the sweeps could untangle.

## How

After the lookup, in one database transaction:

1. `SELECT ... FOR UPDATE` the `Transaction` row with `populate_existing=True`, so the caller's `tx` object is refreshed with the committed status, not a stale `pending` from the identity map;
2. check for an existing debit row (unchanged behaviour, now under the lock); compute its result, roll back to release the lock, return it;
3. if the transaction is missing or not `pending`: roll back, log `anchor_debit_tx_not_pending`, return `DebitResult(failed, payments_unavailable)`. `_fail_tx` is not called: the transaction is already in a terminal or foreign state and is left as the other path set it;
4. otherwise insert the `sending` row and commit. The commit releases the lock.

Decisions:
- **Only the transaction row is locked.** No wallet lock is taken here, so the new lock cannot invert the order used elsewhere (wallet, then pocket or transaction rows). The book row insert takes a key share lock on the transaction row (already held) and the user row (compatible). The per-user Redis money lock still serialises this user's own movements.
- **`payments_unavailable`, not `payment_declined`.** The user did nothing wrong and nothing moved; every caller maps it to "try again" (503 for bills, `PaymentsUnavailable` for cards and the bank transfer fee).
- **No caller changes.** `bill_service._debit_anchor`, the bank transfer fee in `anchor_bank_transfer_service` and `card_service._take_fee` (cards branch) already handle `failed` with any code.
- **Limit:** the lock excludes failers that lock the transaction and re-check it. A path that fails a pending transaction from a plain read without a lock could still overwrite it after our commit. See Follow-ups.

## What's involved

| File | Change |
|---|---|
| `app/services/anchor_money_service.py` (`_debit_locked`) | tx row lock and pending re-check before the debit row insert |
| `tests/services/test_anchor_money_service.py` | `test_debit_tx_failed_during_master_lookup_sends_nothing` (SQLite: no row, no send, mirror unchanged, `failed`); `test_debit_existing_row_returns_its_state_and_sends_nothing` (existing row path, now under the lock) |
| `tests/pg/test_concurrency_money.py` | `test_debit_tx_failed_during_master_lookup_sends_nothing[committed, holds_lock]`: two real Postgres sessions; the sweeper fails the tx before the lock, or holds the lock while the debit queues behind it |

## Verification

- TDD: the unit test and both Postgres cases fail on `develop` (`unknown` result, a book transfer sent) and pass with the fix.
- `holds_lock` waits until the lookup has returned while the sweeper still holds the lock, then asserts the debit finished only after the sweeper's commit (it queued on the lock) and saw `failed`.
- Opus review (money path, row locks): approved, no blockers. It confirmed that the real failers of pending purchase and fee transactions (the card fee sweeper, the bank transfer orphan sweep, `_reconcile_bills`, card `fail_and_refund`) all lock and re-check, so they now exclude the debit. Failers without a lock only touch Paystack or wallet funding transactions. No deadlock path, because only the tx row is locked. Its test nits were fixed: the timing proof, the ordering guarantee, the docstring, and the existing row test.
- Touched test files: 62 passed (unit plus Postgres, scratch Postgres 16). ruff check and ruff format on touched files are clean. mypy adds no new errors on the changed lines. CI runs the full suite.

## Operate / roll back

No migration or config. Revert the commit to roll back. A failed transaction now shows `anchor_debit_tx_not_pending` in the logs where it used to leave a late debit for the sweep.

## Follow-ups

- Any new path that fails a pending purchase or fee transaction must lock the transaction and re-check it (and look for a `sending` debit row) before failing it. Today's unlocked failers only touch Paystack or wallet funding transactions; if one ever reached an Anchor debited transaction, `_late_debit_core` still books the debit and stages one refund.
- No test covers a bank transfer fee transaction failed by another path (nothing does that today).
