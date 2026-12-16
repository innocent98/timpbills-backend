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

1. Get the file from one of the allowed sources (Adebayo, 2026-12-09): the **bank's own website**, **Wikimedia** (upload.wikimedia.org / commons.wikimedia.org; for an SVG take Wikimedia's PNG rendering at an allowed width such as `500px`), or design / Adebayo. No other websites.
2. Requirements: **square**, **transparent or white background**, **PNG at least 96x96** (the shipped files are 256x256), or SVG. Keep it small (under about 50 KB; the test caps PNGs at 60 KB). Re-encode any downloaded file with Pillow (open, verify, RGBA, pad to a square, 256x256, fresh PNG, no metadata) and commit only that.
   - Add a row to `app/static/bank_logos/SOURCES.md` (code, bank, source URL, date). `tests/services/test_bank_logos.py` fails if a shipped file is not a 256x256 PNG or has no row.
3. Name it by the bank's NIP code exactly as `GET /transfers/banks` returns it, for example `120001.png` for 9 Payment Service Bank. No bank names, no spaces.
4. Put it in `app/static/bank_logos/`, open a PR to `develop`, merge, and deploy. Staging deploys on merge to `develop`; production on the release.
5. Check: `GET /transfers/banks` now shows a URL for that code, and the URL opens the image.

To remove a logo, delete the file and deploy: that bank goes back to `null`.

## What's involved

| File | Change |
|---|---|
| `app/services/bank_logos.py` | registry, `bank_logo_url`, `with_bank_logo` |
| `app/api/v1/endpoints/bank_logos.py`, `app/main.py` | logo file route |
| `app/static/bank_logos/README.md` | how to add a file; `SOURCES.md` and the logo files arrived in the follow-up below |
| `app/schemas/bank_transfers.py` | `logo_url` on `BankOut` and `BankRouteResponse` |
| `app/api/v1/endpoints/transfers.py`, `transactions.py` | fill the field at read time |
| `tests/services/test_bank_logos.py`, `tests/api/test_bank_logo_url.py` | new; `tests/api/test_bank_resolve.py` shape updated |
| `scripts/capture_bank_logo_url.py`, `docs/captures/bank-logo-url/`, `docs/fe-integration-guide-bank-logo-url.md` | captures and the FE guide |

## Verification

- TDD. Locally: ruff, and the touched test files (logo registry, logo API, bank resolve, transactions list and events: 41 passed). Full suite on CI.
- Live, local: 7 captures against uvicorn on a scratch Postgres and Redis, with a generated grey placeholder PNG (not bank artwork) written for `000023` for the run and deleted afterwards. They cover the bank list, resolve with and without a logo, transactions list and detail, the file with its headers, and the unknown-file 404. Containers removed.

## Operate / roll back

- Nothing to configure. Revert the PR to roll back: the fields disappear and the app falls back to initials (it already handles `null`).

## Logo files (branch `feature/bank-logo-files`, PR to `develop`, 2026-12-09)

**What shipped:** 38 logo files (27 banks and fintechs, plus 11 extra codes that reuse a parent bank's image) in `app/static/bank_logos/`, with `SOURCES.md` recording each file's source URL and date. 38 files, about 714 KB in all, largest 43 KB.

**Why:** the folder shipped empty, so every `logo_url` was `null`. Adebayo approved (2026-12-09) taking official logos from each bank's own website or Wikimedia only.

**Trademarks:** every logo is the bank's own trademark, used only to identify the bank in the app (bank picker, confirm screen, history). We do not alter the marks beyond resizing and padding to a square.

**How:**

- Codes come from Anchor's bank list (`docs/fe-integration-captures/anchor-phase6-staging/02-banks.json`).
- Wikimedia first: the logo in the bank's Wikipedia infobox (English Wikipedia files and Commons files, all served from upload.wikimedia.org). For SVGs, Wikimedia's own PNG thumbnail (`500px-...svg.png`), so we never rendered SVG ourselves.
- Bank websites where Wikimedia had none: Globus, SunTrust, VFD, Rubies, Paga, Carbon, PalmPay, 9PSB (site icon or logo image linked from the bank's homepage; Paga and Carbon serve theirs from their site builder's CDN, noted in `SOURCES.md`).
- Every download was untrusted data: saved to a scratch folder, never executed, opened with Pillow (`verify`; raster image formats only, the sources here were PNG, JPEG and ICO), converted to RGBA, transparent borders trimmed, padded 6% to a white square, resized to 256x256, written as a new PNG with no metadata. Each result was checked by eye for the right company and current mark.
- **One image for several codes:** a bank's wallet or legacy codes reuse its image: Access (`000005` Access/Diamond, `100013` Access Money, `100052` Yello & Beta), Zenith (`100018`, `100034`), Fidelity `100019`, FCMB `100031`, Sterling `100022`, Stanbic `100007`, Ecobank `100008`.
- **ProvidusUnity:** Providus Bank and Unity Bank merged into ProvidusUnity Bank (final sanction June 2026). Anchor still lists `000023` PROVIDUS BANK and `000011` UNITY BANK; both get the ProvidusUnity logo, the current mark for both. Delete `000011.png` and `000023.png` if that is unwanted.
- **Skipped** (initials in the app):
  - Not in Anchor's list, so there is no code to name a file by: ALAT, Moniepoint, FairMoney, Premium Trust, Optimus, Lotus, Parallex.
  - Union Bank `000018`: no logo on Wikimedia, and unionbankng.com refuses automated requests (403). Titan Trust `000025`: titantrustbank.com now redirects to Union Bank (the two merged), so it waits on the Union logo too.
- `scripts/capture_bank_logo_url.py` used to write a grey placeholder as `000023.png`; it now uses the shipped files (`090365` is the no-logo case) and never writes or deletes logo files.

**Verification:**

- Locally: `ruff check app tests`; `tests/services/test_bank_logos.py`, `tests/api/test_bank_logo_url.py`, `tests/api/test_bank_resolve.py` (25 passed). New test: every shipped file is a 256x256 PNG under 60 KB with a `SOURCES.md` row.
- Live, local: the capture script against uvicorn on a scratch Postgres and Redis (containers removed): `GET /transfers/banks` returns URLs for `000014`, `000013`, `000023`, `000004` and `null` for `090365`; `GET /static/bank-logos/000023.png?v=...` returns `200 image/png`, 10337 bytes. Captures refreshed in `docs/captures/bank-logo-url/`, FE guide updated.

**Roll back:** delete a file (and its `SOURCES.md` row) and deploy; that bank goes back to `null`.

## More logos (branch `feature/send-shortcuts`, 2026-12-14)

**What shipped:** 26 more files, 64 codes in all, including Union `000018`, Titan `000025`, Citi, Standard Chartered, RMB, the merchant banks, Moniepoint `090405`, the larger microfinance banks, HopePSB and the payment companies Anchor lists.

**Why:** Adebayo asked for OPay-like bank logos on the send screens (2026-12-14) and allowed established open source Nigerian logo sets with their licence noted, on top of bank sites and Wikimedia.

**How:** same handling as above (fresh folder, verified raster images only, re-encoded to 256x256 PNG). The sets used are `ichtrojan/nigerian-banks` and `wovenfinance/cdn`, both MIT. A set's licence gives no trademark right in the marks. `SOURCES.md` records the URL and source size for each file.

**`090405`:** the Anchor sandbox lists it as "ROLEZ MICROFINANCE BANK". Globus Bank's published bank list gives it to Moniepoint MFB, so it carries the Moniepoint mark. Check the name in the live list before launch.

**Skipped:** AB Microfinance Bank `090270` (SVG only). npfmicrofinancebank.com served gambling content on 2026-12-14, so nothing was taken from it.

**Verification:** `tests/services/test_bank_logos.py` (8 passed) and a contact sheet of the 26 files checked by eye.

## Follow-ups

- Frequent banks: done in #115. Recents and favourites (#109): add once it merges (same helper, read time).
- Higher-resolution sources for Wema (250x150 JPEG), Fidelity (200x50) and Access (127x169) would sharpen them; they read fine at avatar size.
- Check the URL host on the first staging response (expected `https://` plus the API host).
