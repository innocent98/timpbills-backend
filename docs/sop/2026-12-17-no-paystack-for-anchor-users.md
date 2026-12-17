# No Paystack money in for users with the new account on

Date: 2026-12-17. Branch `fix/no-paystack-for-anchor-users`.

## What shipped

For any user `anchor_enabled_for` returns true for (staff list today, everyone at
the public switch): no card top up, no new Paystack virtual account, and an
existing one is no longer returned.

## Why

Card top up was refused only once the wallet had moved to Anchor, or at the
public switch. A staff user waiting for their account number was still sent to
Paystack. The owner's rule: once Anchor is on for someone, no money goes through
Paystack.

## How

`app/api/v1/endpoints/wallet.py` (flag, fund, get virtual account) and
`app/services/virtual_account_service.py` (provision). The Paystack webhook is
unchanged, so money already on its way is still credited.

## Consequence

Such a user cannot add money until their account number is issued. What is
already in their balance can still be spent.

## Verification

`tests/api/test_no_paystack_for_anchor_users.py` (4 tests, failing before the
change) plus the funding, wallet, cards and virtual account test files. Captures
in `docs/captures/no-paystack/`.

## Follow ups

* Paystack virtual account numbers already issued still receive money. Closing
  them is runbook step 8.
* Old app builds still draw the Paystack card; its requests are now refused.
