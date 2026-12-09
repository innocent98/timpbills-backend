# Bank `logo_url` (served from our own files)

**What shipped:** banks carry a `logo_url` pointing at logo files the API serves itself, so logos change with a backend deploy and no app release. Branch `feature/bank-logo-url` (PR to `develop`). No migration. Decided by Adebayo in the redesign session ("Backend logo_url field"); built as the lead asked.

## Why

The redesign shows bank logos in the bank picker, the confirm screen and transaction history. Until now the API sent only `code` and `name`, so the app could either ship logos inside the binary (a new release for every change) or show initials only.

## How

- **Storage: files in the repo, named by NIP code.** `app/static/bank_logos/120001.png` (or `.svg`). The file name IS the map: there is no table or JSON to keep in step, and no migration. Files are reviewed in git and ship in the image.
  - Names must be digits (Anchor's 292 bank codes are all 5 or 6 digits) plus `.png` or `.svg`; anything else in the folder (the README) is ignored. PNG wins when both exist.
  - Rejected: Cloudinary. It is used for avatars, but would need upload credentials and a code-to-file map in code or the database. The repo folder is simpler, needs no secrets, and logos change rarely.
- **Registry** `app/services/bank_logos.py`: reads the folder once per process (a deploy restarts it). Each logo's URL carries `?v=` plus the first 10 hex characters of its sha256, so a replaced image gets a new URL and no cache serves the old one.
- **URLs are absolute** and built at read time from the request's own base URL. Nginx proxies `/` to the app with `X-Forwarded-Proto`, and the trusted-proxy worker applies it, so this is the public API origin. **No URL is stored on any row.**
- **File route** `GET /static/bank-logos/{filename}` (`app/api/v1/endpoints/bank_logos.py`, mounted at the root in `app/main.py`, outside `/api/v1`):
  - public, like any image;
  - serves **only file names the registry loaded**, so the request path never touches the filesystem (no traversal);
  - headers: `Cache-Control: public, max-age=86400`, `X-Content-Type-Options: nosniff`, and `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; sandbox`. SVG is a document type; the CSP stops a crafted SVG from running script on the API origin if it is opened directly.
- **Where the field appears:**
  - `GET /transfers/banks`: `logo_url` on every entry;
  - `POST /transfers/bank/resolve`: `logo_url` on the bank route;
  - `GET /transactions` and `GET /transactions/{reference}`: `meta.bank_logo_url`, only when the row's meta has a `bank_code`.

## Adding or changing a logo

1. Get the file from design or Adebayo. **Do not download logos from websites**; we only use artwork we may use.
2. Requirements: **square**, **transparent or white background**, **PNG at least 96x96** (192x192 or 256x256 is better), or SVG. Keep it small (under about 50 KB).
3. Name it by the bank's NIP code exactly as `GET /transfers/banks` returns it, for example `120001.png` for 9 Payment Service Bank. No bank names, no spaces.
4. Put it in `app/static/bank_logos/`, open a PR to `develop`, merge, and deploy. Staging deploys on merge to `develop`; production on the release.
5. Check: `GET /transfers/banks` now shows a URL for that code, and the URL opens the image.

To remove a logo, delete the file and deploy: that bank goes back to `null`.

## What's involved

| File | Change |
|---|---|
| `app/services/bank_logos.py` | registry, `bank_logo_url`, `with_bank_logo` |
| `app/api/v1/endpoints/bank_logos.py`, `app/main.py` | logo file route |
| `app/static/bank_logos/README.md` | how to add a file (the folder ships with no logos) |
| `app/schemas/bank_transfers.py` | `logo_url` on `BankOut` and `BankRouteResponse` |
| `app/api/v1/endpoints/transfers.py`, `transactions.py` | fill the field at read time |
| `tests/services/test_bank_logos.py`, `tests/api/test_bank_logo_url.py` | new; `tests/api/test_bank_resolve.py` shape updated |
| `scripts/capture_bank_logo_url.py`, `docs/captures/bank-logo-url/`, `docs/fe-integration-guide-bank-logo-url.md` | captures and the FE guide |

## Verification

- TDD. Locally: ruff, and the touched test files (logo registry, logo API, bank resolve, transactions list and events: 41 passed). Full suite on CI.
- Live, local: 7 captures against uvicorn on a scratch Postgres and Redis, with a generated grey placeholder PNG (not bank artwork) written for `000023` for the run and deleted afterwards. They cover the bank list, resolve with and without a logo, transactions list and detail, the file with its headers, and the unknown-file 404. Containers removed.

## Operate / roll back

- Nothing to configure. Revert the PR to roll back: the fields disappear and the app falls back to initials (it already handles `null`).

## Follow-ups

- Add `logo_url` to frequent banks (#115) and to transfer recents and favourites (#109) once they merge (same helper, read time).
- Logo files from design.
- Check the URL host on the first staging response (expected `https://` plus the API host).
