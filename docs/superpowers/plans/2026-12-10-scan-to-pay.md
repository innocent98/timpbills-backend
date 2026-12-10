# Plan: scan to pay, the Timpbills QR (backend), 2026-12-10

Owner direction (Adebayo, 2026-12-10, relayed by lead 11 with his words):
- "we should build the backend"
- "as part of scan to pay, Timpbills will have its own qr, and thats the purpose of scan to pay"
- 09:33 "include request QRs in the first build"
- 09:41 "defaults approved, aside s1", and on S1: "is this part of what we can build now? if yes,
  we should then"

App side: the redesign branch `feature/ui-redesign` hides Scan behind the `scanToPay` flag (off).
This plan covers the backend (branch `feature/scan-to-pay`, one PR to `develop`) and the marketing
landing page (branch `feature/pay-qr-landing` in `timpbills-marketing`, a second PR).

## Goal

Every Timpbills user has their **own Timpbills QR**. Another Timpbills user scans it in the app,
sees who they are paying, and pays over the **existing** Timpbills to Timpbills rails
(`POST /transfers/p2p`): free, instant, with the same PIN window, tier limits and AML gates.
Scanned with a phone camera, the QR opens the app, or a "Get Timpbills" page if the app is not
installed.

Three kinds of code, one format:

| Kind | Made by | Amount | Life | Kill it |
|---|---|---|---|---|
| Personal | every user who can receive | the payer types it | forever | "reset my code" |
| Business (individual seller) | tier 2+ user with a business name, behind `qr_business_enabled` | the payer types it | forever | its own reset; removing or clearing the name |
| Request | any user who can receive (personal or business) | set, enforced by the server | 15 minutes, **paid once** | cancel, expiry, or being paid |

```
Payee app                                   Backend                         Payer app
GET  /transfers/scan/my-code            ─► personal code
GET  /transfers/scan/business-code      ─► business code
POST /transfers/scan/request-code       ─► request row + code (15 min)
GET  /transfers/scan/requests/{id}      ─► pending | paying | paid | cancelled | expired
                                            ◄── POST /transfers/scan/resolve {code}
                                            ──► {recipient_ref, name, business_name, kind, amount}
                                            ◄── POST /transfers/p2p {recipient_ref, amount}
                                                (unchanged rails; a request is claimed, paid once,
                                                 and its amount enforced)
```

## 1. Code format and key

```
code     = base64url_nopad( 0x01 || AES-SIV(QR key, plaintext, ad=[b"timpbills-qr", 0x01]) )
qr_text  = MARKETING_BASE_URL + "/pay/" + code         e.g. https://timpbills.com/pay/AbC...
```

- **AES-SIV** (RFC 5297) is authenticated and deterministic. A changed byte fails to open, the
  payee or request id inside cannot be read (phase 5 R5: ids never leave the server), and a
  personal or business code is stable until it is reset.
- **Plaintext v1**:
  - `S` personal and `B` business: user id (16 bytes) | epoch (uint16). 48 characters.
  - `R` request: request id (16 bytes). 46 characters. The amount, expiry, status and payee live
    in the database row, the source of truth.
- **Key: `QR_SIGNING_KEY`** (S8, decided). It is separate from `SECRET_KEY`, so rotating that
  never voids a printed code.
  - Format: 64 random bytes, base64url, e.g.
    `python -c "import secrets,base64;print(base64.urlsafe_b64encode(secrets.token_bytes(64)).decode())"`.
  - A malformed key refuses to boot everywhere.
  - Unset in dev or test: a key derived from `SECRET_KEY` (HKDF, own label), so tests and local
    runs work.
  - Unset anywhere else: every QR route **fails closed** with 503 `QR_UNAVAILABLE`, and the app
    logs an error at boot. The rest of the app keeps running.
  - A later key rotation is version 2 (a version byte per key).
- **Versioning**: an unknown version or kind is an invalid code. Merchant (registered company)
  and NQR codes stay future kinds or versions.
- `resolve` accepts the bare code or the full `qr_text` (it takes the last path segment).

## 2. Reset my code (S3, decided)

`qr_profiles.personal_epoch` and `business_epoch` (uint16). A code carries the epoch it was made
with.
- **Reset** bumps the epoch. The old code then resolves to 400 `QR_CODE_INACTIVE`, "This code is
  no longer active."
- Resets are capped at 5 a day per kind (Redis, fails closed).
- Removing the business name, or an admin clearing it, also bumps `business_epoch`.

## 3. Request QR, single use, amount enforced (S4, decided)

Table `qr_payment_requests`: requester, business flag, amount (N50 to N5,000,000), `expires_at`
(15 min), status, payer, `paying_since`, `transaction_id`, `paid_at`.

- **Status**: `pending` → `paying` → `paid`. The other ends are `cancelled` and `expired`.
  Expiry is lazy, as with money requests.
- **Caps**: 10 pending at once, 50 new a day.
- **Resolve** of an `R` code checks the row: pending and in time, payee reachable, not the payer's
  own. It returns the amount and a `recipient_ref` carrying claims `src=qr_request` and `qrr=<id>`.
  Being signed, the claims cannot be altered.
- **`POST /transfers/p2p` with such a ref**, before any money moves:
  1. The body amount must equal the request amount: 422 `QR_AMOUNT_MISMATCH` "Pay the exact
     amount on the request."
  2. **Claim**: an atomic `UPDATE ... SET status='paying' WHERE id=:id AND status='pending' AND
     expires_at > now`, committed before the send is awaited (the money request R12 pattern).
     If no row is updated, the row is re-read (settling any finished payment):
     - paid, or being paid by someone else: 409 `QR_REQUEST_PAID` "This request has already been
       paid."
     - being paid by this payer: 409 `TX_IN_FLIGHT`.
     - expired: 400 `SCAN_CODE_EXPIRED`.
     - cancelled: 409 `QR_REQUEST_CANCELLED` "This request was cancelled."
  3. The existing `send_p2p` runs, **unchanged**.
     - A domain error before a transaction exists (limit, balance, spend lock, restricted 423...)
       releases the claim back to `pending`.
     - Completed: `paid`, with `transaction_id` and `paid_at`.
     - Pending: stays `paying` with `transaction_id`.
     - Failed: released.
     - An unexpected error keeps the claim; the stale-claim rule frees it.
  4. **Settle on read**: a `paying` row is settled from its transaction (success → paid; failed →
     pending, or expired if past its time). A `paying` row with no transaction after 2 minutes is
     released.
- **The transfer records which request it paid**: the sender transaction gets
  `meta.qr_request_id`, and the row gets `transaction_id`. The requester polls
  `GET /transfers/scan/requests/{id}` and sees `paid` with `paid_at` and the payer's BVN name. The
  existing p2p push to the receiver also fires.
- `POST /transfers/scan/requests/{id}/cancel` works while the request is `pending`.

## 4. Business QR for individual sellers (S1, decided: build now)

- Behind the app setting `qr_business_enabled` (default **false**). While it is off, business
  routes answer 403 `QR_BUSINESS_UNAVAILABLE` and business codes resolve to `QR_CODE_INACTIVE`.
- Tier 2 or above (BVN verified), or 403 `TIER_REQUIRED`.
- `PUT /transfers/scan/business {name}`:
  - 3 to 40 characters after trimming and collapsing spaces;
  - letters, digits, spaces and `& ' . , ( ) -` only, with at least two letters;
  - name changes capped at 5 a day.
- **Blocked names** (422 `BUSINESS_NAME_BLOCKED`): Timpbills, Anchor, CBN, NIBSS and other
  regulators, the banks and fintechs, and the telcos. The check is case-insensitive and ignores
  spaces and punctuation. Names of 5 or more characters are matched anywhere, so
  "G T Bank Stores" is caught. Short names (`uba`, `mtn`, `glo`, `cbn`, `gtb`...) are matched only
  as a whole word, so "Gloria Foods" and "Cuba Ventures" pass. The list is one constant in the
  code.
- **Audited**: every set, change and removal writes `qr_business_name_events` (old, new, actor:
  user or admin).
- **Admin clear**: `DELETE /api/v1/admin/users/{id}/business-name` (permission `users.edit`). It
  writes the chained admin audit row and an event row, and bumps `business_epoch`.
- **Codes**: `GET /transfers/scan/business-code`, `POST /transfers/scan/business-code/reset`.
  `request-code` takes `"business": true`.
- **Resolve** always returns **both** `business_name` and `name` (the BVN name), and the app shows
  "Mama Tee Foods · Ngozi Okafor". Nobody can pass as someone else.
- Money goes to the same wallet over the same rails, with `meta.source = "qr_business"`.
- **Later phase**: registered companies (CAC, KYB, Anchor business accounts). AML N21 keeps
  business customers out of scope today.

## 5. Resolve

`POST /transfers/scan/resolve {code}` (POST, so the code never sits in a URL or log):

1. Gates: supported app, Anchor rollout, full auth gates, the caller's `ensure_ready`.
2. The shared lookup budget (20 a minute, 100 a day, refused while the miss lock is on). No
   resolve outcome adds a miss (S6): a sealed code cannot enumerate anyone.
3. Open the code: 400 `SCAN_CODE_INVALID`.
4. Look up its state:
   - personal or business with an old epoch, a removed business name, or the flag off: 400
     `QR_CODE_INACTIVE`;
   - a request that is paid, expired or cancelled: the errors in section 3.
5. The payer's own code: 422 `CANNOT_SEND_TO_SELF`.
6. The payee goes through the lookup reachability rule. Suspended, closed, deleted, off Anchor or
   outside the rollout gives the byte-identical 404 `RECIPIENT_NOT_FOUND`. A restricted payee
   still resolves.
7. Return `recipient_ref` (10 min, bound to the payer, claims `src` and for requests `qrr`),
   `name`, `business_name`, `kind` (`personal`, `business` or `request`), `amount`,
   `code_expires_at` and `request_id`.

## 6. Abuse controls

| Risk | Control |
|---|---|
| Forged or tampered code | AES-SIV tag: `SCAN_CODE_INVALID` |
| Leaked personal or business code | reset (epoch); admin can clear a business name |
| Request paid twice, or underpaid | atomic claim; amount must match; signed `qrr` claim |
| Impersonating a brand | block list, BVN name always shown beside the business name, audit, admin clear |
| Account enumeration | codes are minted only by the server; shared lookup budget |
| Request spam | 10 pending, 50 a day; reset and name change 5 a day each |
| Payee suspended or closed | neutral 404; restricted still receives |
| Payer restricted or suspended | send refused 423, or no sign in 403 |
| Codes in logs | outcome and caller id only |

## 7. Tier limits and AML

The send is `POST /transfers/p2p`, so everything applies unchanged:
- PIN token, one per 5 minute window;
- idempotency key;
- tier limits from 2026-12-09: tiers 0 and 1 N50k, tier 2 N200k, tier 3 N5m a day;
- the shared daily total, spend lock, restricted 423 and suspended 403;
- the one in flight rule;
- AML monitoring of `p2p_sent` rows, which now carry `meta.source` (`qr`, `qr_business` or
  `qr_request`; S10, decided) for AML rules and analytics.

A request above the payer's limit fails at pay time with `TRANSFER_LIMIT_EXCEEDED`, and the claim
is released.

## 8. Decisions (status as of 09:41)

| # | Decision | Status |
|---|---|---|
| S1 | Business QR for individual sellers in this build, behind `qr_business_enabled`; registered companies later | **Decided** (Adebayo 09:41, lead's shape) |
| S2 | QR text `https://timpbills.com/pay/<code>`; marketing route `/pay/[code]` | **Decided** |
| S3 | Reset my code in v1 (epoch), per kind | **Decided** (lead correction) |
| S4 | Request QR in the first build: 15 min, N50 to N5m, single use, amount enforced, records the transfer | **Decided** (09:33, lead correction) |
| S5 | No note inside the QR | **Decided** |
| S6 | Resolve shares the lookup budget; no resolve outcome is a miss | **Decided** |
| S7 | Own code: 422 `CANNOT_SEND_TO_SELF` | **Decided** |
| S8 | Dedicated `QR_SIGNING_KEY`; fails closed outside dev and test | **Decided** (lead correction) |
| S9 | Resolve shows the BVN name (and the business name for business codes); no phone, account or id | **Decided** |
| S10 | `meta.source` on the sender transaction: `qr`, `qr_business`, `qr_request` | **Decided** (lead correction) |
| S11 | No backend switch for personal and request QRs (the app flag gates them); business has `qr_business_enabled` | **Decided** |
| F1 | NQR (the NIBSS national QR) | Future phase: needs NIBSS or Anchor support; keep the version and kind bytes |
| F2 | Registered companies (CAC, KYB, Anchor business accounts) | Future phase (AML N21) |

## 9. Build

Backend PR (`feature/scan-to-pay` → `develop`):
1. Migration: `qr_profiles`, `qr_payment_requests`, `qr_business_name_events`.
2. Codec: `QR_SIGNING_KEY` in config, kinds `S`, `B`, `R`.
3. `ScanToPayService`: codes, reset, business name, requests (create, get, cancel, claim,
   settle), resolve.
4. `POST /transfers/p2p`: read the ref claims; claim and settle a request around the unchanged
   `send_p2p`; set `meta.source` and `meta.qr_request_id`.
5. Admin clear of a business name.
6. Tests; an Opus review of the codec, the claim and the send path; SOP; FE guide with live
   captures (local, then staging after merge).

Marketing PR (`feature/pay-qr-landing` in `timpbills-marketing`):
- a `/pay/[code]` page that opens the app via universal links and Android app links, or shows
  "Get Timpbills" with store badges;
- AASA and `assetlinks.json` entries for `/pay/*`;
- no API call and no payee data on the page.

Ops before merge: set `QR_SIGNING_KEY` in the staging env (the lead), and later in prod. Turn on
`qr_business_enabled` on staging when ready.
