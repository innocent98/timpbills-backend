# Business: send `businessBvn` to Anchor, and free a refused create

**What shipped:** the business create to Anchor now carries `businessBvn` for a
`Business_Name` customer, and a create that Anchor refused with a plain 400 or 422 can be
tried again. Found by the B10 staging run (first real Anchor sandbox send).

## Why
- Anchor sandbox answered `POST /api/v1/customers` with **400 `businessBvn must not be blank`**
  for a `Business_Name` business, so approval never got past the send (open question K2).
  Nothing sent `businessBvn`.
- That 400 is a definite refusal, but `anchor_create_attempted_at` stayed set. The next
  try then took the "unknown outcome" path (`KybCreateUnknown`, ops alert) and the business
  was stuck until someone cleared the column by hand.

## How
| Change | Where |
|---|---|
| `businessBvn` = the proprietor's BVN: the account holder's owner officer first, else the first owner. Only for `Business_Name`; other registration types send nothing (no Anchor answer asks for it yet) | `BusinessKybService._business_bvn`, `_business_input` in `app/services/business_kyb.py` |
| A plain 400 or 422 answer from the create clears `anchor_create_attempted_at` (nothing was created). Timeouts, 5xx, 408/409/429 and the "already exists" answers (email or BVN in use, duplicate reference: may be our own lost create) keep it: the outcome is unknown | `BusinessKybService._send` |

Rejected: clearing the marker on every error (a lost answer may have created the customer; a
second create would duplicate it).

## Verification
`tests/business/test_business_kyb.py` (4 new tests): Business_Name sends the account holder's
BVN and not the second owner's; other types send none; a 400 clears the marker and frees the
claim; a timeout, 409, 429 or email in use answer keeps the marker. Staging proof: the B10 run (see
`docs/sop/2026-12-10-business-customers.md`, staging section).

## Operate / roll back
No migration, no setting. Revert the commit to roll back. A business already stuck by the old
behaviour needs `anchor_create_attempted_at` cleared once (ops) before approving again.

## Follow-ups
- Registration types other than `Business_Name` may need a business BVN too; the sandbox run
  covers `Business_Name` only (Anchor's docs do not say what the field means).
