# SOP: scan to pay, Timpbills QR (backend)

## What shipped
Timpbills now has its own QR. Each code is a link, `MARKETING_BASE_URL/pay/<code>`. Paying a code
uses the existing `POST /transfers/p2p`, so there is **no new money path**.

| Route (under `/api/v1/transfers/scan`) | What it does |
|---|---|
| `GET /my-code`, `POST /my-code/reset` | personal code; a reset kills every old copy |
| `GET` / `PUT` / `DELETE /business` | business name for individual sellers (switch `qr_business_enabled`, tier 2+) |
| `GET /business-code`, `POST /business-code/reset` | business code; its own reset |
| `POST /request-code` `{amount, business}` | request QR: ₦50 to ₦5m, 15 minutes, paid once, exact amount |
| `GET /requests/{id}`, `POST /requests/{id}/cancel` | payee polls or cancels a request |
| `POST /resolve` `{code}` | name(s), kind, amount, and a payer-bound `recipient_ref` (10 min) |
| `DELETE /api/v1/admin/users/{id}/business-name` | admin clears a business name (`users.edit`, CSRF, audited) |

The send tags the transfer `meta.source` = `qr` / `qr_business` / `qr_request` (plus
`meta.qr_request_id`).

Branch `feature/scan-to-pay`, PR innocent98/timpbills-backend#142 to `develop`. Plan PR
innocent98/timpbills-backend#138. Migration `202612200101` (3 tables). New secret
`QR_SIGNING_KEY`. New app setting `qr_business_enabled` (absent means off).

## Why
On 2026-12-10 Adebayo said "as part of scan to pay, Timpbills will have its own qr, and thats the
purpose of scan to pay". He approved decisions S1 to S11 (plan section 7), including request QRs
in the first build, reset in v1, a dedicated key, and a business QR for individual sellers.
Registered companies (CAC, KYB) and NQR (the NIBSS national QR) are later phases.

## How
- **Codec** (`app/services/scan_code.py`, pure):
  `code = base64url_nopad(0x01 || AES-SIV(key, plaintext, ad=[b"timpbills-qr", 0x01]))`.
  - AES-SIV is authenticated and deterministic. A flipped byte fails to open, the id inside
    cannot be read, and the same inputs give the same code (so `my-code` is stable).
  - The plaintext is `S` or `B` + user id + epoch (u16), giving 48 characters, or `R` + request
    id, giving 46. The kind sits inside the authenticated plaintext.
  - Parsing is strict: a length bound, the base64url alphabet, canonical spelling, exact lengths,
    and a known version.
  - **Key:** `QR_SIGNING_KEY`, 64 random bytes, base64url. When it is unset in dev or test
    (`FAKE_ELIGIBLE_ENVS`), the key is HKDF over `SECRET_KEY` (`timpbills/qr/dev-fallback/v1`).
    Unset anywhere else, every QR route returns 503 `QR_UNAVAILABLE` (fails closed). A malformed
    key refuses to boot (config validator).
- **Reset = epoch.** `qr_profiles.personal_epoch` and `business_epoch` are bumped by a reset.
  Removing the business name also bumps the epoch. A code whose epoch is not current answers 400
  `QR_CODE_INACTIVE`. Resets are capped at 5 a day each (Redis counter, fails closed). The epoch
  saturates at 65535 and never wraps.
- **Request QRs** (`qr_payment_requests`) and the claim ledger (`QrRequestLedger` in
  `scan_to_pay_service.py`):
  - Resolve puts `src` and `qrr` (the request id) into the `recipient_ref` as signed extra claims.
    `issue_ref` accepts only the `QR_REF_CLAIMS` whitelist, and the core claims always win.
  - `send_p2p` sees `qrr` and **claims** the request before money moves: a conditional UPDATE
    `pending → paying WHERE expires_at > now`, committed before the awaited send. This is the
    money request R12 pattern: no row lock across awaits.
  - Its checks: exact amount (`QR_AMOUNT_MISMATCH` 422), payee = requester (else
    `SCAN_CODE_INVALID`), not paid, cancelled or expired.
  - A refused send (`P2P_SEND_ERRORS`, raised before any transaction exists) **releases** the
    claim. A success or failure **records** the transaction, and settle then marks the request
    `paid` or frees it.
  - **Settle** runs on every read. A `paying` row with no linked transaction looks for the payer's
    p2p send to the requester for that amount since the claim (`_find_send`). This covers a
    crash between the send and `record`. Only when there is none and the claim is older than
    120 s is it released. `release` makes the same check first, so a request whose money moved
    is never re-opened.
  - A partial unique index on `transaction_id` means one transfer settles at most one request.
    `record` and `settle` swallow the IntegrityError of a lost race.
  - Expiry is lazy (`pending` past `expires_at` → `expired` on read). Limits: 10 open and 50 a
    day per user.
- **Business QR:**
  - It needs the switch `qr_business_enabled`, tier 2+, and a name.
  - Names (`app/services/qr_business_name.py`) are cleaned, then must be 3 to 40 characters from
    a safe character set with at least 2 letters.
  - The block list covers Timpbills, partners, regulators, banks, fintechs and telcos. Long
    names match anywhere in the squashed name. Short ones match whole words only, where a run of
    single letters counts as one word ("U B A"). Lookalike digits fold to letters (T1mpbills).
  - Every set, change, removal and admin clear writes `qr_business_name_events`. Name changes are
    capped at 5 a day.
- **Resolve:** shared lookup throttle → open the code → epoch or request state → self check
  (`CANNOT_SEND_TO_SELF` 422) → `resolve_by_id` (the lookup reachability rule) → `issue_ref`.
  No resolve outcome counts as a lookup miss: a sealed code cannot enumerate anyone. Redis errors
  fail closed (503). It shows the BVN name only, plus the business name for business codes.
- **Routes:** in `app/api/v1/endpoints/scan_to_pay.py`, with the transfers gates
  (`require_supported_app`, `require_anchor_rollout`). The QR errors are in
  `app/services/qr_errors.py`; `p2p_errors.py` is unchanged.

Rejected alternatives:
- a stateless request code with the amount inside (v1): it cannot be single use, and the amount
  could not be enforced;
- the phase 5 JWT as the code: too long for a small QR;
- refusing to boot when `QR_SIGNING_KEY` is unset outside dev: that would take all of the API
  down for one feature; instead the QR routes fail closed;
- a "money moved" marker written inside the money service: rejected to keep that service
  untouched. `_find_send` plus the unique index gives the same guarantee from outside.

## What's involved
| File | Change |
|---|---|
| `alembic/versions/202612200101_qr_pay.py` | new: `qr_profiles`, `qr_payment_requests` (+ partial unique `transaction_id`), `qr_business_name_events` |
| `app/db/models/qr_pay.py`, `app/db/models/__init__.py` | models |
| `app/core/config.py`, `.env.example` | `QR_SIGNING_KEY` + validator |
| `app/services/scan_code.py` | codec |
| `app/services/scan_to_pay_service.py` | `QrRequestLedger`, `ScanToPayService` |
| `app/services/qr_business_name.py` | name rules and block list |
| `app/services/qr_errors.py` | QR exceptions → HTTP |
| `app/services/p2p_recipient_service.py` | `QR_REF_CLAIMS`, `issue_ref(extra=)`, `read_ref_claims` |
| `app/api/v1/endpoints/scan_to_pay.py`, `app/api/v1/api.py` | routes |
| `app/api/v1/endpoints/transfers.py` | `send_p2p`: claim, release, record, `meta.source` |
| `app/api/v1/endpoints/admin.py` | admin clear of a business name |
| `tests/services/test_scan_code.py`, `tests/services/test_qr_business_name.py`, `tests/api/test_scan_to_pay.py` | tests |
| `scripts/capture_scan_to_pay.py`, `docs/fe-integration-captures/scan-to-pay/` | 52 live captures |
| `docs/fe-integration-guide-scan-to-pay.md` | FE contract |

## Verification
- `ruff check app tests` is clean.
- Tests pass:
  - `test_scan_code.py`, `test_qr_business_name.py` and `test_scan_to_pay.py` (64 API tests,
    including the ledger): 124 passed.
  - The neighbours that share the send and lookup paths (`test_p2p_send.py`,
    `test_p2p_lookup.py`, `test_money_requests.py`, `test_admin_resend_verification.py`) pass with
    them. CI runs the rest.
- The ledger tests:
  - a held request refuses other payers;
  - a stale claim with no send is released;
  - a lost link still marks the request paid;
  - a linked send is not reused for a second request (this test fails without the anti-join);
  - release never re-opens a request whose money moved;
  - one transfer settles at most one request.
- Migration round trip on scratch Postgres 16 (upgrade, downgrade, upgrade), including the
  partial unique index. Rebased onto `develop` head `202612200003`.
- Opus review of the codec, claim and send path: nothing blocking. Its two should-fixes (the
  unique `transaction_id`, and release checking for a moved send) and the epoch wrap nit are
  fixed. The 120 s stale window relies on the money lock being non-blocking (a busy send gives
  `TX_IN_FLIGHT`), so a send cannot start more than 120 s after its claim.
- The automated security review flagged spaced letters and lookalike digits getting past the
  name list. Fixed and tested.
- Live capture against the local app: 52 calls, every status as expected, including real sends
  for a personal code, a request (once; wrong amount and paying again refused) and a business
  code, plus `meta.source` read back from `GET /transactions`.

## Operate / roll back
- **Provision `QR_SIGNING_KEY`** on staging and prod before the app enables `scanToPay`:
  `python -c "import secrets; print(secrets.token_urlsafe(64))"`. Without it, the QR routes return
  503 `QR_UNAVAILABLE`. Nothing else breaks.
- **Never rotate it casually:** a new key voids every printed and shared code (`SCAN_CODE_INVALID`).
  Back it up apart from the DB.
- Business QR: insert or update the app setting `qr_business_enabled` = `true` to turn it on.
  Turning it off makes every business code answer `QR_CODE_INACTIVE` and keeps the names.
- An abusive business name: `DELETE /api/v1/admin/users/{id}/business-name`.
- Roll back: revert the PR and downgrade `202612200101` (this drops the 3 tables: open requests,
  epochs and the name history are lost). Transfers already made keep their `meta.source`.

## Follow-ups
- ~~Staging capture after merge~~ Done 2026-12-10: 23 captures against staging (`785781e`, real
  Anchor sandbox), including three ₦100 sends. See `docs/fe-integration-captures/scan-to-pay-staging/`.
  They showed that `eligible` on `GET /business` reflects the tier alone, and the FE guide is
  corrected to say so.
- Marketing: the `/pay/[code]` landing page plus app links (`feature/pay-qr-landing`).
- Mobile: the scanner, the request screen with polling, the business settings, and the reset
  warnings (see the FE guide's UX section).
- A Postgres test of two concurrent claims, if CI gains a Postgres job (SQLite cannot race).
- Admin UI for the business name history (`qr_business_name_events`), and a review queue for new
  names if the block list proves thin.
- Later phases: registered businesses (CAC, KYB; AML N21) and NQR interop.
