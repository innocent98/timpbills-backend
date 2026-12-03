# FE Integration Guide: money into the Timpbills bank account (Anchor phase 3), 2026-12-03

How money sent by bank transfer to a user's Timpbills account number (Providus Bank, held by Anchor) reaches their wallet, what the app shows, and what the admin console sees when the wallet and Anchor disagree.

> **Where the bodies come from.** Bodies marked `[S-NN]` are copied from captures of **staging** running the merged `develop` code (`51a135c`, PR #66), with the real Anchor sandbox behind it (files in `docs/fe-integration-captures/anchor-phase3-staging/`, see its README). The user is staging test user 1 from phase 2, whose Anchor account is `active`.
>
> **Known backend gap: money in is not credited yet.** On staging (2026-12-03) an inbound bank transfer to a user's account number arrived as an Anchor **Payment**. It was announced only by a `transaction.created` webhook [S-13], and no inbound transfer was created. The phase 3 backend (#66) credits only from `nip.inbound.completed` and the inbound transfer list, so **this money is not credited to the wallet**. It shows up only as a balance drift for admins [S-11]. A backend fix is pending. Until it ships, sections 4 and 5 describe what the backend writes once a credit happens, from code, and are **NOT verified live**.
>
> Every section built from code or tests instead of a live capture says **NOT verified live** and names the source file.
>
> Placeholders: tokens `PLACEHOLDER_TOKEN`, email `PLACEHOLDER_EMAIL_USER_1`, account numbers `PLACEHOLDER_10_DIGITS` (real value: 10 digits), the Dojah sandbox identity's name `PLACEHOLDER_SANDBOX_SURNAME PLACEHOLDER_SANDBOX_FIRST_NAME`, ids `PLACEHOLDER-...`. Request ids are real throwaways.

Backend: PR #66 (`51a135c`). SOP: `docs/sop/2026-12-03-anchor-phase3-money-in.md`. Phase 2 guide (account opening): `docs/fe-integration-guide-anchor-accounts.md`. Everything is behind `ANCHOR_ENABLED`: on for staging, **off in production** until phase 4.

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
[S-03] (before any money in). Amounts are naira strings with 2 decimals; never parse them as floats for display arithmetic.

## 4. The money-in transaction (history and receipt) **NOT verified live**
Source: `app/services/anchor_inbound_service.py:153-185` and `tests/services/test_anchor_inbound_service.py`. No live capture: the real inbound path (Anchor Payment plus `transaction.created`) is not credited by #66 yet (see the note at the top). The meta keys below may change when that fix lands.

A credit appears in `GET /api/v1/transactions` and `GET /api/v1/transactions/{reference}` as an ordinary successful row of **`type: "wallet_funding"`**. Identify a bank transfer into the account number by **`meta.funding_channel == "anchor_nip"`**, not by `type`. The keys the backend writes into `meta`:

| key | meaning | can it be null or empty? |
|---|---|---|
| `funding_channel` | always `"anchor_nip"` for this path | no |
| `sender_name` | sender's account name, as their bank sent it | yes (some banks send none) |
| `sender_bank` | sender's bank name | yes |
| `sender_account_masked` | last 4 digits only, e.g. `"****1234"` | yes (null when the bank sent fewer than 4 digits) |
| `session_id` | the NIP session id, for the user to quote to their bank | yes |
| `narration` | the sender's description, with digit runs redacted | can be `""` |
| `anchor_inbound_id` | Anchor's id for the transfer | no |
| `credit_source` | `webhook`, `replay` or `reconcile`: which backend path credited it (support use only, do not show) | no |

Traps:
- **The full sender account number is never sent.** Show `sender_account_masked` as is.
- When `sender_name` is empty, title the row "Money received". Card funding keeps "Wallet funding".
- `narration` and the transaction `description` can carry the same text. Show it once.

## 5. Push and email: `anchor_money_received` **NOT verified live**
Source: `app/services/notification_service.py:391-397` (push copy). The event name in the push data is `anchor_money_received`. Treat `wallet_funded` the same way: refresh the balance and history.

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

## 7. Admin console: balance drifts **NOT verified live (admin capture skipped by owner)**
For the admin web console, not the mobile app. Source: `app/services/admin_service.py:566-631`, `app/api/v1/endpoints/admin.py:535-585`, `tests/api/test_admin_anchor_drifts.py`. The admin API bodies were not captured: Adebayo skipped the admin capture ("Skip admin capture", 2026-12-03). The drift rows behind this API were raised live on staging [S-11], [S-12]: test user 1, Anchor 50,000 kobo against a mirror of 0, `suspect` at the 14:50 UTC run.

### List: `GET /api/v1/admin/anchor/drifts?status=&limit=20&offset=0`
Admin auth. `status` filter: `suspect`, `open`, `cleared` or `acknowledged`. `limit` from 1 to 100. Newest sighting first. Each item:
```json
{"id": "PLACEHOLDER-UUID", "user_id": "PLACEHOLDER-UUID", "user_email": "PLACEHOLDER_EMAIL", "status": "open", "anchor_available": "500.00", "mirror": "0.00", "diff": "500.00", "first_seen_at": "...", "last_seen_at": "...", "passes": 2, "note": null}
```
`diff` is Anchor minus the wallet, as a naira string. Positive means Anchor holds more than the wallet shows.

### Acknowledge: `POST /api/v1/admin/anchor/drifts/{drift_id}/acknowledge`
Admin auth plus the admin CSRF header. Body `{"note": "..."}`, 3 to 500 characters. It changes no money. Errors: **404 `DRIFT_NOT_FOUND`** (unknown or malformed id), **409 `DRIFT_NOT_OPEN`** (only `open` drifts can be acknowledged). Success returns `{"id", "status", "acknowledged_by", "acknowledged_at", "note"}`.

UX: label it "Acknowledge", never "Fix" or "Resolve". The balance is not corrected by this button. A drift that persists comes back as a new `suspect` row after it is acknowledged.

## 8. Backend-only behaviour the FE should know about
- **The Anchor webhook refuses anyone but Anchor.** A POST to `/api/v1/webhooks/anchor` from any other address gets 403 before the signature is checked, and nothing is stored. The FE never calls this endpoint; this is here so nobody "tests" money in by posting to it.
  ```json
  {"success": false, "data": null, "error": {"code": "FORBIDDEN_SOURCE", "message": "Source address not allowed", "details": null}, "request_id": "2065c074bfef488c8b481d9ae53ac9d4"}
  ```
  [S-06] (sent from a developer machine, unsigned; the staging DB showed no new row afterwards).
- **Anchor's own deliveries pass the allow-list.** Real deliveries from `18.133.55.102` were accepted behind the staging proxy (HTTP 200) and stored [S-13].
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
| `GET /wallet/virtual-account` 404 `NO_VIRTUAL_ACCOUNT` | verified live | [S-05] |
| `POST /wallet/virtual-account` 409 `WALLET_ON_ANCHOR` | verified live | [S-09] |
| Webhook from a non-Anchor address: 403 `FORBIDDEN_SOURCE`, nothing stored | verified live | [S-06] + DB check |
| Webhook from Anchor's own address passes the allow-list behind the staging proxy | verified live | [S-13], API log 200 from `18.133.55.102` |
| Reconciler runs every 5 minutes, backstop for every active account | verified live | [S-07], [S-08] |
| Money-in credit (`anchor_nip` transaction, meta keys) | NOT verified live, **backend gap** | inbound arrives as Payment + `transaction.created` [S-13], which #66 does not credit |
| `anchor_money_received` push and email | NOT verified live | code + tests |
| Drift raised by the reconciler (`suspect`, then `open` on the next pass, diff updated on the same row) | verified live | [S-11], [S-12], [S-14], [S-15] |
| Admin drift list and acknowledge API | NOT verified live (admin capture skipped by owner) | code + tests |
