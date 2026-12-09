# Bank logos

One file per bank, named by the bank's NIP code as `GET /transfers/banks` returns it:

- `120001.png` (9 Payment Service Bank), `000014.png` (Access Bank), and so on.
- **PNG preferred**: square, at least 96x96 (192x192 or 256x256 is better), with a transparent or white background. SVG (`120001.svg`) is accepted; when both exist the PNG wins.
- The file name must be the code and nothing else: no spaces, no bank names. Other names are ignored.
- Use only logo files we are allowed to use (supplied by design or Adebayo). Do not download them from websites.

Adding or replacing a file is a commit and a deploy. The API then returns a new `logo_url` (with a new `?v=` content hash) for that bank. A bank with no file gets `logo_url: null`, and the app shows initials.

See `docs/sop/2026-12-09-bank-logo-url.md`.
