# SOP: Account bank intro fields (UI redesign gaps 11 and 12)

> Status: PR `feature/ui-account-bank-fields` to `develop`. Two additive response fields on existing routes, one new setting, no migration, no change to any money path. FE guide: `docs/fe-integration-guide-ui-account-bank-fields.md` (captures in `docs/captures/ui-account-bank-fields/`).

## What shipped
| Change | Purpose |
|---|---|
| `GET /account/bank`: `bank_name` falls back to `ANCHOR_PARTNER_BANK_NAME` while the account has no bank name | the "Get account" intro ticket names the partner bank before the account exists (gap 11) |
| `POST /account/bank/phone/start`: response adds `resend_available_in` (seconds) | the resend timer follows the server cooldown instead of a local 60 (gap 12) |
| `ANCHOR_PARTNER_BANK_NAME` setting (default `Providus Bank`) | the displayed partner name, changeable per environment without a release |

## Why
The redesign's intro ticket and code step had no server data for either, so they used a hidden field and a local timer.

## How
- Pure presentation: `_body` returns `row.bank_name or settings.ANCHOR_PARTNER_BANK_NAME`; the feature-off body (`{"enabled": false}`) is untouched, as is every status and money rule.
- `resend_available_in` is `settings.OTP_RESEND_COOLDOWN_SECONDS`, the value `_check_otp_cooldown` enforces, so the timer and the 429 cannot drift apart.
- Rejected: a hard-coded "Providus" in the app (needs a release to change) and a new field name (the ledger asked for `bank_name`).
- Cost: `bank_name` is no longer a signal that an account exists; the guide tells the app to use `status` and `account_number`.

## What's involved
- Changed: `app/api/v1/endpoints/anchor_account.py`, `app/core/config.py`, `tests/api/test_anchor_account_endpoints.py`.
- New: `scripts/capture_ui_account_bank_fields.py`, `docs/captures/ui-account-bank-fields/`.

## Verification
- Local: ruff on touched files; `tests/api/test_anchor_account_endpoints.py` and `tests/api/test_anchor_activate.py` pass (89).
- Live: the capture script against the real app (local uvicorn, scratch Postgres and Redis, fake providers): no row, phone-reverify row, phone start, cooldown 429, active row.
- Not live: the flag-off body (test only); the real partner name on staging and production.

## Operate / roll back
Set `ANCHOR_PARTNER_BANK_NAME` in the environment to change the displayed name; unset means `Providus Bank`. Revert the PR to remove both fields.

## Follow-ups
- Confirm the partner name wording with Adebayo before production.
