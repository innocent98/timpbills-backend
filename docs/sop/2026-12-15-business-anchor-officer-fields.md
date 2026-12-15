# Business: Anchor create, director share and phone format

**What shipped:** two more fixes to the business create at Anchor, found by the B10
staging run (follows `2026-12-15-business-anchor-business-bvn.md`).

## Why (each is an Anchor sandbox 400, read from the real answer)
| Sandbox answer | Cause | Fix |
|---|---|---|
| `percentageOwned must not be null` | A director entry sent no share (we sent it only for an owner) | A director sends `percentageOwned: 0` (the docs example does too) |
| `phoneNumber size must be between 11 and 11` | We pass `+2348012345678` through; Anchor wants the 11 digit local `08012345678` | `to_anchor_phone` turns a `+234` or `234` number into the local form, for the business and for officers |

## Where
`app/integrations/anchor/business_schemas.py` (`to_anchor_phone`, `OfficerInput.to_anchor`),
`app/integrations/anchor/business.py` (`business_customer_body`). Tests:
`tests/integrations/test_anchor_business_client.py`.

## Not fixed here: needs a decision (contract change)
The sandbox also refused a create whose officer had no `address`, no `phone`, no `email`, or a
free text `title` (only `CEO, COO, CFO, President, CIO, VP, Treasurer, Controller, Manager,
Partner, Member` are accepted). Our API treats all four as optional and `title` as free text,
so the owner cannot know before approval. Options: require address, phone and email per
officer at submit (new `missing` codes) and make `title` a pick list. This changes what the app
sends; B10 captures show the failures.

## Verification
62 tests in the two touched files pass. Staging proof: B10 run (a create with fake identity
data was accepted by the sandbox once these three fixes and the officer details were in).

## Operate / roll back
No migration, no setting. Revert the commit.
