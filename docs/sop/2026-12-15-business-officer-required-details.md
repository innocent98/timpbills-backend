# Business: officer address, phone, email and title are required to submit

**What shipped:** a business cannot be submitted until every officer has an address, a phone,
an email and a title from Anchor's list. Drafts still save without them. Adebayo's decision
("Yes, require them", relayed by lead 13, 2026-12-15) after the B10 staging run showed Anchor's
sandbox refusing an officer without them.

## Why
Our API treated the four as optional and `title` as free text. Anchor's sandbox answered
the create with `address must not be null`, `phoneNumber must not be blank`, `phoneNumber size
must be between 11 and 11` and `Invalid enum value ... for the field: 'title'`. The owner had no
way to know, and compliance could approve a business that Anchor then refused.

## How
| Rule | Where |
|---|---|
| `title` is a fixed list: CEO, COO, CFO, President, CIO, VP, Treasurer, Controller, Manager, Partner, Member (422 otherwise) | `OFFICER_TITLES`, `OfficerTitle` in `app/schemas/business.py` |
| Officer `phone` is stored as 11 digit local (`+2348012345678` becomes `08012345678`); any other length is a 422 | `_local_phone` in `app/schemas/business.py` (uses `to_anchor_phone`) |
| Submit refuses with 422 `SUBMIT_INCOMPLETE`; each incomplete officer is one `missing` item `OFFICER_DETAILS_INCOMPLETE` with `officer_id` and `fields` (some of `address`, `phone`, `email`, `title`) | `BusinessService.missing_items` in `app/services/business_service.py` |
| The picker list is `officer_titles` on every business view (`GET /businesses/me` and the write answers) | `BusinessService.view` |

Decisions: the check is a **submit** rule only. It is not in `_check_structure`, so an officer
change after verification is never blocked by details an older officer never had. Existing
free text titles stay stored; they just count as missing at the next submit.

## Verification
`tests/business/` (199 before the new tests, all pass, plus 5 new in
`tests/business/test_businesses_api.py`: draft saves, submit names the fields, a patch clears
the item, phone stored local and wrong length refused, title list enforced and exposed). Test
factories now give officers the four details by default. Staging proof: B10 captures.

## Operate / roll back
No migration or setting. Revert the commit.

## Follow-ups
- The mobile app has no business screens yet; when they are built they need the four fields and a
  title picker fed by `officer_titles` (see the FE guide).
- Officer changes after verification are not synced to Anchor (B18).
