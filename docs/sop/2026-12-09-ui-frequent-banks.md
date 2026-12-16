# SOP: Frequently used banks (UI redesign gap 3)

> Status: PR `feature/ui-frequent-banks` to `develop`. One read-only route, no migration, no change to any money path. FE guide: `docs/fe-integration-guide-ui-frequent-banks.md` (captures in `docs/captures/ui-frequent-banks/`).

## What shipped
`GET /transfers/banks/frequent?limit=5` returns `{ "banks": [ { "code", "name" } ] }`: the caller's own most used banks, for the top of Select bank.

## Why
The Select bank screen has a "Frequently used" strip; the app could only compute it on the phone from a first page of history.

## How
- **Own data only.** `app/services/frequent_banks_service.py` reads the caller's last 200 `bank_transfer` transactions that are pending, processing or success, counts `meta.bank_code` and ranks by count, ties to most recent. No cross-user popularity, no heuristics, no seeded defaults (see the "no popular without data" rule): a user with no history gets an empty list.
- **Names from the live bank list.** The route already fetches `BankTransferLookupService.banks()` for the gate; names are taken from it and a code missing from it is dropped, so every row is selectable and a bank renamed at Anchor shows its current name.
- **Separate route, not `?include=frequent`.** `GET /transfers/banks` returns a bare JSON array, so adding a key would break the existing clients. Rejected for that reason.
- Same gate (`_bank_lookup_gate`), auth dependency and 30/minute limit as the bank list. No counts or account data in the response.

## What's involved
- New: `app/services/frequent_banks_service.py`, `scripts/capture_ui_frequent_banks.py`, `docs/captures/ui-frequent-banks/`.
- Changed: `app/api/v1/endpoints/transfers.py` (route added before `/bank/resolve`).
- Tests: `tests/api/test_frequent_banks.py` (10).

## Verification
- Local: ruff on touched files; `tests/api/test_frequent_banks.py` and `tests/api/test_bank_resolve.py` pass (19).
- Live: capture script against the real app (fake Anchor, scratch Postgres and Redis): 401, empty, ranked with a failed and an unknown code, `limit`, 422, 503 switch off.
- Not live: tie order, in-flight counting and cross-user isolation (tests only); the 292-bank real list.

## Operate / roll back
Nothing to deploy beyond the code. Revert to remove the route.

## Follow-ups
- Gap 4 (bank or NIP health) is not built on purpose: the ledger says only if it is a real measure, and there is no per-bank success measure to back a percentage. The backend could expose per-bank `up/degraded/down` from Anchor transfer outcomes later; needs a product decision.

## Update: `logo_url` (2026-12-09)

Each row now also carries `logo_url`, the same value `GET /transfers/banks` gives for that code (our hosted file, or `null`), computed at read time with `bank_logo_url` from `app/services/bank_logos.py` (#119). Test `test_logo_url_from_our_files_or_null`; captures re-run after the logo files landed (#120): GTBank and Access rows now show real URLs. See `docs/sop/2026-12-09-bank-logo-url.md`.
