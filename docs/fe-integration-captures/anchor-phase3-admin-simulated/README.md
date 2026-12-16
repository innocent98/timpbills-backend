# Admin drift API captures: SIMULATED (local test client), not staging-live

**Every file here is SIMULATED.** Staging has no admin account, and creating one needs Adebayo's explicit OK, which was not given. He asked for a simulated capture instead: "simulate the admin capture, I'm not sure we have stage admin account".

## Method
- Backend `develop` at `bae8f45`, run in-process through its own test client (httpx `ASGITransport`, the `admin_ctx` and `login_admin` fixtures from `tests/api/conftest.py`).
- A throwaway in-memory test database and a fake Redis; nothing is kept. A fixture admin session (real `AdminSessionStore`, fake Redis) and the CSRF cookie/header pair the console sends.
- One seeded drift row whose numbers mirror staging test user 1's live row ([S-19]/[S-24] in `../anchor-phase3-staging/`): `open`, Anchor 70,000 kobo, mirror 20,000, diff 50,000, `passes: 11`, first seen 14:50:01 and last seen 15:45:08 UTC. The user and admin are fixtures with placeholder details (`placeholder.user1@example.test`, `placeholder.admin@example.test`).
- The capture script was a temporary test file, deleted after the run (not committed). Request and response bodies are verbatim, except 04, which is trimmed to `data.anchor` (said in its `note`). The CSRF header value is shown as `PLACEHOLDER_CSRF`.

## Known differences from staging
- **Timestamps.** The test database is SQLite, which drops the timezone, so `first_seen_at`, `last_seen_at` and `acknowledged_at` print with no offset here. On staging these are `DateTime(timezone=True)` Postgres columns serialised with `.isoformat()`, so expect a `+00:00` suffix (from code: `app/db/models/anchor_balance_drift.py:62-66`, `app/services/admin_service.py:591`, `:629`; **NOT verified live**). Parse both forms as UTC.
- In 04, `deposit_account_id`, `account_number` and `bank_name` are null only because the fixture account has none; a real active account has them.

## Index
| # | What |
|---|---|
| 01 | `GET /admin/anchor/drifts` with no admin session: 401 `ADMIN_AUTH_REQUIRED` |
| 02 | list, default filter `open`: one item, `anchor_available` `700.00`, `mirror` `200.00`, `diff` `500.00` (naira strings), `total`, `limit`, `offset` |
| 03 | `?status=bogus`: 400 `INVALID_FILTER` |
| 04 | `GET /admin/users/{id}`, `data.anchor` only: `wallet_provider: anchor`, `open_drift: "500.00"` |
| 05 | acknowledge with the session but no `X-CSRF-Token`: 403 `CSRF_FAILED` |
| 06 | acknowledge with `{"note": "ab"}`: 422 `VALIDATION_ERROR`, `string_too_short` |
| 07 | acknowledge an unknown id: 404 `DRIFT_NOT_FOUND` |
| 08 | acknowledge the open drift: 200, `status: acknowledged`, `acknowledged_by` (admin id), `acknowledged_at`, `note` |
| 09 | acknowledge it again: 409 `DRIFT_NOT_OPEN` |
| 10 | default list afterwards: empty |
| 11 | `?status=acknowledged`: the row, with its note |
