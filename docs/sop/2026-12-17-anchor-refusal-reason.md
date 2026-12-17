# Keep Anchor's reason when it refuses an account step

**Shipped:** branch `fix/anchor-refusal-reason` (2026-12-17).

## Why
The first live account stopped at `create_deposit_account_failed status=412`. The reason ("SAVINGS product is not enabled in this organization") was thrown away, so it took a hand-run script on the server to learn it.

## How
`AnchorAccountService._refused` puts Anchor's detail (digit runs of 10 or more and email addresses masked, 200 characters at most) into `last_error` for the account create and account number steps only, and logs `anchor_account_refused` once, only when the text changes. The admin Anchor account list already shows `last_error`.

The identity check step records the status only: its request carries the BVN, date of birth and gender, so Anchor's reply could repeat them (automated security review).

## Verification
`tests/services/test_anchor_account_service.py` (new case: reason kept, digits masked, logged once). Not verified live.

## Operate
No migration, nothing to run. Server log: `grep anchor_account_refused`.

## Follow-ups
- Anchor live setup: the SAVINGS product must be enabled for the organisation before anyone can get an account (asked 2026-12-17).
- A `customer.identification.approved` event arrived while the customer record still said `unverified`; waiting on Anchor's explanation before changing how it is handled.
