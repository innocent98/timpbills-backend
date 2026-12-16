# SOP: Transaction gate, payment holds, wallet holds, flags, notes and the user timeline (AML plan Task 6b, 2026-12-10)

> Status: **PR open to `develop`, not merged** (branch `feature/aml-transaction-holds`, cut from `feature/aml-transaction-facts`, so it lands after #135). Migration `202612200004` (off `202612200101`, scan to pay #142; re-chained 2026-12-10). Nothing in production was touched. No backfill or setting is needed after merge.

## What shipped
- **One checkpoint before money moves.** `TransactionGate` (`app/services/transaction_gate.py`) runs on P2P sends, bank transfers and every purchase. It runs after the spend lock, limit and balance pre-checks and **before anything is written**. When it stops a payment, there is no transaction row, no debit and no provider call.
- **Payment holds.** Compliance puts a **payment review** on a customer, optionally above a minimum amount. Each payment the customer then starts at or above that amount becomes a **hold** in a queue, and the customer gets 423 `TRANSFER_UNDER_REVIEW` with the hold reference. Staff **release** a hold (that exact payment may go once within 24 h) or **block** it (the same payment is refused for 24 h, 422 `TRANSFER_NOT_ALLOWED`).
- **Wallet holds.** Staff put a fixed amount of a balance on hold. Every rail checks the balance minus all active holds. `GET /wallet` returns `amount_on_hold` and `available_balance` = balance minus `amount_on_hold`, both counting only holds the customer was told about (a silent hold is enforced but never shown).
- **Flags, notes, timeline.** Staff can flag a transaction (list filter `flagged`) and add append-only notes to a user, transaction, report or case. `GET /admin/users/{id}/timeline` merges everything known about a user.
- **Groundwork for N18 and Task 7.** Step-up grants (`step_up_grants`, 428 `STEP_UP_REQUIRED`) and the hold-rule extension point exist, but nothing is registered yet.

## Why
Anchor requires real admin controls before live access, including transaction monitoring and blocking (plan Task 6b, audit A6). Until now staff could only restrict a whole account. They had no way to stop one payment, hold part of a balance during a recall, or keep a written trail on a case.

## How
- **Gate order** (`TransactionGate._decide`):
  1. a blocked fingerprint (24 h) is refused;
  2. an open hold on the same fingerprint is returned again;
  3. a released, unused, unexpired hold is consumed and the payment allowed;
  4. an active payment review holds;
  5. the customer step-up policies (none yet);
  6. AML hold rules (Task 7), skipped when the payment was released.

  An admin hold always beats a customer step-up.
- **Fingerprint.** sha256 of `user_id|rail|amount|match key`. Rails are `p2p`, `bank` and the purchase type (`airtime`, `data`, ...).
  - P2P: the recipient's `user:<uuid>`.
  - Bank: 6a's HMAC account key **plus the bank code** (`match_key`). The hold still stores and shows the plain 6a key, so the console's "same counterparty" search works. The amount is the principal, not the total with fee and duty.
  - Purchases: `transaction_facts_service.bill_key`, an HMAC of the recipient (phone, meter, smartcard, betting account, profile) and the product fields (service, plan, network, denomination, quantity). Receipt-only fields such as the customer name never change it.
- **No held transaction (deviation, answers backend-gaps 20.1).** A hold writes only a `transaction_holds` row, never a `transactions` row. A resend under a new idempotency key finds the same pending hold, so there is nothing for an admin to approve twice. A partial unique index (`fingerprint WHERE status='pending'`) plus IntegrityError handling in a savepoint keeps two simultaneous resends to one hold.
- **Release is bound server side (deviation from the plan's opaque release key).** The app carries no token. The release matches the fingerprint. It is consumed by a conditional `UPDATE ... WHERE release_used_at IS NULL` (flush only), so it commits with the money write and comes back if the payment fails before commit. Losing that race retries the decision once.
- **New `payment_reviews` table (deviation).** The plan had no hold source before Task 7's rules existed. A standing review per user is today's source, and it is the natural "hold everything this customer sends" switch for compliance.
- **Commits.** A hold or a step-up grant commits inside `check()`, because the caller raises next and its rollback would drop the row. Alerts and customer notices go out after that commit, and only for a newly created hold.
- **Fail open for rules, fail closed for stored facts.**
  - Each step-up policy and each AML rule runs in its own savepoint. If one raises, it is skipped and an ops alert (`transaction_gate_error`) goes out, so an AML bug never takes payments down.
  - If the stored facts (blocks, open holds, releases, reviews) cannot be read, the payment is refused with 503 `PAYMENTS_UNAVAILABLE` and an alert (`transaction_gate_unavailable`). A block must never turn into a pass because of a database error.
  - Restrictions and wallet holds are checked by other code and also fail closed.
- **Refusals reuse the existing error mapping.** `GateRefusal` subclasses `WalletSpendLocked`, so every `except WalletSpendLocked` already maps it. `spend_locked_error` checks `GateRefusal` first, and the bill and P2P handlers attach `details`.
- **Wallet holds and races.**
  - `WalletHoldService.place` locks the wallet row and checks room = balance − held − unmirrored outbound. Unmirrored outbound is the payer's Anchor book rows queued or sending: purchases (`debit`) and P2P sends (`transfer`, owned by the sender, mirrored only on completion), not migration. It adds NIP rows in `sending`, amount plus fee plus levy. (The P2P part was a lead 11 / pockets-build finding, fixed with `test_hold_counts_a_p2p_still_in_flight`.) 409 `HOLD_EXCEEDS_BALANCE` returns `holdable`.
  - The admin endpoint also takes the per-user Anchor money lock: 409 `PAYMENT_IN_PROGRESS` when busy, 503 `HOLD_UNAVAILABLE` when Redis is down.
  - The Paystack bill path debits with `respect_holds=True` under the same row lock.
  - The Anchor mirror debits, which record money that has already left, ignore holds on purpose.
- **Silent holds.** `notify: false` needs a `notify_off_reason` (10 characters or more), which is appended to the note. Such a hold lowers `available_balance` but is not counted in `amount_on_hold`.
- **Customer copy.** The 5a copy test bans words such as review, fraud and compliance, so the copy says "paused" and "on hold". The error code stays `TRANSFER_UNDER_REVIEW` (the app already parses it). Five new security notification events have push and email templates.
- **Step-up grants (answers backend-gaps 20.3).** The token is stored as sha256. It is bound to the user and the fingerprint, **not** to the idempotency key, so a re-PIN resend reuses it. Single use. States: issued → verified → used. Updated by N18 (`docs/sop/2026-12-10-customer-step-up.md`): the challenge lives 10 min, a passed Dojah check verifies it only through `StepUpService.complete`, which rotates the token (5 min); the old `verify_step_up_grant` helper was removed.
- **Times (answers backend-gaps 20.2).** Every time in these responses carries `+00:00` and is stored in UTC.
- **Not built: a `held` filter on transactions.** Holds create no transaction, so the filter would always be empty. Only `flagged` was added.

## What's involved
| Area | Files |
|---|---|
| Models + migration | `app/db/models/transaction_hold.py` (`TransactionHold`, `PaymentReview`, `StepUpGrant`), `wallet_hold.py`, `transaction_flag.py`, `admin_note.py`; `alembic/versions/202612200004_transaction_holds.py` (6 tables) |
| Gate | `app/services/transaction_gate.py`; called from `anchor_money_service._send_p2p_locked`, `anchor_bank_transfer_service._send_locked`, `bill_service._execute_bill` |
| Holds services | `app/services/payment_hold_service.py`, `app/services/wallet_hold_service.py`; `WalletService.held_total`, `available_balance`, `notified_held_total`, `debit(respect_holds=)` |
| Error mapping | `app/services/anchor_money_errors.py` (`spend_locked_error`, `spend_locked_details`), `app/services/p2p_errors.py`, `app/api/v1/endpoints/bills.py` |
| Admin API | `app/api/v1/endpoints/admin_holds.py`, `admin_tx_controls.py`, `admin.py` (`flagged` filter), `app/services/admin_service.py` (`flag_dict`, list `flagged`, detail `flags`) |
| Customer API | `app/api/v1/endpoints/wallet.py` + `app/schemas/wallet.py` (`available_balance`, `amount_on_hold`); `transfers.py` bank preview uses available balance |
| Notices | `app/services/notification_service.py` (5 events), `app/integrations/email/templates/files/{transfer_under_review,transfer_released,transfer_blocked,funds_on_hold,funds_hold_released}.{txt,html}`; `aml_tasks.ops_alert` |
| Permissions | `payments.hold` and `funds.hold` (super admin, compliance), already in `admin_permissions.py`; routes pinned in `tests/api/test_admin_permissions.py` |

## Verification
- Unit and API tests:
  - `tests/services/test_transaction_gate.py` (23);
  - `tests/services/test_wallet_holds.py` (9);
  - `tests/api/test_admin_holds.py` (10);
  - new cases in `test_bill_service_anchor.py`, `test_anchor_money_service_bank.py` and `tests/api/test_bank_send.py` (the 423 over HTTP, the same hold on resend, the release, the wallet fields).
- A named, bounded run of 49 touched test files plus the new ones: **942 passed** locally.
- Real Postgres: `tests/pg/test_wallet_hold_concurrency.py` (4 passed on a scratch container): a spend and a hold at once never overdraw; two resends make one hold; a release is used once under a race; a release comes back when the payment rolls back.
- Migration: one head `202612200004`; upgrade, downgrade, upgrade clean on a scratch database.
- Live captures: 36 calls against the local app (`docs/fe-integration-captures/aml-admin-local/transaction-holds/`, script `capture_transaction_holds.py`). FE guide `docs/fe-integration-guide-admin-security.md` section 14 has the verification table.
- **Fresh-context Opus review** of the money path: no High findings. All three Medium findings were fixed in the second commit, each with a test:
  1. Bill releases were not tied to the recipient. Fixed by `bill_key`, test `test_released_purchase_covers_only_that_phone`.
  2. A silent hold could be inferred from the wallet response. Fixed: both fields count only notified holds.
  3. The gate failed open on stored facts. Fixed: stored facts fail closed, rules and policies fail open, test `test_stored_facts_error_refuses_the_payment`.

  Two Low findings were fixed too: the bank code is now in the match, and the `NoResultFound` race on a clashing hold is handled. The other Low findings are under Follow-ups.
- The live captures were taken again after these fixes.

## Operate / roll back
- **No setup is needed.** Payment holds start only when compliance places a review, and wallet holds only when staff place one.
- **Releasing everything for a customer:** end the review (`POST /admin/payment-reviews/{id}/end`), then release or block each pending hold. Pending holds do not expire on their own.
- **If the gate misbehaves**, it fails open and alerts `transaction_gate_error`. Watch that alert after deploy.
- **Roll back:** revert the PR and `alembic downgrade 202612200101`. This drops the six tables, including any holds and notes, so export them first if any exist.

## Follow-ups
- **N18** registers the customer step-up policy (Night Shield, large amount check) on the hook built here, and documents 428.
- **Task 7** registers the AML `HoldRule`s; holds then get `source: "rule"`.
- **The mobile app** should read `available_balance` and show `amount_on_hold`, and show the 423 reference as "paused" (no history row).
- Pending holds have no auto-expiry. Add a daily stale-hold alert if the queue ages in practice.
- Paystack-wallet purchases above the available balance still leave a `failed` row (existing behaviour of that rail).
- Opus review Low findings, deliberately left:
  - **Gate order on the Paystack bill rail.** The gate runs before that rail's spend-lock and balance checks. A purchase that would fail for lack of money can still open a hold. This fails safe, but it is noisy.
  - **A release is used up when the payment fails after the caller's first commit.** Examples: a bill whose debit then finds too little money, or Anchor refusing after the row is written. This fails safe, and the customer needs a new release. It is documented in the gate's docstring.
  - **`unmirrored_outbound` is approximate.** It double counts a NIP fee that is already mirrored, which is conservative. It does not count a NIP left accepted but unbooked after `mirror_short`, or `needs_ops` book debits, which ops already handle.
  - **Note targets.** A `case` note accepts any UUID until the cases table exists (Task 8).
  - **The code word.** The customer-facing code is `TRANSFER_UNDER_REVIEW`, which contains "review". The app must show only `message`, never the code.
