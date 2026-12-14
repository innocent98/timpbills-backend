# Bank suggestion from an account number (2026-12-14)

**What shipped:** `POST /api/v1/transfers/bank/suggest` (branch `feature/send-shortcuts`, PR to `develop`). Off by default behind the app setting `bank_suggest_enabled`.

**Why:** on "Send to bank" the user had to find the bank by hand. Anchor offers a bank list and a name enquiry, nothing that guesses the bank. Adebayo approved suggestions on 2026-12-14.

## How it works

| Step | Rule |
|---|---|
| Own route first | The caller's own number gives nothing. Another Timpbills account gives one `timpbills` route, with no name enquiry |
| Narrow | The caller's own past banks (up to 2), then OPay `100004`, PalmPay `100033` and Moniepoint for phone style numbers, then banks whose NUBAN check digit allows the number |
| Cap | At most 5 name enquiries per number, 3 at a time, 8 seconds in all |
| Return | Only the banks that answered, each with a signed `beneficiary_ref` that lives 10 minutes |

Moniepoint is `090405`; a listed bank whose name contains "moniepoint" wins over the code (the Anchor sandbox lists `090405` as "ROLEZ MICROFINANCE BANK").

## Abuse guards

A name enquiry answers with the holder's name, so the endpoint could be used to harvest names.

| Guard | Value |
|---|---|
| Per user, per minute / per day | 5 / 30 numbers |
| Shared lookup budget | the one `bank/resolve` uses; every name returned counts one unit |
| Numbers no bank knows | 10 in an hour turns suggestions off for that user for an hour |
| Whole platform | 5000 enquiries a day; a warning is logged at 80% |
| Who gets nothing | users who may not send money |
| Cache | per user, keyed by HMAC, value encrypted, 10 minutes |
| Transport and logs | POST (number stays out of access logs); logs carry counts and the sender id only |

One Opus security review was done: no high findings, one medium (several names for one budget unit) and the lows were fixed in `c9439403`.

**Accepted:** the miss window is fixed, not rolling (the daily cap bounds it). About 34 verified accounts working together could use up the platform's daily ceiling, which turns suggestions off for everyone until the next day; picking the bank by hand still works.

## What is involved

- `app/services/bank_suggest_service.py` (new), including the NIP to CBN code map for check digits
- `app/api/v1/endpoints/transfers.py`, `app/api/deps.py`, `app/schemas/bank_transfers.py`
- `app/services/p2p_recipient_service.py`: `charge_day`
- `app/services/app_setting_admin_service.py`: `bank_suggest_enabled` (bool, default `false`, change needs approval)
- No migration

## Verification

- `tests/services/test_bank_suggest_rules.py`, `tests/api/test_bank_suggest.py`, `tests/api/test_bank_resolve.py`, `tests/services/test_p2p_recipient_service.py`: 53 passed. `ruff check app tests` clean.
- Live, local: `scripts/capture_bank_suggest.py` against uvicorn with a scratch Postgres and Redis and the FAKE Anchor client. Captures in `docs/captures/bank-suggest/`.
- **Not verified:** how often the right bank is found. The Anchor sandbox returns a random name for ANY number, and the fake does the same, so only production can show this. Anchor's price and rate limit for a name enquiry are not known.

## Operate / roll back

- Turn on: admin app settings, `bank_suggest_enabled` = `true` (second admin approves). Do this only once Anchor's price and rate limit for name enquiry are known. On the sandbox the answers look like nonsense.
- Turn off: set it back to `false`; the app then shows the plain bank picker. No deploy needed.
- Watch: log lines `bank suggest global ceiling nearly reached` / `reached`.

## Follow-ups

- Measure the hit rate in production, then tune the candidate order and the cap of 5.
- `POST /transfers/bank/resolve` still answers users who may not send money, and has the same timing difference for unreachable own accounts that suggestions no longer have.
