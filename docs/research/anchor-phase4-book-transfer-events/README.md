# Anchor sandbox: book transfer webhook events (2026-12-03, for phase 4)

Copied verbatim by Adebayo from the Anchor dashboard event tab (sandbox, `env: TEST`). Sandbox ids only, no PII. These are evidence for phase 4 (bills, refunds and rewards on book transfers).

- **Trigger:** a dashboard book transfer at 2026-12-03T14:05:58 UTC from deposit account "Probe Test" (`17961631162211-anc_acc`, NUBAN ending 9098) to probe deposit account `17961631169632-anc_acc` (ending 7311).
- [01] `book.transfer.initiated`, [02] `book.transfer.successful`, both with the same transfer id `17963067586951495-anc_trsf` and 0.25 s apart.

## What they show
| Finding | Consequence for phase 4 |
|---|---|
| **The sandbox does emit `book.transfer.*` events** for dashboard book transfers | This corrects the spec note (section 5.7, observed 2026-12-02) that the sandbox dashboard offers no book-transfer events. A webhook can confirm a book transfer, not only the synchronous API response |
| **Payload is a pointer only**: event id, type, `createdAt`, `env`, and relationships `transfer` (`type: BOOK_TRANSFER`), `account` (the **source**), `destinationAccount` (the **receiver**), `customer` (the source's customer), `program`. **No amount, no status, no reference** | Never credit or debit from the body. Fetch the transfer (`GET /transfers/{id}`, `/transfers/verify/{id}`, probes 14 to 16) and act on its `status` and `amount`, as phase 3 does for inbound |
| `customer` belongs to the **source** account (checked: `GET /accounts/{id}` gives each probe account a different customer, and the event carries the source's) | A handler that routes by `customer` would pick the sender; route the receiving side by `destinationAccount` |
| The event type sits in `data.type` and the transfer id in `data.relationships.transfer.data.id` | Same envelope as `nip.inbound.*` handling in phase 3 (`app/services/anchor_events.py`) |

## Delivery to staging: not seen yet
The staging receiver (`/api/v1/webhooks/anchor`) stored **no** Anchor event after 2026-12-03 00:24 UTC, and the staging API log shows no POST from Anchor around 14:05 UTC. Most likely the book events were not ticked on the webhook at that moment (Adebayo ticked all events afterwards). Phase 3 (#66) has no handler for `book.transfer.*`: such a delivery would be stored with `processed=false` and changes no money. One more dashboard book transfer, now that all events are ticked, will show whether Anchor delivers it and whether its sender IP passes the allow-list.
