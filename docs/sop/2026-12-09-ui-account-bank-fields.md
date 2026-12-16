# SOP: Account bank intro fields (UI redesign gaps 11 and 12)

> Status: PR `feature/ui-account-bank-fields` to `develop`. Two additive response fields on existing routes, one new setting, no migration, no change to any money path. FE guide: `docs/fe-integration-guide-ui-account-bank-fields.md` (captures in `docs/captures/ui-account-bank-fields/`).

## What shipped
| Change | Purpose |
|---|---|
| `GET /account/bank`: `bank_name` falls back to `ANCHOR_PARTNER_BANK_NAME` while the account has no bank name; null when the setting is unset | the "Get account" intro ticket can name the partner bank before the account exists (gap 11) |
| `POST /account/bank/phone/start`: response adds `resend_available_in` (seconds) | the resend timer follows the server cooldown instead of a local 60 (gap 12) |
| `ANCHOR_PARTNER_BANK_NAME` setting (default unset, `None`) | the displayed partner name, set per environment: sandbox issues Providus, live Anchor issues 9PSB |

## Why
The redesign's intro ticket and code step had no server data for either, so they used a hidden field and a local timer.

## How
- Pure presentation: `_body` returns `row.bank_name or settings.ANCHOR_PARTNER_BANK_NAME`; the feature-off body (`{"enabled": false}`) is untouched, as is every status and money rule.
- `resend_available_in` is `settings.OTP_RESEND_COOLDOWN_SECONDS`, the value `_check_otp_cooldown` enforces, so the timer and the 429 cannot drift apart.
- **No code default** (Adebayo, 2026-12-09): Anchor's sandbox issues Providus accounts and live Anchor issues 9PSB, so any default would be wrong in one environment. Unset keeps `bank_name` null before the account exists, which the app already hides. A test pins the default to `None`.
- Rejected: a hard-coded name in the app or in code (wrong in one environment, needs a release to change) and a new field name (the ledger asked for `bank_name`).
- Cost: `bank_name` is no longer a signal that an account exists; the guide tells the app to use `status` and `account_number`.

## What's involved
- Changed: `app/api/v1/endpoints/anchor_account.py`, `app/core/config.py`, `tests/api/test_anchor_account_endpoints.py`.
- New: `scripts/capture_ui_account_bank_fields.py`, `docs/captures/ui-account-bank-fields/`.

## Verification
- Local: ruff on touched files; `tests/api/test_anchor_account_endpoints.py` passes (64) and `tests/api/test_anchor_activate.py`.
- Live: the capture script against the real app (local uvicorn, scratch Postgres and Redis, fake providers) in two server runs: setting unset (null), then set to the staging value: no row, phone-reverify row, phone start, cooldown 429, active row.
- Not live: the flag-off body (test only); the real values on staging and production.

## Operate / roll back
Set `ANCHOR_PARTNER_BANK_NAME` per environment: staging `Providus Bank`, production `9PSB` (wording confirmed by Adebayo 2026-12-09; added to the encrypted env files by PR #116). Unset means `bank_name` stays null before the account exists. Revert the PR to remove both fields.

## Follow-ups
- Env values ship in PR #116 (staging `Providus Bank`, production `9PSB`); merge it with or before this PR.
