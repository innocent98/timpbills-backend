# SOP: scan to pay (backend)

## What shipped
Three routes let Home's Scan button (app flag `scanToPay`) work. Each turns a QR code into the
phase 5 `recipient_ref`, so paying stays on the existing `POST /transfers/p2p`. There is **no new
money path**.
- `GET /api/v1/transfers/scan/my-code`: the caller's static code. It never expires and is the
  same every time.
- `POST /api/v1/transfers/scan/request-code` `{amount}`: a 15 minute code that asks for ₦50 to
  ₦5,000,000.
- `POST /api/v1/transfers/scan/resolve` `{code}`: returns the payee's BVN name, `kind`,
  `amount`, `code_expires_at` and a `recipient_ref` bound to the payer (10 minutes).

Branch `feature/scan-to-pay`, one PR to `develop`. Plan PR innocent98/timpbills-backend#138.
No migration, no new setting, no new secret.

## Why
On 2026-12-10 Adebayo said "we should build the backend" for scan to pay. The redesign app has a
Scan button hidden behind `scanToPay`, and it had no API to call.

## How
- **Codec** (`app/services/scan_code.py`, pure):
  `code = base64url(version || AES-SIV(key, plaintext, ad))`.
  - AES-SIV is authenticated and deterministic. A changed byte fails to open, the payee id inside
    cannot be read, and a static code is stable. Request codes carry a random nonce.
  - The key is HKDF SHA-256 over `SECRET_KEY` with the label `timpbills/scan-to-pay/v1`. It is
    separate from the JWT key and from the `recipient_ref` Fernet key.
  - The plaintext holds the kind (`S` or `R`), the user id, an epoch (always 0, reserved for a
    future reset), and for a request: kobo, unix expiry and nonce.
  - A static code is 47 characters, a request code 68.
  - Parsing is strict: a length bound, the base64url alphabet only, canonical spelling only,
    exact lengths, a known version, kind and epoch. The expiry is checked only after the tag
    verifies.
- **Service** (`app/services/scan_to_pay_service.py`), on top of `P2PRecipientService`:
  - Making a code needs `ensure_ready`, meaning the caller can receive. Restricted users can.
  - Resolve order: shared lookup throttle → open the code → self check → `resolve_by_id`
    (the lookup reachability rule) → `issue_ref`.
  - Redis errors fail closed with 503.
- **Errors** are mapped once, in `p2p_errors.http_error`:
  - `SCAN_CODE_INVALID` 400 and `SCAN_CODE_EXPIRED` 400;
  - `AMOUNT_TOO_HIGH` 422, for request codes only.
  - Self and too-low reuse `CANNOT_SEND_TO_SELF` and `AMOUNT_TOO_LOW`.
- **Routes** are on the transfers router (`app/api/v1/endpoints/transfers.py`, "Scan to pay"
  block), so they inherit the supported-app and Anchor rollout gates. Each has a slowapi
  backstop of 30 a minute.

Decisions S1 to S11, all no regret defaults (plan section 7). They were sent to the lead for
Adebayo, and the build started straight away. In short:
- person to person only;
- the QR text is `MARKETING_BASE_URL/pay/<code>`;
- no reset in v1;
- the request amount is advisory and the code is not single use;
- no note in the code;
- resolve shares the lookup budget;
- the key comes from `SECRET_KEY`;
- the name is the only identity shown;
- no scan tag on transactions;
- no backend switch.

Changed after the Opus review: a genuine code whose payee can no longer receive is **not** a
lookup miss. A sealed code cannot enumerate anyone, and counting it would lock out a payer who
rescans a stale sticker.

Rejected alternatives:
- an HMAC over the cleartext account number: it is readable and needs a separate encryption
  step to hide the id;
- the phase 5 JWT: too long for a small QR;
- a stored code table: it needs a migration and is not needed until codes can be reset.

## What's involved
| File | Change |
|---|---|
| `app/services/scan_code.py` | new: seal, open, `qr_text`, `extract_code` |
| `app/services/scan_to_pay_service.py` | new: `my_code`, `request_code`, `resolve` |
| `app/schemas/scan_to_pay.py` | new: request and response models |
| `app/services/p2p_errors.py` | three codes and messages, `ScanAmountTooHigh` |
| `app/api/v1/endpoints/transfers.py` | three routes |
| `tests/services/test_scan_code.py` | codec: round trip, every flipped bit, versions, keys, expiry, canonical form |
| `tests/api/test_scan_to_pay.py` | routes, including resolve then a real send through `POST /transfers/p2p` |
| `scripts/capture_scan_to_pay.py` | FE guide captures (local, FAKE Anchor) |
| `docs/fe-integration-guide-scan-to-pay.md`, `docs/fe-integration-captures/scan-to-pay/` | FE contract |

## Verification
- `ruff check app tests` is clean.
- Tests pass:
  - `tests/services/test_scan_code.py` and `tests/api/test_scan_to_pay.py`: 45 passed.
  - The neighbours that share `p2p_errors` (`test_p2p_lookup.py`, `test_p2p_send.py`,
    `test_money_requests.py`) pass with them: 143 in all. CI runs the rest.
- Opus security review of the codec and the resolve to pay path: no critical or important
  findings. Its minor points are handled: the miss change above, the host and amount notes in
  the FE guide, and the key and reset follow-ups below.
- Live capture against the local app: 21 calls, every status as expected, including a real
  ₦1,500 send to a resolved ref. Staging re-capture after merge (see the FE guide).

## Operate / roll back
- Nothing to provision. The app flag `scanToPay` hides the feature; the backend routes are
  harmless while unused.
- Roll back by reverting the PR. No data is stored, so nothing is left behind.
- **Rotating `SECRET_KEY` voids every printed and saved static code** (they then answer
  `SCAN_CODE_INVALID`). Plan a dedicated key (v2) first if that matters by then.

## Follow-ups
- Staging capture after merge, appended to the FE guide.
- Marketing: a `/pay/<code>` page plus app link and AASA paths, so a phone camera opens the app.
- Later decisions: a dedicated `SCAN_CODE_KEY` (v2), "reset my code" (the epoch), a merchant
  kind, enforcing the request amount and single use, and a `scan` tag on transactions.
