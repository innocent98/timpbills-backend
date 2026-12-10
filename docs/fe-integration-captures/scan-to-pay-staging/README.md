# Scan to pay captures against STAGING, 2026-12-10

Cited from `docs/fe-integration-guide-scan-to-pay.md` as `[S-NN]` (the file number).

- **App:** staging (`https://staging-api.timpbills.com`). Image `785781e` (#142 merged to
  `develop`), alembic head `202612200101`, `QR_SIGNING_KEY` set (#143). `ANCHOR_ENABLED=true`, with
  the real Anchor sandbox behind it.
- **Users:** staging test user 3 is the payee: tier 2, Anchor account `active`. Test user 2 is
  the payer: tier 1, Anchor account `active`. Test user 1 was the plan, but its stored login
  returned 401, so Adebayo chose test user 3 instead.
  - Both signed in through the real `/auth/login` and `/auth/pin/verify`, on Adebayo's own yes,
    typed in the capturing session.
  - Credentials were read in code from the secrets file outside the repo and never printed.
- **Method:**
  - A harness outside the repo writes every request and response.
  - It replaces tokens, phones, emails, personal names, ids, idempotency keys, `recipient_ref` and
    10-digit runs with placeholders.
  - It refuses to write a file if any known secret or personal value survives.
- **Money moved (Anchor sandbox, test users only):** three ₦100 sends from user 2 to user 3:
  - personal code [S-06], reference `202612101527TMPT27d241WYZS9HAKB0`;
  - request QR [S-10], reference `202612101527TMPT27d24151NN6ZNXRV`;
  - business code [S-17], reference `202612101527TMPT27d241RRY6AAV4HM`.

  The wrong-amount [S-09] and pay-again [S-12] attempts moved nothing.
- **Staging writes besides the sends**, on Adebayo's yes:
  - `app_settings.qr_business_enabled` was inserted as `true` just before [S-13] and deleted just
    after [S-19]. The key was unset before the capture and is unset again (read back: 0 rows).
    [S-20] shows the switch off again.
  - Test user 3's business name "Scan Test Kitchen" was set [S-14] and removed [S-18].
  - User 3's personal code was reset [S-22].

## Placeholders
| Placeholder | Stands for |
|---|---|
| `PLACEHOLDER_TOKEN` | access and PIN tokens |
| `PLACEHOLDER_RECIPIENT_REF` | the signed `recipient_ref` from resolve |
| `PLACEHOLDER_UUID_V4` | `Idempotency-Key` values |
| `PLACEHOLDER_ID_N` | ids (the same N means the same id) |
| `PLACEHOLDER_TRACE_ID` | the envelope's `request_id` trace id |
| `PLACEHOLDER_NAME_USER_3` | the payee's name |
| `PLACEHOLDER_NAME` | any other personal name (the payer's name, or the payee's BVN name before the harness had seen it) |
| `PLACEHOLDER_ACTIVE_CODE` | test user 3's current personal code [S-22], which still works on staging |

Every other scan code in these files is dead: reset, removed or paid.

## Index
| # | What |
|---|---|
| 01 | `my-code`: 200, proving the key is configured (not 503) |
| 02 | resolve the personal QR text |
| 03 | `business` while the switch is unset: `enabled: false`, `eligible: true` (eligible is the tier alone) |
| 04, 05 | resolve errors: not a Timpbills code (400), own code (422) |
| 06 | pay personal ₦100 |
| 07, 08 | request ₦100, then resolve it |
| 09 | pay ₦90 against it: 422 `QR_AMOUNT_MISMATCH` |
| 10, 11 | pay ₦100; the request reads `paid` with `payer_name` |
| 12 | pay again: 409 `QR_REQUEST_PAID` |
| 13 to 19 | switch on; set name; business code; resolve (both names); pay ₦100; remove name; old code `QR_CODE_INACTIVE` |
| 20 | switch off again |
| 21 | payer history: `meta.source` `qr_business`, `qr_request` (+ `qr_request_id`), `qr` |
| 22, 23 | reset the personal code; the old one answers `QR_CODE_INACTIVE` |
