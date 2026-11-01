# SOP: hold VTPass purchases until a failure is proven (2026-11-01)

## What shipped
Ambiguous VTPass answers no longer refund. A purchase is refunded only on a documented final failure, or after VTPass has answered `015` for 30 minutes. Branch `fix/vtpass-083-015-refund` -> `develop`. Affects every bill type: they share `translate_response` and `apply_provider_result`.

## Why
A failed result refunds the wallet. `translate_response` failed every code it did not list, so a purchase that was still running, or had already delivered, could be refunded: the user keeps both the service and the money, and nothing takes it back. VTPass documents the opposite rule: "Take any response that differs from the guidelines provided here as pending" and requery ([response codes](https://www.vtpass.com/documentation/response-codes/)).

Paths proven against the sandbox (`docs/captures/vtpass-ambiguous-codes/`, `scripts/capture_vtpass_ambiguous_codes.py`):

| Sandbox answer | Old behaviour |
|---|---|
| `/api/pay`: HTTP 500 with `083` | Temporary, then `_post_pay` resent the same `request_id`, then the sweep's requery got `015`: **refund** |
| Repeat `/api/pay` on a used `request_id`: `014`, while the first attempt was `delivered` | **Refund of a delivered purchase** (what the resend produced) |
| `/api/pay`: HTTP 200, empty body | `ProviderPermanentFailure`: **immediate refund** |
| `/api/requery` of an id it has no record of: `015` | **Refund**, however recent the purchase |

Found in the code, not captured: a requery rejected for account reasons (`087`, `027`, `021`) was read as a failed bill, so a credentials or IP-whitelist fault would have refunded every purchase in flight.

## How
| Decision | Detail |
|---|---|
| Default flips to pending | `translate_response`: only a listed code fails. Unknown, missing, `083`, `014`, `019` stay pending and log a WARNING. |
| Final everywhere | `_FAILED_CODES`: `016`, `040`, `091`, plus nested `failed` / `reversed`. |
| Final on pay only | `_PAY_REJECTION_CODES`, applied with `pay_response=True`. The same code on a requery describes the query. The default is off, so a caller that forgets gets a slower refund, never a wrong one. |
| `015` | Refunded (reason `provider_failed_code_015`, with the failure notification) once VTPass has kept answering `015` for 30 minutes from the **first** `015` (`meta.requery_not_found_since`, `_NOT_FOUND_REFUND_AFTER`). Tx age alone never refunds. |
| `015` exceptions | Never refunded if VTPass ever acknowledged the purchase (`meta.vtpass_acknowledged`, set on any in-progress result), or if the tx is still `pending`: that status means it never reached the provider step and may never have been debited, so a refund would mint money. |
| Anything else held | Stays `processing` and keeps being requeried, so it settles itself when VTPass answers. Past 6 hours (`_HELD_ALERT_AFTER`) ops gets one ERROR and `meta.needs_ops_review`, including when the requery itself keeps returning 5xx. |
| Pay 4xx | The body is read. Only a code that proves failure refunds; a bare 403/429 or a 4xx carrying `083` is temporary. |
| Resending | `_post_pay` retries only `ProviderConnectFailure` (connection never opened). After a read timeout or 5xx the first attempt may have landed. |
| Unreadable 200 | Non-JSON or non-object body is `ProviderTemporaryFailure`. This applies to all VTPass calls, not only pay. |
| Held txs are not failed | A terminal `failed` after 6 hours was the first version; the review showed a long VTPass outage would fail every purchase in flight, unrefunded, and stop requerying them. |
| Late delivery | A delivered webhook on an already failed tx logs ERROR `delivered after tx finalized`. The tx does not change: no automatic claw-back exists. |

**Rejected:** refunding `015` straight away (the reported bug). Never auto-refunding `015` (every lost request would need ops by hand, and the docs say it means the id was never used). Moving `030` to pending (VTPass lists it under codes to treat as failed during a purchase). Keeping `019` as a failure: it is documented with no statement that nothing was charged, so it requeries, and a real double purchase is refunded after the 30 minutes.

**The 30 minutes is a judgement call.** VTPass publishes no bound on how long a request can stay invisible to requery. Confirm with VTPass support; change the constant if they give a number.

## What's involved
| Path | Change |
|---|---|
| `app/integrations/vtpass/client.py` | Code buckets, `translate_response`, `_post_pay` retry and 4xx handling, `_send`, `_handle_response` |
| `app/integrations/vtpass/base.py` | `ProviderConnectFailure` |
| `app/services/bill_service.py` | Records `vtpass_acknowledged` on an in-progress result |
| `app/workers/tasks/reconcile_tasks.py` | `015` persistence, `_flag_held_for_ops`, `_reconcile_bills` |
| `app/api/v1/endpoints/webhooks.py` | Late-delivery ERROR. Webhooks use the default (`pay_response` off) |
| `app/services/admin_service.py` | Unchanged. Admin requery on a `015` or `083` now leaves the tx as it is; the sweep settles it |

No migration, config or API shape change. The app sees `processing` for longer, which it already handles.

## Verification
RED first, through the real mapper: requery `015` at 2 minutes and requery `087` both moved the tx to `failed` before the fix. An independent Opus review followed; its fixes are in this PR (pay 4xx, pending-tx guard, `015` persistence, non-terminal alerting). New tests in `tests/integrations/test_vtpass_client_translate.py`, `test_vtpass_client_ambiguous_pay.py`, `tests/workers/test_reconcile_bills.py`, `tests/api/test_webhooks_vtpass.py`. CI ran the full suite.

Not verified: a real `083` on production, and whether VTPass can deliver a request after answering `015`. Both are sandbox-scripted or inferred.

## Operate / roll back
Revert the commit. Watch for `vtpass: unconfirmed outcome treated as pending` (WARNING), `delivered after tx finalized` (ERROR, a real loss to chase) and `tx unresolved past alert window` (ERROR, the user's money is held). To find them: `meta->>'needs_ops_review'` on transactions. Clearing one is manual: admin requery once VTPass answers.

`pay_response=True` must be on every `/api/pay` body. A purchase method without it refuses nothing: rejections wait 30 minutes for the refund instead of failing at once. PR #41's `purchase_intl_airtime` needs it when the two branches meet.

## Follow-ups
- Ask VTPass for the bound on `015` and what `083` on `/api/pay` means for the request.
- `_reconcile_bills` takes `.limit(50)` with no ordering, so a large backlog of held rows can starve others.
- The ERROR lines are log lines, not an ops queue. `needs_ops_review` has no admin filter.
- Requery 4xx (for example a credentials fault) still ends in terminal `failed` with no refund after 5 attempts: the older S3C-P3 path, unchanged here.
- A refund blocked by `KycCapExceeded` defers forever at WARNING (pre-existing).
- `apply_provider_result` commits the refund before the transition, so a delivered webhook in that gap gets success plus refund (pre-existing, narrow).
