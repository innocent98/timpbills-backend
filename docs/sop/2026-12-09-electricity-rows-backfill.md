# SOP: backfill old electricity rows, and the `poetry.lock` decision (2026-12-09)

> Status: PR open to `develop` (branch `chore/backfill-electricity-rows`), not merged. The script has **not been run against staging or production**: a write there needs Adebayo's yes.

## What shipped
- `scripts/backfill_electricity_rows.py` (+ `app/services/electricity_backfill.py`): fixes old successful electricity rows so the app's receipt page can show the token and units.
- A recorded decision on tracking `poetry.lock`: **not adopted yet**, with the prerequisites below.

## Why
The app's electricity status/receipt page reads exactly two keys: `meta.token` and `meta.units` (`electricity_status_page.dart`; the headline reads `service_id`, which every row has). Old rows miss them in two ways, both from before 2026-11-30:
1. The token was stored verbatim as `"Token : <digits>"` (label never stripped).
2. A purchase that came back pending and was finalised by the webhook, requery or reconcile path never wrote `token` / `units` at all.

Staging today (read-only SQL): 14 successful electricity rows; 2 hold a `"Token : "` label; 8 have no token; 7 have no units. `customer_name` is missing on 13 but the page does not read it and it cannot be recovered (it came from a 5-minute cache).

## How
- **Offline fix (default):** strip the label from an existing token. First write wins, so a non-empty token or units value is never replaced.
- **`--requery` (opt-in):** for rows still missing a token or units, ask VTPass for the transaction by request id (`tx.reference`) and take the values only if the answer says `delivered`. This is the only source: webhook payloads are stored scrubbed (tokens removed), so there is nothing offline to read.
- Only `success` electricity rows are touched. Each row is re-read under a row lock before writing. A clean row is never touched and never requeried, so a second run does nothing.
- **Dry run by default.** `--apply` writes; `--dry-run` is accepted as an explicit no-op. `--limit N` caps requeries per run. Output is counts only, never a token, reference or id.
- Rejected: requerying every row (wasteful and hits the provider for no gain), and reading tokens out of `webhook_events.raw` (scrubbed, so it never holds one).

## What's involved
`scripts/backfill_electricity_rows.py`, `app/services/electricity_backfill.py`, `tests/services/test_electricity_backfill.py`, `docs/checklist/master-build-checklist.md`.

## Verification
- 19 tests: pure planning (label stripping, first-write-wins, odd types), dry run changes nothing, apply then a second run is a no-op, only successful electricity rows touched, no requery without a provider or on a dry run, requery fills token and units, provider errors skip the row and continue, a non-delivered answer is ignored, `--limit` honoured. Existing `test_electricity_token_persist.py` still passes.
- **Not run against staging:** that needs a deployed build and a write approval. Predicted effect on staging from the read-only counts: 2 labels stripped offline; with `--requery`, up to 8 rows asked of VTPass (sandbox answers for old request ids are not guaranteed, so some may stay missing and are reported as `still_missing`).

## Operate / roll back
1. Dry run: `poetry run python scripts/backfill_electricity_rows.py` (inside the api container). Read the counts.
2. Strip labels: `... --apply`. Then, if wanted: `... --apply --requery --limit 50`, repeating until `still_missing` stops falling.
3. No rollback needed (it only adds or cleans two keys); the removed `"Token : "` label is cosmetic and the digits are unchanged.
4. Production: run only with Adebayo's yes; the requery uses production VTPass credentials (a read).

## `poetry.lock` decision
Today `poetry.lock` is gitignored, so CI and the Docker build re-resolve to the newest versions in range on every run. Tracking it would make builds reproducible and let Trivy scan exactly what ships. **Not adopted in this PR** because it cannot be done safely yet:
- **CI and Docker use different Poetry versions.** CI installs Poetry 1.8.4 (`.github/workflows/ci.yml`), Docker pins 2.2.1 (`Dockerfile`), and developers run 2.2.1. A lock written by 2.x is not reliably readable by 1.8.4, so committing one would risk breaking CI.
- A committed lock goes stale the moment any PR edits `pyproject.toml` (several are open: the PyJWT swap touches it), which turns into red CI and merge conflicts.
- It would freeze production on today's resolved set, a behaviour change that deserves its own verification.

**Proposal, in order:** (1) merge the open PRs; (2) bump CI to Poetry 2.2.1 to match Docker; (3) generate the lock with that version, commit it, add `poetry check --lock` to CI so drift fails fast; (4) drop `poetry.lock` from `.gitignore`. Until then dependency security fixes keep flowing through constraint bumps, as in the deps security SOP.

## Follow-ups
- Run the backfill on staging once approved, then production.
- The lock adoption steps above.
