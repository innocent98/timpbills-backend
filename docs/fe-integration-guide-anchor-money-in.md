# FE Integration Guide: money into the Timpbills bank account (Anchor phase 3), 2026-12-03

How money sent by bank transfer to a user's Timpbills account number (Providus Bank, held by Anchor) reaches their wallet, what the app shows, and what the admin console sees when the wallet and Anchor disagree.

> **Where the bodies come from.** Bodies marked `[S-NN]` are copied from captures of **staging**, with the real Anchor sandbox behind it (files in `docs/fe-integration-captures/anchor-phase3-staging/`, see its README). [S-01] to [S-15] ran `develop` at `51a135c` (PR #66). [S-16] to [S-23] ran `develop` at `41d9cab` (PR #68, the money-in fix). The user is staging test user 1 from phase 2, whose Anchor account is `active`.
>
> **How money in actually arrives (fixed by #68).** On Anchor, a bank transfer to a user's account number arrives as a **Payment**, announced only by a `transaction.created` webhook [S-13]. #66 did not credit that path (the money showed up only as an admin drift [S-11]). PR #68 credits it. Verified live on staging: the stored notices were replayed and credited once [S-16], and a fresh ₦100 transfer was credited about 2 seconds after Anchor created it, with push and email sent [S-18], [S-20], [S-22].
>
> Every section built from code or tests instead of a live capture says **NOT verified live** and names the source file.
>
> Placeholders: tokens `PLACEHOLDER_TOKEN`, email `PLACEHOLDER_EMAIL_USER_1`, account numbers `PLACEHOLDER_10_DIGITS` (real value: 10 digits), the Dojah sandbox identity's name `PLACEHOLDER_SANDBOX_SURNAME PLACEHOLDER_SANDBOX_FIRST_NAME`, ids `PLACEHOLDER-...`. Request ids are real throwaways.

Backend: PR #66 (`51a135c`) and the money-in fix PR #68 (`41d9cab`). SOPs: `docs/sop/2026-12-03-anchor-phase3-money-in.md`, `docs/sop/2026-12-03-anchor-inbound-payments.md`. Phase 2 guide (account opening): `docs/fe-integration-guide-anchor-accounts.md`. Everything is behind `ANCHOR_ENABLED`: on for staging, **off in production** until phase 4.

## 1. What the feature is, in app terms
1. A user with an active Timpbills account number can give it to anyone. Money sent to it by bank transfer lands in their Timpbills wallet. There is no "fund" button to press.
2. The backend credits the wallet once, usually within seconds of the bank transfer. If the first notice from Anchor is lost, a check every 2 minutes retries it, and a check every 5 minutes looks for transfers older than 5 minutes that were never credited. In the worst case a credit can take up to about 10 minutes.
3. The user gets a push and an email, "Money received". The app should refresh the balance and history when it gets that push or comes back to the front.
4. The wallet balance shown by the API is Timpbills' own record. If it ever disagrees with Anchor, the backend does not change anyone's balance: it raises a drift for an admin to look at.

The response envelope is the usual one: `{"success", "data", "error", "request_id"}`. Errors carry `error.code` (UPPER_SNAKE), `error.message` and `error.details`.

## 2. Can this user receive? `GET /api/v1/account/bank`
Auth required. Phase 3 adds one field, `receiving_enabled` (bool). Show the "receive money into your account number" UI (Home card copy, Fund page section) only when it is `true`.
```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "active",
    "account_number": "PLACEHOLDER_10_DIGITS",
    "account_name": "PLACEHOLDER_SANDBOX_SURNAME PLACEHOLDER_SANDBOX_FIRST_NAME",
    "bank_name": "PROVIDUS BANK",
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": false,
    "receiving_enabled": true
  },
  "error": null,
  "request_id": "ab871c37c71543d3a281c45b136eea58"
}
```
[S-02]

### Field traps
- **`receiving_enabled` is absent, not `false`, when the feature is off.** With `ANCHOR_ENABLED` off, the body is still exactly `{"enabled": false}` (unchanged from phase 2; pinned by `tests/api/test_anchor_account_endpoints.py`). **NOT verified live** (staging has the flag on). Treat missing as `false`.
- `receiving_enabled` is `true` exactly when `status` is `active`. Do not derive it from `status` yourself; read the field, because the rule may tighten later.
- While the status is loading, show a neutral loading state, not the old Paystack account card. Swapping cards on screen reads as the account number changing.

## 3. Balance: `GET /api/v1/wallet`
Unchanged shape. After money arrives, `balance` goes up by the amount sent.
```json
{"success": true, "data": {"balance": "0.00", "balance_cap": "300000.00", "currency": "NGN"}, "error": null, "request_id": "6d8d31dc77814746863d1cef2d3193c3"}
```
[S-03] (before any money in; captured when tier 1 capped at 300000.00, today 200000.00, see `fe-integration-guide-ui-account-limits.md`). After two ₦100 credits:
```json
{"success": true, "data": {"balance": "200.00", "balance_cap": "500000.00", "currency": "NGN"}, "error": null, "request_id": "329eb1bPLACEHOLDER_10_DIGITSabbe88690166718"}
```
[S-21] (the `request_id` was partly masked by the capture's 10-digit redaction; it is a throwaway). Amounts are naira strings with 2 decimals; never parse them as floats for display arithmetic. `balance_cap` follows the user's KYC tier, so it differs between [S-03] and [S-21]. Read it, do not hard-code it.

## 4. The money-in transaction (history and receipt)
A credit appears in `GET /api/v1/transactions` and `GET /api/v1/transactions/{reference}` as an ordinary successful row of **`type: "wallet_funding"`**. Identify a bank transfer into the account number by **`meta.funding_channel == "anchor_nip"`**, not by `type`. Live, from `GET /api/v1/transactions?limit=5` (the sender is the placeholder we sent in the sandbox simulation [S-18]):
```json
{
  "reference": "202612031640TMP3c2eec0KMEMC8R32",
  "type": "wallet_funding",
  "status": "success",
  "amount": "100.00",
  "fee": "0.00",
  "currency": "NGN",
  "created_at": "2026-12-03T15:40:53.676022Z",
  "meta": {
    "narration": "Test transaction",
    "session_id": null,
    "sender_bank": "STANBIC IBTC BANK",
    "sender_name": "PLACEHOLDER SENDER",
    "credit_source": "webhook",
    "funding_channel": "anchor_nip",
    "anchor_payment_id": "179631245089122-anc_py",
    "payment_reference": "7c988aef-a4a1-4d98-898e-7293681db0ae",
    "sender_account_masked": "****0000"
  }
}
```
[S-22] (one of two items; the other is the replayed credit, identical in shape with `"credit_source": "replay"`). The list wraps items as `{"items": [...], "total": 2}`.

| key | meaning | can it be null or empty? |
|---|---|---|
| `funding_channel` | always `"anchor_nip"` for a bank transfer in | no |
| `sender_name` | sender's account name, as their bank sent it | yes (some banks send none) |
| `sender_bank` | sender's bank name | yes |
| `sender_account_masked` | last 4 digits only, e.g. `"****0000"` | yes (null when the bank sent fewer than 4 digits) |
| `session_id` | the NIP session id, for the user to quote to their bank | **yes, and it is `null` on every Payment credit seen live** [S-22] |
| `narration` | the sender's description, with digit runs redacted | can be `""` |
| `anchor_payment_id` | Anchor's Payment id (the normal path) | present on Payment credits |
| `payment_reference` | Anchor's payment reference | present on Payment credits |
| `anchor_inbound_id` | Anchor's inbound transfer id | only on the `nip.inbound` path, which staging never produced (**NOT verified live**, from `app/services/anchor_inbound_service.py`) |
| `credit_source` | `webhook`, `replay` or `reconcile`: which backend path credited it (support use only, do not show) | no |

Traps:
- **`session_id` is `null` in practice.** The receipt's "Session ID" row and its copy button must hide when it is null. Do not show "null" or an empty row with a copy icon. The current app already does this (`timpbills` `lib/features/transactions/presentation/widgets/shared/tx_detail_components.dart:63`, null and empty both hide the row); keep it that way.
- **Two id keys, never both.** A Payment credit carries `anchor_payment_id` + `payment_reference`; an inbound-transfer credit carries `anchor_inbound_id`. The app should not need either; if support tooling shows an id, read whichever is present.
- **The full sender account number is never sent.** Show `sender_account_masked` as is.
- When `sender_name` is empty, title the row "Money received". Card funding keeps "Wallet funding".
- `narration` and the transaction `description` can carry the same text. Show it once.

## 5. Push and email: `anchor_money_received`
Delivery verified live: for each credit, the backend logged one email (`resend`) and one push (`fcm`), both `sent`, about half a second after the credit committed [S-19], [S-20]. The rendered push text is not stored, so the copy below is from code (`app/services/notification_service.py:391-397`), **NOT verified live**. The event name in the push data is `anchor_money_received`. Treat `wallet_funded` the same way: refresh the balance and history.

Push copy as built:
- with a sender: title `Money received`, body `₦{amount} from {sender}. New balance ₦{balance}.`
- without one: title `Money received`, body `₦{amount} received. New balance ₦{balance}.`

The push is a nudge, not the record: after it, re-read `GET /wallet` and the transactions list. Never add the pushed amount to a cached balance.

## 6. The old Paystack account number (DVA)
### Read: `GET /api/v1/wallet/virtual-account`
A user who never had a Paystack DVA gets 404:
```json
{"success": false, "data": null, "error": {"code": "NO_VIRTUAL_ACCOUNT", "message": "No account number set up yet.", "details": null}, "request_id": "0e0ac1c47efa47e18c12d2398fea757f"}
```
[S-05]

### Create: `POST /api/v1/wallet/virtual-account` now refused on Anchor wallets
When the user's wallet has moved to Anchor (`wallets.provider = anchor`, which the app cannot see directly), creating a Paystack DVA returns **409** before any Paystack call is made:
```json
{"success": false, "data": null, "error": {"code": "WALLET_ON_ANCHOR", "message": "Use your Timpbills account number to receive money.", "details": null}, "request_id": "3ca95e3b1fbe474cbd59ba1a606abd77"}
```
[S-09], after the approved staging backfill moved test user 1's ₦0 wallet to `anchor`. The request body was obviously fake zeros, and no DVA row was created. The guard runs after body validation, so a malformed body still gets the usual 422 first. `GET /wallet` keeps the same shape after the move [S-10].

App rule: when `receiving_enabled` is `true`, do not offer "Get an account number" (Paystack) at all. On a 409 `WALLET_ON_ANCHOR`, send the user to their Timpbills account number with the message as returned.

## 7. Admin console: balance drifts **SIMULATED (local test client), not staging-live**
For the admin web console, not the mobile app. Source: `app/services/admin_service.py:566-631`, `app/api/v1/endpoints/admin.py:535-585`, `tests/api/test_admin_anchor_drifts.py`.

**Where the bodies come from.** Staging has no admin account, so Adebayo asked for a simulated capture. Bodies marked `[A-NN]` come from the backend's own test client (develop `bae8f45`, in-process, throwaway test database, fixture admin). They are in `docs/fe-integration-captures/anchor-phase3-admin-simulated/` (see its README). The seeded row mirrors test user 1's live staging drift [S-19]/[S-24]. The drift rows themselves were raised live on staging [S-11], [S-14], [S-19], [S-24]; only the admin API responses are simulated.

### List: `GET /api/v1/admin/anchor/drifts?status=&limit=20&offset=0`
Admin auth (session cookie). `status` filter: `suspect`, `open`, `cleared` or `acknowledged`; the default is `open`. `limit` from 1 to 100. Newest sighting first.
```json
{
  "success": true,
  "data": {
    "items": [
      {
        "id": "4f9e5626-7c84-4a15-a0b8-58a3079dc2c3",
        "user_id": "c8584c61-821c-400c-8d27-9ea7f9bd70ec",
        "user_email": "placeholder.user1@example.test",
        "status": "open",
        "anchor_available": "700.00",
        "mirror": "200.00",
        "diff": "500.00",
        "first_seen_at": "2026-12-03T14:50:01",
        "last_seen_at": "2026-12-03T15:45:08",
        "passes": 11,
        "note": null
      }
    ],
    "total": 1,
    "limit": 20,
    "offset": 0
  },
  "error": null,
  "request_id": "e374f5676de14e1db808c60454edbea9"
}
```
[A-02] (SIMULATED). `diff` is Anchor minus the wallet, as a naira string. Positive means Anchor holds more than the wallet shows.

Traps:
- **Amounts are naira strings here, but kobo integers in the database and logs.** `anchor_available: "700.00"` is the row's 70,000 kobo. Never multiply or divide in the console.
- **Timestamps.** The simulated bodies show no timezone because the test database drops it. On staging the columns are timezone-aware, so expect `+00:00` (from code, **NOT verified live**). Parse both forms as UTC.
- A bad `status` gives 400 `INVALID_FILTER` with the message `Invalid value for status: 'bogus'` [A-03]. No session gives 401 `ADMIN_AUTH_REQUIRED` [A-01].
- The admin user detail (`GET /api/v1/admin/users/{id}`) carries `data.anchor.wallet_provider` and `data.anchor.open_drift` (a naira string, or null when no drift is `open`) [A-04].

### Acknowledge: `POST /api/v1/admin/anchor/drifts/{drift_id}/acknowledge`
Admin session plus the `X-CSRF-Token` header. Body `{"note": "..."}`, 3 to 500 characters. It changes no money. Success:
```json
{"success": true, "data": {"id": "4f9e5626-7c84-4a15-a0b8-58a3079dc2c3", "status": "acknowledged", "acknowledged_by": "259dce16-faeb-4796-856c-0fd4c6e6f75d", "acknowledged_at": "2026-12-03T16:08:37.723567", "note": "Book transfer from the probe account; phase 4 handles book transfers."}, "error": null, "request_id": "66cf130b7c0e4648a53df7e15be2968f"}
```
[A-08] (SIMULATED). The errors, each captured:

| case | status | `error.code` | `error.message` |
|---|---|---|---|
| no `X-CSRF-Token` [A-05] | 403 | `CSRF_FAILED` | `CSRF check failed` |
| note under 3 characters [A-06] | 422 | `VALIDATION_ERROR` | `Validation failed` (`details[0].type` `string_too_short`) |
| unknown id [A-07] | 404 | `DRIFT_NOT_FOUND` | `Drift not found` |
| already acknowledged, or not `open` [A-09] | 409 | `DRIFT_NOT_OPEN` | `Only an open drift can be acknowledged.` |

After it is acknowledged, the row leaves the default list [A-10] and appears under `?status=acknowledged` with its note [A-11].

UX: label it "Acknowledge", never "Fix" or "Resolve". The balance is not corrected by this button. A drift that persists comes back as a new `suspect` row after it is acknowledged.

## 8. Backend-only behaviour the FE should know about
- **The Anchor webhook refuses anyone but Anchor.** A POST to `/api/v1/webhooks/anchor` from any other address gets 403 before the signature is checked, and nothing is stored. The FE never calls this endpoint; this is here so nobody "tests" money in by posting to it.
  ```json
  {"success": false, "data": null, "error": {"code": "FORBIDDEN_SOURCE", "message": "Source address not allowed", "details": null}, "request_id": "2065c074bfef488c8b481d9ae53ac9d4"}
  ```
  [S-06] (sent from a developer machine, unsigned; the staging DB showed no new row afterwards).
- **Anchor's own deliveries pass the allow-list.** Real deliveries from `18.133.55.102` were accepted behind the staging proxy (HTTP 200) and stored [S-13].
- **Replay and drift after a late credit (live).** After #68 deployed, the 2-minute replay processed the 4 stored `transaction.created` notices: test user 1's ₦100 Payment was credited once (`credit_source: "replay"`), and three Payments into a sandbox probe account that is not a Timpbills account were ignored [S-16], [S-17]. On the next 5-minute pass, the open drift row was updated in place from 60,000 to 50,000 kobo, with no second row [S-19]. After the fresh webhook credit, Anchor and the wallet both rose by ₦100 and the diff stayed at 50,000 kobo [S-24]. The remaining ₦500 is a book transfer, which phase 4 handles.
- **The reconciler runs on staging.** The 14:00 UTC run checked test user 1's account and returned `{'failed': 0, 'backstop_only': 1}`: the account was checked for missed transfers, but its wallet is still on `paystack`, so there is no balance comparison and no drift row [S-07], [S-08]. There is no FE endpoint for reconciliation state; drifts surface only through section 7.

## 9. UX rules the app must follow
1. Show the receive UI only when `receiving_enabled` is `true`; treat a missing field as `false`.
2. Never show the old Paystack account card while the bank status is loading; show a loading state.
3. After an `anchor_money_received` or `wallet_funded` push, or when the app comes back to the front with an unlocked session, re-read `GET /wallet` and the history. Do not refresh while the PIN or biometric lock screen is up.
4. Tell users money can take a few minutes to show. A credit is normally seconds, but the backstop path can take up to about 10 minutes. Never say "instant".
5. Show only `sender_account_masked`, never ask the user to confirm a sender's full account number.
6. In the admin console, an acknowledged drift is not a fixed balance. Say so next to the button.

## 10. Verification table
| Behaviour | Status | Evidence |
|---|---|---|
| `receiving_enabled: true` for an active account | verified live | [S-02] |
| `receiving_enabled` absent with the flag off | NOT verified live | unit test only |
| `GET /wallet` shape | verified live | [S-03] |
| Transactions list shape (no money-in rows yet) | verified live | [S-04] |
| `GET /wallet` after money in | verified live | [S-21] |
| `GET /wallet/virtual-account` 404 `NO_VIRTUAL_ACCOUNT` | verified live | [S-05] |
| `POST /wallet/virtual-account` 409 `WALLET_ON_ANCHOR` | verified live | [S-09] |
| Webhook from a non-Anchor address: 403 `FORBIDDEN_SOURCE`, nothing stored | verified live | [S-06] + DB check |
| Webhook from Anchor's own address passes the allow-list behind the staging proxy | verified live | [S-13], API log 200 from `18.133.55.102` |
| Reconciler runs every 5 minutes, backstop for every active account | verified live | [S-07], [S-08] |
| Money-in credit from a live `transaction.created` (Payment path, `anchor_nip` row, meta keys) | verified live (#68) | [S-18], [S-20], [S-22], [S-23] |
| Stored notices replayed: credited exactly once, unknown accounts ignored | verified live (#68) | [S-16], [S-17] |
| Drift recomputed on the same row after a late credit; unchanged by an on-time credit | verified live (#68) | [S-19], [S-24] |
| `session_id` null on Payment credits | verified live | [S-22] |
| `anchor_inbound_id` meta (`nip.inbound` path) | NOT verified live | staging never produced the event; code + tests |
| `anchor_money_received` push and email delivered | verified live (delivery status) | [S-19], [S-20] notification_logs |
| Push copy text | NOT verified live | code only (not stored) |
| Drift raised by the reconciler (`suspect`, then `open` on the next pass, diff updated on the same row) | verified live | [S-11], [S-12], [S-14], [S-15] |
| Admin drift list, filter and acknowledge API, all error codes | **SIMULATED** (local test client; no staging admin account) | [A-01] to [A-11] |
| Admin timestamps carry `+00:00` on Postgres | NOT verified live | code only |
