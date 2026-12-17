# Stamp duty collected into our account; minimum transfer ₦100

**Shipped:** branch `fix/collect-stamp-duty` (2026-12-17). App wording: `timpbills` branch `fix/min-transfer-100`.

## Why
- Anchor takes the ₦50 stamp duty (transfers of ₦10,000 and above) from **our** account, not the sender's (owner, 90% sure). The app only recorded it in the user's wallet and moved nothing, so we paid ₦50 per such transfer while the ₦50 stayed in the user's Anchor account.
- Owner asked for a ₦100 minimum (was ₦50).

## How
- New default for app setting `anchor_nip_stamp_duty_mode`: `we_collect`. Before the NIP transfer, the duty moves sender to Master by a book debit (its own `levy` transaction), through the same code path as the ₦10 fee (`BookPurpose.fee`, so no migration).
- If the duty cannot be taken, no transfer is sent and the fee is returned.
- It is returned whenever the transfer is rejected, never arrives, is returned by the bank, or is orphaned by a crash.
- Order: fee, counterparty, duty, transfer row. `_pay_charge` locks the transfer and takes nothing once it is no longer pending (review finding: a request stalled for over 10 minutes could take the duty after the orphan sweep had closed it).
- Whether to send the duty back by book credit is decided from what happened (a book debit exists), not from the current setting. Rows created before this change keep the old behaviour.
- Balance totals (`in_flight_outbound_total`, `unmirrored_outbound`) no longer count a collected duty twice.

## Settings
| `anchor_nip_stamp_duty_mode` | User pays | We move it |
|---|---|---|
| `we_collect` (default) | ₦50 | sender to Master |
| `anchor_deducts` | ₦50 | nothing (Anchor takes it from the sender) |
| `none` | nothing | nothing |

## Files
`app/services/anchor_bank_transfer_service.py`, `bank_transfer_fee_service.py`, `anchor_money_service.py`, `wallet_hold_service.py`, `wallet_migration_service.py` (docstring), `outbound_limit_service.py`, `p2p_errors.py`.

## Verification
Transfer, settlement and send API tests pass (105), with new cases for: duty collected, duty failure, late duty, orphan with both charges, orphan with a duty never sent, stalled request. Independent review (Opus). **Not verified live.**

## Operate
- **Live proof:** send ₦10,000 to a bank and check in Anchor that the sender's account lost ₦10,000 plus ₦50 (plus any fee) and no more. If the sender lost ₦100 of duty, Anchor also takes it from the sender: set the mode to `anchor_deducts`.
- No migration. Nothing to run on the server.

## Follow-ups
- After an "absent" transfer later appears at Anchor, the refunded fee and duty stay refunded (we bear both). Same as the fee before.
- `unmirrored_outbound` counts `fee_kobo` for sending rows although the fee is already mirrored (older than this change; slightly lowers what an admin can hold).
