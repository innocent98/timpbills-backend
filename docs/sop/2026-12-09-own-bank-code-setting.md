# Own bank code from settings (`ANCHOR_OWN_BANK_CODE`)

**What shipped:** the bank our own Anchor accounts live at is now a required setting, not a Providus constant. Branch `fix/own-bank-code-setting` (PR to `develop`). No migration.

## Why

Two money checks assumed every Timpbills account is at Providus (`PROVIDUS_CODE = "000023"`):

| Check | Where | What it does |
|---|---|---|
| Free route | `BankTransferLookupService.resolve` | a typed number at our bank that is a Timpbills account goes the free P2P route; our own number is refused (`SELF_TRANSFER`) |
| NIP guard | `AnchorBankTransferService._guard_destination` | defence in depth: a Timpbills account is never sent over NIP (fee, external transfer) |

Anchor's sandbox (staging) issues Providus accounts, but **live Anchor issues 9PSB** (Adebayo, 2026-12-09). In production a Timpbills number typed under 9PSB would have gone out over NIP with a fee (or been rejected by Anchor), and slipped past the guard.

## How

- **`ANCHOR_OWN_BANK_CODE: str | None = None`** in `app/core/config.py`. No code default, because the environments differ.
  - Validator `_require_own_bank_code`: **refuses to boot wherever the real Anchor client would run**: any `ENVIRONMENT` outside dev/test, and also a dev env with `ANCHOR_API_KEY` set and fakes not forced. So a production container that forgets `ENVIRONMENT` (it defaults to `development`) still cannot boot on the dev fallback. It refuses a value that is not six ASCII digits in any environment.
  - Only while the fake Anchor client runs does `own_bank_code()` fall back to the fake's Providus code, so local runs and tests behave as before.
- **`app/services/own_bank.py`**: `own_bank_code()` and `find_own_account(db, bank_code, account_number)`. It returns our row for that number **at that bank**, any status:
  - a row with a stored `bank_code` (written from Anchor's account-number response when the account opened) matches **only that code**, whatever the setting says;
  - a row with no stored code is taken to be at the configured bank.
- **Resolve** (`BankTransferLookupService.resolve`): a row found → our own row is `SELF_TRANSFER`; a reachable recipient gets the free route; **ours but unreachable** (frozen, pending, closed, outside the rollout) gets the neutral `BankAccountNotFound`, never a paid name enquiry. No row → name enquiry and NIP, as before.
- **NIP guard** (`_guard_destination`): a row found → `SelfTransfer` for our own, otherwise `BeneficiaryExpired`, **whatever the row's status**. Before, the guard only blocked reachable accounts, so a frozen or out-of-rollout Timpbills account could get a paid NIP send (pre-existing, found in review).

**Why bank aware.** Matching on the number alone, once the bank check passed, let the same ten digits at another bank resolve to our user: with a wrong setting (say staging's `000023` copied to production), someone typing a real Providus account would have paid one of our 9PSB users for free instead. The stored code comes from Anchor for that exact account, so a typo or a future partner change cannot misroute issued accounts in either direction. Older rows with no stored code depend on the setting alone.

**Rejected:** keeping a Providus default (wrong in production); a boolean "is our bank" check followed by a number-only lookup (the misroute above).

## Env values

| Environment | Value | Bank |
|---|---|---|
| staging | `000023` | PROVIDUS BANK (Anchor sandbox) |
| production | `120001` | 9 Payment Service Bank (live Anchor) |
| dev / test | unset is fine | falls back to the fake's `000023` |

**Source of the codes:** Anchor's own bank list, `GET /api/v1/banks` (`nipCode`), as captured through staging's `GET /transfers/banks` on 2026-12-08: `docs/fe-integration-captures/anchor-phase6-staging/02-banks.json` holds `{"code": "120001", "name": "9 Payment Service Bank"}` and `{"code": "000023", "name": "PROVIDUS BANK"}`. That list came from Anchor's **sandbox**. NIP codes are NIBSS-assigned and the same across environments, but the live list was not captured. Anchor's public docs name the bank "9 Payment Service Bank" (`docs.getanchor.co/docs/reserved-accounts.md`) and give no code. The lead adds both values to the encrypted env files in a separate PR that must merge **before** this one, or staging and production refuse to boot.

## Legacy Paystack DVA

Not changed. A legacy Paystack DVA number was never at Providus, so neither check ever covered it: typed under its own bank it gets a name enquiry and a NIP send, and a credit that lands on a deactivated DVA is forwarded to the user's Anchor account (L11, `scripts/deactivate_paystack_dvas.py`). This PR keeps that exactly.

## What's involved

| File | Change |
|---|---|
| `app/core/config.py` | setting + `_require_own_bank_code` validator |
| `app/services/own_bank.py` | new helper |
| `app/services/bank_transfer_lookup_service.py` | `PROVIDUS_CODE` removed; resolve uses `is_own_bank_account` |
| `app/services/anchor_bank_transfer_service.py` | guard uses `is_own_bank_account` |
| `tests/core/test_config_*.py` | `ANCHOR_OWN_BANK_CODE` placeholder (`999999`, not a real bank) in each `_BASE` |
| `tests/core/test_config_own_bank_code.py`, `tests/services/test_own_bank.py` | new |
| `tests/services/test_bank_transfer_lookup_service.py`, `tests/services/test_anchor_money_service_bank.py` | configured code, stored-code drift, same digits at another bank |

## Verification

TDD. Locally: ruff on `app` and `tests`, and the touched test files (config tests, own bank, lookup service, bank send service, bank resolve API, P2P recipient service: 186 passed). Full suite on CI.

Fresh-context Opus adversarial review of the money path, plus the automated commit security review. Fixed: HIGH, the NIP guard let unreachable Timpbills accounts through. MEDIUM, a number-only match after the bank check could credit the wrong user, and an omitted `ENVIRONMENT` could boot production on the dev fallback. LOW, non-ASCII digits passed the validator. Each fix has a test that fails without it.

## Operate / roll back

- Deploy order: env values first, then this PR. A missing value stops the API and workers at boot with `ANCHOR_OWN_BANK_CODE required ...`; that is deliberate.
- Roll back by reverting the PR. The setting can stay in the env files, it is ignored by older code.

## Follow-ups

- **#109 (recents and favourites)** imports `PROVIDUS_CODE` for the account-deletion purge of bank favourites (`app/workers/tasks/account_tasks.py`). After this merges, #109 must switch to `own_bank_code()` plus the row's stored `bank_code`, or it will fail to import.
- Capture the live `GET /api/v1/banks` once production Anchor keys are in use, and confirm `120001`. Also confirm that live Anchor's account-number response gives 9PSB's code in the same `nipCode` form (proved for Providus in the sandbox only); if not, the stored-code rule never matches live rows and only the setting protects them.
- `anchor_accounts.account_number` has no index and no unique `(bank_code, account_number)`. Every bank resolve and NIP send now runs this lookup (scan; fine at today's size). Add the index and constraint in a migration PR (left out here: no migration in this fix).
