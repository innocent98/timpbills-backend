# SOP: keep VTPass commission per bill (Earn engine step C1, 2026-12-09)

## What shipped
Every VTPass bill that succeeds now stores what VTPass pays us on it in `transaction.meta.provider_commission` (`rate`, `rate_type`, `computed_amount`). No money moves, no endpoint or response changes, no migration, no flag. It exists so the Earn engine (C2) can cap cashback at half of the real commission, with real data collected before any rate is switched on.
- **Branch:** `feature/commission-capture`, PR to `develop`.
- **Plan:** `docs/superpowers/plans/2026-12-10-sogo-betting-epin.md` section 8 (C1, N14).

## Why
We stored no commission (`grep commission app/` found nothing) and the VTPass client dropped `commission_details`. Cashback needs the real rate per service; guessing it from sandbox captures would put cashback above what we earn.

## How
| Decision | Why / rejected alternative |
|---|---|
| Parse `content.transactions.commission_details` (`rate`, `rate_type` of `percent` or `flat`) in `translate_response`, which already serves pay, requery and the VTPass webhook | One parser for every path. Rejected: reading `raw` later |
| Store the **rate and type** and compute our own amount: percent = delivered amount × rate / 100, flat = the rate, rounded down to kobo | The amount VTPass reports differs between the pay and the requery answer for one bill (airtime ₦50: 1.7500000000000002, then 2); the rate is stable (3.50 in both captures) |
| First rate wins: a later requery or webhook never rewrites `provider_commission` | Stable figure per bill |
| Unreadable or missing commission is `None` and the bill still succeeds | Bookkeeping must never change a purchase outcome |
| Recorded only on delivered; partial delivery computes on the delivered amount | A failed bill earns nothing |
| `provider_commission` added to `INTERNAL_META_KEYS` | Business data, hidden from the customer's transaction views; admin views keep it |

## What's involved
`app/integrations/vtpass/schemas.py` (`commission_rate`, `commission_rate_type` on `BillPurchaseResponse`), `app/integrations/vtpass/client.py` (`_commission_from`, `translate_response`), `app/services/bill_service.py` (`_record_provider_commission`, called from `apply_provider_result`), `app/utils/masking.py`. Sogo products have no VTPass commission and are untouched.

## Verification
`tests/services/test_provider_commission.py` (19), built from the real captures in `docs/captures/vtpass-ambiguous-codes` (airtime 3.50% percent, pay and requery) and `docs/captures/vtpass-education` (WAEC registration flat 150). Related VTPass, webhook, reconcile and masking tests unchanged and passing locally; ruff clean. CI runs the full suite. Not an FE change, so no FE guide.

## Operate / roll back
Nothing to switch on. Revert the PR to stop recording; stored `provider_commission` values are harmless. Query what we have collected, per service, before choosing cashback rates: `select meta->>'service_id', meta->'provider_commission'->>'rate' ...` on successful bills.

## Follow-ups
- Let it run on staging and production, then read the real rates per service (data and electricity were never captured).
- Data, electricity and cable cashback stay off until a real rate is stored (C2 rule).
- Backfill for bills before this change is not possible from our own data (only `raw` for recent rows); not planned.
