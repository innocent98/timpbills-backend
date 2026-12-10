# Plan: scan to pay (backend) — 2026-12-10

Owner ask (Adebayo, 2026-12-10): "we should build the backend" for Home's Scan button.
App side: the redesign branch `feature/ui-redesign` hides Scan behind the `scanToPay` flag
(off). This plan covers the backend only. Branch `feature/scan-to-pay`, one PR to `develop`.

## Goal

A Timpbills user shows a QR code; another Timpbills user scans it, sees who they are paying,
and pays through the **existing** Timpbills to Timpbills send (`POST /transfers/p2p`). No new
money path: scan only produces the same `recipient_ref` a phone or account number lookup gives.

```
Payee app                     Backend                              Payer app
GET /transfers/scan/my-code ─► issue static code ─► QR text
POST /transfers/scan/request-code {amount} ─► issue request code (15 min) ─► QR text
                                   ◄── POST /transfers/scan/resolve {code}
                                   ──► {recipient_ref, name, amount?, kind}
                                   ◄── POST /transfers/p2p {recipient_ref, amount}  (unchanged:
                                       PIN token, idempotency key, tier limits, AML gates)
```

## 1. Code format and signing

A scan code is opaque, authenticated and short:

```
code     = base64url_nopad( version_byte || AES-SIV(key_v, plaintext, ad=[b"timpbills-scan", version_byte]) )
qr_text  = MARKETING_BASE_URL + "/pay/" + code          e.g. https://timpbills.com/pay/AbC...
```

- **AES-SIV** (RFC 5297, `cryptography`'s `AESSIV`) is an authenticated cipher: any changed
  byte fails to open (tamper proof, like an HMAC), and the payee's user id inside is not
  readable (the same "ids never leave the server" rule as `recipient_ref`, phase 5 R5). It is
  deterministic, so a person's static code never changes, which is what a printed or saved
  QR needs. Request codes carry a random nonce, so two of them never look alike.
- **Key**: HKDF SHA-256 over `SECRET_KEY` with the label `timpbills/scan-to-pay/v1`, 64 bytes.
  No new secret to provision. The version byte names the key, so a dedicated key can come
  later as v2 while v1 codes keep working (S8).
- **Plaintext** (v1): kind (1 byte: `S` static, `R` request), payee user id (16 bytes), epoch
  (1 byte, always 0 today, reserved for "reset my code", S3). A request code adds the amount in
  kobo (8 bytes), expiry as unix seconds (4 bytes) and a nonce (4 bytes).
- **Size**: a static code is 47 characters, a request code 68; the QR text stays under 100
  characters, a small and easy QR.
- **Expiry**: static codes do not expire. Request codes expire after 15 minutes; the expiry
  sits inside the sealed part, so it cannot be stretched.
- **Versioning**: an unknown version byte is an invalid code. Kinds are a byte, so merchant
  codes (S1) are a new kind, not a new format.
- `resolve` accepts the bare code or the full `qr_text` (it takes the last path segment), so
  a phone camera link and the in-app scanner both work.

## 2. Static "my code" versus a request with an amount

| | Static (`GET /transfers/scan/my-code`) | Request (`POST /transfers/scan/request-code`) |
|---|---|---|
| Amount | none: the payer types it | fixed: the payer sees it prefilled and locked |
| Expiry | never | 15 minutes |
| Stored | nothing (stateless) | nothing (stateless) |
| Use | pin it, print it, show it | "pay me ₦5,000 now" at a till or between friends |
| Single use | no | no: anyone who scans it within 15 minutes may pay it (S4) |

Both need the caller to be able to receive: on Anchor with an active account (the existing
`ensure_ready`). A restricted user can still make a code (restricted users still receive).

Request amount: ₦50 to ₦5,000,000 (the existing send minimum and the money request cap N12).
The amount is a prefill for the payer's app; the send itself checks the payer's limits.

## 3. Person versus merchant

Merchants do not exist yet. v1 is **person to person only**: every code resolves to a
Timpbills user and pays through `POST /transfers/p2p`. A merchant kind, merchant names,
settlement and fees are a later decision (S1). The kind byte leaves room.

## 4. Resolve

`POST /transfers/scan/resolve {code}` (POST so the code never sits in a URL or access log):

1. Gates: the router's supported app and Anchor rollout, full auth gates, and the caller's
   own `ensure_ready` (same as lookup).
2. Throttle: the **same** lookup budget as phone or account lookup (20 a minute, 100 a day,
   refused while the lookup miss lock is on). One budget for "find a person".
3. Open the code. Bad base64, wrong length, unknown version, failed tag: 400
   `SCAN_CODE_INVALID`. A request code past its expiry: 400 `SCAN_CODE_EXPIRED`.
4. The caller's own code: 422 `CANNOT_SEND_TO_SELF` (the existing code and copy).
5. Re-validate the payee with the existing reachability rule (`resolve_by_id`): active, not
   deleted or anonymised, on Anchor, account active, not suspended or closed, inside the
   rollout. Anything else is the existing byte-identical 404 `RECIPIENT_NOT_FOUND`. It does not
   feed the miss lock (changed after the Opus review: a sealed code cannot enumerate anyone,
   and a stale sticker scanned ten times would otherwise lock the payer out for an hour). A restricted payee still resolves (restricted users still receive).
6. Return `recipient_ref` (the phase 5 signed token, 10 minutes, bound to the payer), the
   payee's BVN name (N4: no phone, account number or id), `kind`, `amount` (null for static)
   and `code_expires_at` (null for static).

## 5. Abuse controls

| Risk | Control |
|---|---|
| Forged or tampered code | AES-SIV tag: 400 `SCAN_CODE_INVALID`; the payee cannot be guessed |
| Enumerating accounts through resolve | impossible to mint a valid code for someone else; resolve also spends the lookup budget |
| Stretched expiry or changed amount | both are inside the sealed part |
| Old request code | 15 minute expiry, 400 `SCAN_CODE_EXPIRED` |
| Scanning your own code | 422 `CANNOT_SEND_TO_SELF` |
| Payee suspended, closed, deleted, off Anchor, outside rollout | neutral 404, same body as lookup |
| Payee restricted | resolves and receives (AML 5a: restricted still receives) |
| Payer restricted | resolve works like lookup; the send is refused 423 `ACCOUNT_RESTRICTED` |
| Payer suspended or closed | cannot sign in or use a token (403) |
| Code flood | slowapi 30 a minute per user on each endpoint; codes are stateless, nothing is stored |
| A sticker over someone's code | out of scope for person to person; the payer always sees the BVN name before paying |
| Codes in logs | logs carry the outcome and the payer id only, never the code or the payee |

## 6. Tier limits and AML

Nothing new: the send is `POST /transfers/p2p`, so every existing rule applies unchanged:
PIN token (one per 5 minute window), idempotency key, per transaction and daily limits per
tier (2026-12-09: tiers 0 and 1 ₦50k, tier 2 ₦200k, tier 3 ₦5m a day), the shared daily total,
spend lock, restricted 423, suspended 403, the one in flight rule, and AML transaction
monitoring of `p2p_sent` rows. A request code may show an amount above the payer's limit; the
send then returns the existing `TRANSFER_LIMIT_EXCEEDED` with the remaining amount.

## 7. Decisions for Adebayo (defaults chosen; all are no regret)

| # | Decision | Default | Why no regret |
|---|---|---|---|
| S1 | Merchants | Person to person only | Kind byte leaves room for a merchant kind |
| S2 | What the QR holds | `https://timpbills.com/pay/<code>` | Resolve reads the last segment, so the base can change; a phone camera opens the site until marketing adds `/pay` and the app link |
| S3 | Static code | Never expires; no "reset my code" in v1 | An epoch byte (always 0) is reserved; a reset can come later without breaking codes |
| S4 | Request code | 15 minutes, ₦50 to ₦5m, not single use, amount prefilled and locked in the app, not enforced by the server | The payer may send any amount to anyone anyway; single use would need a stored row and a send hook, addable later |
| S5 | Note in the QR | No note | Keeps the QR small; the payer can still add a note when sending |
| S6 | Resolve throttle | Shares the lookup budget (20 a minute, 100 a day, and is refused while the miss lock is on); no resolve outcome adds a miss | Codes cannot enumerate anyone, so misses would only lock out honest payers |
| S7 | Own code | 422 `CANNOT_SEND_TO_SELF` | Existing code and copy |
| S8 | Key | Derived from `SECRET_KEY` (HKDF, own label); rotating `SECRET_KEY` voids printed codes | Version byte allows a dedicated key as v2 |
| S9 | What resolve shows | BVN name only (N4) | Same as lookup |
| S10 | Mark scan payments on the transaction | No tag in v1 | Additive later through a ref claim |
| S11 | Backend switch | None; the app's `scanToPay` flag is the gate, plus the Anchor rollout | A setting can be added later |

Because every default is no regret, the build starts straight away; any change Adebayo asks
for lands as a follow up.

## 8. Build (one PR to `develop`)

1. `app/services/scan_code.py`: seal and open (pure, no DB). Unit tests: round trip, every
   byte flipped, truncation, wrong version, wrong key, expiry, deterministic static code.
2. `app/services/scan_to_pay_service.py`: `my_code`, `request_code`, `resolve` on top of
   `P2PRecipientService` (throttles, misses, reachability, `issue_ref`).
3. Schemas in `app/schemas/scan_to_pay.py`; errors `SCAN_CODE_INVALID`, `SCAN_CODE_EXPIRED`
   mapped in `p2p_errors.http_error`.
4. Routes on the transfers router: `GET /transfers/scan/my-code`,
   `POST /transfers/scan/request-code`, `POST /transfers/scan/resolve`.
5. API tests, including resolve then `POST /transfers/p2p` with the returned ref.
6. Opus review of the codec and the resolve to send path.
7. SOP `docs/sop/2026-12-10-scan-to-pay.md`; FE guide `docs/fe-integration-guide-scan-to-pay.md`
   with live captures against the local app, then staging after merge.

Out of scope: the app (the UI redesign session wires it), merchants, the `/pay` web page and
app link paths on the marketing site.
