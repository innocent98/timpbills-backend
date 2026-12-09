# SOP: Phase 7 small fixes, mobile and ops scripts (2026-12-09)

> Status: mobile fixes are on timpbills `main` (`64f7c7e`, `9a48010`, `ea3e13a`, pushed 2026-12-09). The backend change is PR `fix/phase7-small-fixes` to `develop` (scripts and docs only, no migration, no endpoint change). Nothing here touches production behaviour: the scripts keep their default behaviour, and the app fixes ship with the next store build.

## What shipped
Findings from the phase 6 and phase 7 iOS simulator passes, fixed before the production cut-over.

| # | Finding | Fix (mobile unless stated) |
|---|---|---|
| 1 | Home "Opening your account" card never refreshes after a rejection | `BankAccountCard` re-reads `GET /account/bank` every 15 s while the status is an opening state (`customer_pending`, `kyc_pending`, `account_pending`, `number_pending`). It stops when the state is final, after 10 minutes in one state, or when Home leaves the tree. Pull to refresh still works |
| 2 | Retry banner and "our team will review" shown together | When `status` is `kyc_rejected` or `kyc_error` and `activation_available` is true the card renders nothing, so only the "Get my account" banner speaks. Without `activation_available` (terminal rejection) the server message still shows |
| 3 | "+ Fund" on a frozen wallet | `BalanceCard` hides the Fund pill when `frozen_until_bvn` is true. The "Verify BVN" banner carries the action |
| 4 | Stale red PROFILE_INCOMPLETE error | `ActivateAccountPage` clears the server message on any edit (text, gender, state) |
| 5 | Failed airtime page says "Amount delivered" | `BillReceiptView` shows the delivered row only for `success` and `partial`. Also hidden while `processing`, where nothing is delivered yet. Applies to airtime, data, electricity and cable receipts |
| 6 | Fee copy hardcodes "3 free" and "₦10" | `p2p_confirm_sheet.dart` builds the lines from the preview: "You have used all your free transfers today. A ₦X fee applies." (X from `fee`) and "A ₦Y stamp duty applies to this transfer." (Y from `stamp_duty`). The preview has no free-per-day field, so the count of 3 is no longer shown |
| 7 | Free-left counter counted the current transfer | The server sends the slots left BEFORE this transfer (`Quote.free_left_today`). The sheet now says "Free transfers left after this one: N", or "This is your last free transfer today." |
| 8 | Bank search misses "guaranty" | New `lib/features/transfers/domain/bank_search.dart`: name contains the query, or every word is in the name, or the query starts a known nickname group (GTBank, First Bank, UBA, FCMB, Stanbic, Access/Diamond, Wema/ALAT, Polaris, OPay) and the name holds any name in the group. Queries under 3 letters never use nicknames |
| 9 | Over-balance copy says "purchase" on transfers | The server shares `INSUFFICIENT_BALANCE_MESSAGE` ("Wallet balance is not enough for this purchase", pinned by a backend test) between bills and transfers, so the app now uses its own copy for that code: P2P "Your wallet balance is not enough for this transfer.", bank "...for this transfer and its fees." |
| 10 | Footer "Report issue" sends nothing | One entry point. For transfers (P2P and bank) the footer opens the real report sheet (`POST /transactions/{reference}/report`) and the second in-card row "Report a problem" is gone. For every other transaction the footer opens a sheet with "Email support": a `mailto:` to support@timpbills.com with the reference in subject and body (`%20` encoding, no `+`), and an inline fallback if no mail app opens. The backend report endpoint only accepts transfer types, so bills still go by email |
| 11 | Slow transaction detail page | Cause found: `TransactionDetailView` created `repo.getByReference(...)` inside `build()`, so every ancestor rebuild restarted the spinner and sent a new `GET /transactions/{reference}`. The future is now held in state and re-created only when the reference changes. Mutation check: the old code made 3 requests for 2 rebuilds, the fix makes 1. The one 6 s load seen in the sim pass was not reproduced, so a slow server answer is not ruled out |
| f | Backend: notices and DVA scripts have no user filter | `scripts/send_anchor_notices.py` and `scripts/deactivate_paystack_dvas.py` take `--user-id UUID` |

## How
Backend `--user-id`:
- `send_anchor_notices.py` keeps the eligibility rules and the once-per-user dedupe, then keeps only that user's target. A user who is not eligible, or does not exist, gives `eligible=0` and sends nothing. `moved_backfill` filters the pending migrations the same way.
- `deactivate_paystack_dvas.py` applies one `scope` condition to every count, the apply query and `remaining_active`, so the numbers describe that user only.
- A filtered run prints one extra line `scope=one_user`. A default run prints exactly what it printed before. Output stays counts only, never the id. A malformed UUID exits 2 ("use a user UUID").
- Rejected alternative for #9: change the server message. It is shared with bills and pinned by a test; a server change belongs in its own PR.
- Rejected alternative for #6: add `free_per_day` and the fee to the preview. It would need a backend change and a new FE guide capture; the quote already carries the fee and duty.

## What's involved
- Backend (worktree `p7-fixes`): `scripts/send_anchor_notices.py`, `scripts/deactivate_paystack_dvas.py`, `tests/scripts/test_send_anchor_notices.py`, `tests/scripts/test_deactivate_dvas.py`, `docs/deployment/anchor-cutover-runbook.md` (4.3, 6.5), `docs/sop/2026-12-10-anchor-phase7-cutover.md` (script commands), `docs/checklist/master-build-checklist.md`.
- Mobile: `lib/features/bank_account/presentation/widgets/bank_account_card.dart`, `lib/features/dashboard/presentation/widgets/balance_card.dart`, `lib/features/anchor_account/presentation/pages/activate_account_page.dart`, `lib/core/widgets/feedback/bill_receipt_view.dart`, `lib/features/transfers/presentation/widgets/p2p_confirm_sheet.dart`, `lib/features/transfers/presentation/widgets/bank_select_sheet.dart`, `lib/features/transfers/domain/bank_search.dart` (new), `lib/features/transfers/domain/p2p_error.dart`, `lib/features/transfers/domain/bank_transfer_error.dart`, `lib/features/transactions/presentation/widgets/transaction_detail_view.dart`, `lib/features/transactions/presentation/widgets/shared/tx_detail_components.dart`. No new packages, no API change.

## Verification
- Backend: ruff on the touched files; `tests/scripts/test_send_anchor_notices.py` and `tests/scripts/test_deactivate_dvas.py`, 25 tests pass locally. New tests cover one-user dry run and apply, the once-per-user rule under the filter, an ineligible and an unknown user, no `scope` line by default, `dva_reminder`, `frozen_reminder`, `moved_backfill`, and a bad UUID. CI runs the full suite.
- Mobile: `flutter analyze` clean on the touched folders; 362 tests pass across the touched areas (transfers, transactions, bank account, anchor account, dashboard balance card, bill receipt, cable and electricity status pages). New or changed tests: `bank_account_card_test` (polling, stop rules, rejection with retry), `balance_card_send_test` (frozen), `activate_account_page_test`, `bill_receipt_view_test`, `p2p_confirm_sheet_test`, `p2p_amount_page_test`, `bank_search_test`, `bank_select_sheet_test`, `transfer_error_copy_test`, `report_sheet_test` (footer routing, one entry point, fetch once), `tx_report_sheet_test`.
- Not done: no simulator pass of these fixes, and the scripts were not run against staging.

## Operate / roll back
- Scripts: add `--user-id <uuid>` to a dry run first, then `--apply`. Removing the flag restores the old behaviour. Reverting the PR restores the old scripts.
- Mobile: revert the three commits; there is no data or API dependency.

## Follow-ups
- Eyeball these fixes in the next simulator pass (the rejection loop on staging user 3 needs a fresh sandbox BVN, finding g).
- If bills and transfers should get separate balance messages from the server, reword `INSUFFICIENT_BALANCE_MESSAGE` and its test in `app/services/p2p_errors.py`.
- If the transfer preview should carry `free_per_day`, add it to the preview schema and FE guide, then the sheet can show "N free transfers a day" again.
- The "Report issue" email path has no in-app ticket; a bill report endpoint on the server would replace it.
