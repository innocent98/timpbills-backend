# SOP: Account statements, CSV and PDF (UI redesign gap 7)

> Status: PR `feature/ui-statements` to `develop`. Two new read-only routes, no migration, no change to any money path. FE guide: `docs/fe-integration-guide-ui-statements.md` (captures in `docs/captures/ui-statements/`).

## What shipped
| Change | Purpose |
|---|---|
| `GET /statements` | Months the user can download (newest first, 12 at most; the running month is `ready: false`) |
| `GET /statements/download?from&to&format=csv\|pdf` | The signed-in user's own transactions for 1 to 366 Lagos days as a CSV or PDF file, generated on request, never stored |

## Why
The redesign has a Statements screen (list of months, download as PDF or CSV). Nothing existed: no statement endpoint, no PDF dependency, no file storage, and the email layer has no attachments.

## How
- **Synchronous, on the fly, bounded.** Rows are read in one query (index `ix_tx_user_created`) with a 366 day and 5000 row ceiling (`StatementService.MAX_DAYS`, `MAX_ROWS`; one extra row is fetched to detect "too large"). Beyond that the user gets a clear 422 and picks a shorter range. Rejected: an async job with S3 or email delivery. There is no object storage and no attachment mail, a stored file is a durable copy of a user's whole history to protect and expire, and a bounded synchronous build answers in well under a second at these sizes.
- **Hand-rolled PDF, no library.** `app/utils/simple_pdf.py` writes a plain monospaced multi-page A4 PDF (Courier, Latin-1, uncompressed streams) in about 80 lines. Rejected: ReportLab or WeasyPrint, which add a heavy dependency, fonts and an image CVE surface for a text table. The cost is the Latin-1 limit (Yoruba `ẹ`, `ọ` print as `?` in the PDF; the CSV is exact) and no logo. A header block (title, name, account, period, created time, column headings) repeats on every page.
- **Owner only, by construction.** Both routes take `user_id` from the token and only ever filter on it; there is no id in the request. Auth is `require_full_auth_gates`, like the rest of the money-adjacent reads.
- **Privacy: whitelist, not blacklist.** `_describe` builds the description from named meta keys only (`recipient_name`, `sender_name`, `account_name`, `bank_name`, `narration`, `plan_name`); account numbers, card data and provider references in `meta` are never printed. Control characters are stripped and lengths capped. The user's own Anchor account number appears once, in the PDF header, on their own statement.
- **CSV is spreadsheet safe.** A cell that would start with `=`, `+`, `-`, `@`, tab or CR gets a leading `'` (counterparties and narrations are other people's text). Credit and debit are separate columns; amounts are plain two-place strings.
- **Totals follow the spend summary rules.** Failed and refunded originals and `refund` credit rows are listed but excluded from the totals, same table as `app/services/spend_categories.py` semantics; pending and processing count. The PDF prints a one-line note saying so.
- **Rate limited.** 30/minute on the list and 10/hour on the download, keyed per user (`per_user_or_ip`): a download is the most expensive read the API has.
- **Response headers:** `Content-Disposition: attachment`, `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`.

## What's involved
- New: `app/api/v1/endpoints/statements.py` (registered in `app/api/v1/api.py`), `app/services/statement_service.py`, `app/utils/simple_pdf.py`, `scripts/capture_ui_statements.py`, `docs/captures/ui-statements/`.
- Tests: `tests/utils/test_simple_pdf.py`, `tests/api/test_statements.py`, `tests/api/statement_fixtures.py`.
- No migration, no setting, no flag, no new dependency.

## Verification
- Local: ruff on the touched files; the two new test files (24 tests) pass; no full suite (CI runs it).
- Live: `scripts/capture_ui_statements.py` ran the real app (local uvicorn, scratch Postgres and Redis, fake Anchor): list, CSV, PDF (file committed and read back with `pdftotext`), a month with hidden meta keys, the three 422 shapes plus the 5001-row ceiling, and a real 429 with `Retry-After`. Totals checked by hand against the seed.
- A fresh-context Opus review of the privacy side (owner scoping, what leaks into the file, injection, DoS bounds) ran before the PR; findings and fixes are in the PR description.
- Not live: another user's rows (tests only), multi-page header repeat (tests only), opening the file in a phone viewer.

## Operate / roll back
Nothing to deploy beyond the code. Revert the PR to remove the routes. If a download is slow or heavy in production, lower `MAX_ROWS` or `MAX_DAYS` in `statement_service.py`; the 10/hour limit is the decorator in `statements.py`.

## Follow-ups
- Unicode PDF (embed a font) so Yoruba names print; only if users ask, it adds a font file and size.
- Email the statement to the user's verified address (needs an attachment-capable email client).
- A branded layout (logo, account tier) once design supplies the PDF template.
- Async build for ranges beyond 5000 rows, only if users hit `STATEMENT_TOO_LARGE` often.
