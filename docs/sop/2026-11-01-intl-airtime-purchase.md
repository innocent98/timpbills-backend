# SOP: international airtime purchase (2026-11-01)

## What shipped
`GET /bills/airtime/international/variations` and `POST /bills/airtime/international`, behind `BILL_INTL_AIRTIME_ENABLED` (off). Plan Task 9. Branch `feature/intl-airtime-purchase`. No migration: the enum value, label and refundable set landed with #38.

## Why
Adebayo wants international airtime on sale. It was blocked on pricing and a fee decision. Pricing is now known and the N100 fee was dropped (2026-10-31).

## How
| Decision | Why / rejected alternative |
|---|---|
| Charge is `variation_rate` x foreign amount, or `charged_amount` when fixed, from a live fetch at purchase | Same guarantee as Showmax. Browse list is cached 30 min, never used to price |
| `expected_amount` is naira; a mismatch is 409 `PRICE_CHANGED` before any tx row | The rate is live, so this is routine here |
| Always send `amount`, in foreign units; fixed rows send their own `variation_amount` | Docs say optional and ignored; the sandbox answers 011 "amount is empty" without it, fixed rows too |
| A delivered result counts as full delivery (`_intl_full_delivery` in `apply_provider_result`) | **VTPass echoes the sent `amount` as delivered.** 5 GHS read as N5 of N661.15, and the partial path would refund N656.15 while the airtime arrived. Every settle route (sync, webhook, reconcile) goes through this one function. VTPass's figures stay in `meta.provider_reported_amount`, `provider_total_amount`, `provider_amount_label` |
| Figures that do not fit raise `log.error` and `meta.delivery_amount_mismatch`, with no refund | `unit_price` must equal the foreign amount or the charge, and `total_amount` must be at least half the charge. Catches live treating `amount` as naira. Sandbox purchases always trip it, because the sandbox debits the echoed figure |
| Rows with no usable price are dropped | Sandbox rows are all 0.00. Selling one would give airtime away |
| Empty list: 200 on browse, never cached (operators too); 503 at purchase | Live operators can return none on a repeat call. Must not read as "unknown variation" or debit |
| `email` is the account email, `phone` the buyer, `billersCode` the recipient | `email` is documented mandatory, though the sandbox accepted a pay without it |
| Operator is checked against the country | Stops a mismatched pair reaching VTPass |
| Round half-up to kobo; mobile must match | Any drift only surfaces as PRICE_CHANGED, never a wrong debit |

## What's involved
`app/integrations/vtpass/{base,client,fake,schemas}.py`, `app/services/bill_service.py` (`purchase_intl_airtime`, `_intl_charge`, `_intl_full_delivery`), `app/api/v1/endpoints/bills.py`, `app/schemas/bills.py`. Scripts `capture_vtpass_intl_airtime.py`, `capture_intl_airtime_purchase.py`. Captures `docs/captures/vtpass-intl-airtime/`, `docs/captures/intl-airtime-purchase/`. Mobile: see the mobile SOP.

## Verification
Tests: `tests/api/test_bills_intl_airtime_purchase.py`, `tests/integrations/test_vtpass_client_intl_airtime.py`. The fake echoes the foreign amount like the sandbox, so the false-refund trap is under test.

Real sandbox, through the running app: flexible purchase N661.15, no refund, wallet exact; provider code 010 refunded in full. Raw provider: pending on `phone=201000000000`, then requery.

| `amount` sent, sandbox | Result |
|---|---|
| 5, 50 | delivered; `transactions.amount` echoes it; `Amount: "NGN5"` |
| 2.5 | delivered 2.5; requery shows 3, `Amount` still `NGN2.5` |
| 5000, past the range in the name | delivered: the sandbox enforces no range, we do |
| none | 011 "amount is empty", also on fixed rows |

**So `amount` is honoured by the sandbox in the sense of required and echoed. Whether live honours it, in which currency, and what it charges is not proven.** `Amount: "NGN5"` even suggests VTPass may read it as naira. If live treats 5 as N5, the recipient gets far less than paid for. Only a real purchase can settle this.

Also from the sandbox: other numbers do not fail as documented (08022222222 delivered); test numbers key on `phone`, not `billersCode`; 500000000000 gives 083 and requery 015; one pay took over 20s.

## Operate / roll back
Flag off is the rollback: routes 503 before any debit. Before the production flag, run one real flexible purchase with the country, operator and amount Adebayo approves, then compare: airtime received, VTPass wallet debit, `meta.provider_reported_amount`. Expected: VTPass debit is about the rate x amount less commission.

## Follow-ups
* Staging against the sandbox shows empty variation lists, so a staging device smoke cannot buy. Adebayo decides: a sandbox-only price overlay, or skip staging and use the one real purchase.
* Shared path, own PR: 083 with HTTP 200 refunds with no requery; requery 015 during a slow pay can refund a purchase that then delivers; 019 on a retried pay refunds at once. Affects every bill type.
* If a real delivery is ever partial, we would not refund it, as VTPass offers no reliable naira figure. Revisit after the real purchase.
* Sandbox shows 4% commission; the live figure is unknown.
