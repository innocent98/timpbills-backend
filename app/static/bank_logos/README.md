# Bank logos

One file per bank, named by the bank's NIP code as `GET /transfers/banks` returns it:

- `120001.png` (9 Payment Service Bank), `000014.png` (Access Bank), and so on.
- **PNG preferred**: square, at least 96x96 (the shipped files are 256x256), with a transparent or white background. SVG (`120001.svg`) is accepted; when both exist the PNG wins.
- The file name must be the code and nothing else: no spaces, no bank names. Other names are ignored.
- Sources allowed (Adebayo, 2026-12-09): the bank's **own website**, **Wikimedia** (upload.wikimedia.org / commons.wikimedia.org), or files from design or Adebayo. Also (approved by Adebayo 2026-12-14): **established open source Nigerian logo sets on GitHub that state a licence**, with the licence noted in `SOURCES.md`. Nothing else.
- Treat a downloaded file as untrusted: re-encode it with Pillow (verify, RGBA, square, 256x256, fresh PNG with no metadata) and commit only the re-encoded file.
- Add a row to `SOURCES.md` for every file (code, bank, source URL, date). A test fails if a file has no row.

The logos are the banks' trademarks, used only to identify the bank.

Adding or replacing a file is a commit and a deploy. The API then returns a new `logo_url` (with a new `?v=` content hash) for that bank. A bank with no file gets `logo_url: null`, and the app shows initials.

See `docs/sop/2026-12-09-bank-logo-url.md`.
