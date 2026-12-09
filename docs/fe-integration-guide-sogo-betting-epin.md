# FE integration guide: betting funding (Sogo)

> **Status of the evidence.** Two capture sets, both from the real API:
> - **Staging against the real Sogo sandbox** (`docs/captures/betting-staging/NN-*.json`, `scripts/capture_betting_staging.py`, 2026-12-09, staging test user, one ₦100 sandbox order). Cited as `stg-NN`. This is the authority for the happy path: services, providers, config, verify, fund, replay, the order reaching `success`, recent, wallet, and the `dob_missing` refusal.
> - **Local app with the fake Sogo client** (`docs/captures/betting/NN-*.json`, `scripts/capture_betting.py`). Cited as a bare number. Still used for the error cases the sandbox run did not exercise (limits, PIN token, idempotency conflict, webhook signature, refund). Each is marked inline.
>
> The **ePIN (recharge cards)** section is not written yet: that slice is not built. This file will gain it.
>
> Identity, account ids, tokens and PINs in the captures are placeholders. `ACCT-PLACEHOLDER-8` stands for an 8-character betting account id.

## 1. What the feature is

The user picks a betting site (Bet9ja, SportyBet, BetKing, 1xBet, NairaBet, Betway or one of eight more), types their betting account id, sees **the account holder's name**, enters an amount and a PIN, and the money moves from the wallet to that betting account. There is no fee (`fee` is `"0"`). The betting site credits the account within a minute or two, not instantly.

Behind a server flag. When the flag is off, `GET /bills/services` does **not** list `"betting"` and every betting endpoint answers 503 `SERVICE_UNAVAILABLE`. Hide the tile when `"betting"` is missing from `enabled`.

**Under-18s.** The server hides `"betting"` from `enabled` for a user whose date of birth says under 18, and refuses every call. The date of birth cannot be changed after the user is verified: `PATCH /auth/me` answers 409 `DATE_OF_BIRTH_LOCKED` ("Your date of birth cannot be changed after verification. Contact support.", capture `07`). A user with **no date of birth** sees the tile but verify refuses with `reason: "dob_missing"`: send them to add it.

## 2. Endpoints (all under `/api/v1`, all need the normal `Authorization: Bearer` header)

| Method and path | Extra headers | Purpose |
|---|---|---|
| `GET /bills/services` | | `data.enabled` includes `"betting"` when on |
| `GET /bills/betting/providers` | | the 14 sites, six featured first |
| `GET /bills/betting/config` | | limits, quick amounts, notices |
| `POST /bills/betting/verify` | | look up the account holder |
| `POST /bills/betting` | `X-Pin-Token`, `Idempotency-Key` | fund |
| `GET /bills/betting/recent` | | last five accounts funded |
| `GET /transactions/{reference}` | | poll the result |

### 2.1 Services list (`01-off-services`, `03-on-services`)

```json
{ "enabled": [] }
```
flag off. With the flag on and an adult user:
```json
{ "enabled": ["betting"] }
```
On staging (`stg-02`) it is `{"enabled": ["showmax", "waec", "jamb", "gift_card", "betting"]}`: look for `"betting"` among the others.

### 2.2 Providers (`04-providers`)

```json
{"success": true, "data": {"providers": [
  {"slug": "bet9ja", "name": "Bet9ja", "init": "BE"},
  {"slug": "sportybet", "name": "SportyBet", "init": "SP"},
  {"slug": "betking", "name": "BetKing", "init": "BE"},
  {"slug": "1xbet", "name": "1xBet", "init": "1X"},
  {"slug": "nairabet", "name": "NairaBet", "init": "NA"},
  {"slug": "betway", "name": "Betway", "init": "BE"},
  {"slug": "bangbet", "name": "BangBet", "init": "BA"}, "... 7 more, alphabetical"
]}}
```
The first six are the featured tiles, in order; the rest follow alphabetically ("More sites"). `init` is a two-letter fallback for a missing logo. MSport is not available. The list can be narrowed by the server, so never hard-code it.

### 2.3 Config (`05-config`)

```json
{"success": true, "data": {"min_amount": "100", "max_amount": "50000", "quick_amounts": [500, 1000, 2000, 5000], "fee": "0", "age_notice": "18+", "play_note": "Play for fun and only stake what you can afford to lose."}}
```
Show `age_notice` and `play_note` on the screen. `min_amount` here is the floor for every account; a specific account can have a higher floor (see verify).

### 2.4 Verify the account (`stg-05`)

Request `{"provider": "bet9ja", "account_id": "ACCT-PLACEHOLDER-8"}`. Response 200 from staging against the real Sogo sandbox:
```json
{"success": true, "data": {"provider": "bet9ja", "account_id": "ACCT-PLACEHOLDER-8", "account_name": "Sandbox Account", "min_amount": null}}
```
Show `account_name` and ask the user to confirm it is theirs. `"Sandbox Account"` is the name **Sogo's sandbox** returns for every test account; production returns the real holder name in the same field.

**`min_amount` can be `null`** (it is, on the real sandbox; the fake client sent `"100"`). Null means the site set no higher floor: use `config.min_amount`. When it is a string, use the larger of the two.

A successful verify is remembered by the server for **15 minutes**, per user, site and account. The purchase refuses without it. If the user waits longer, call verify again silently before funding.

Verify errors (all captured, `error` object only):

| Capture | Status | `code` | `message` | FE action |
|---|---|---|---|---|
| `08` | 400 | `UNKNOWN_BETTING_PROVIDER` | `This betting site is not available.` | refresh providers |
| `09` | 422 | `BETTING_ACCOUNT_INVALID` | `Enter a valid betting account ID.` | wrong shape (3 to 30 letters or digits): inline field error |
| `stg-06` | 422 | `BETTING_ACCOUNT_INVALID` | `We could not find that account. Check the ID and the site.` | inline field error (real sandbox: an id ending `0000`) |
| `stg-00` | 422 | `BETTING_LIMIT` | `Add your date of birth to use betting.` (`details.reason: "dob_missing"`) | send the user to add their date of birth (real staging user with none set) |

The age check runs **before** the account lookup: a user with no date of birth gets `dob_missing` for every account id, valid or not.

Also possible, **not captured**: `BETTING_LIMIT` with `details.reason` `underage` or `account_age` (verify refuses accounts under 24 hours old, so names cannot be looked up early), and 503 `BETTING_PROVIDER_UNAVAILABLE` ("Betting funding is temporarily unavailable. Try again shortly.") when Sogo cannot answer. Both come from tested code paths (`tests/api/test_betting.py`), shape identical to the other errors.

### 2.5 Fund (`stg-07`)

Headers: `X-Pin-Token` (from `POST /auth/pin/verify`) and a fresh `Idempotency-Key` per attempt. Body:
```json
{"provider": "bet9ja", "account_id": "ACCT-PLACEHOLDER-8", "amount": "100", "expected_amount": "100"}
```
`amount` must be a whole number of naira. `expected_amount` is `amount` plus `fee` (the fee is 0 today, but send what you showed the user). Response 200:
```json
{"success": true, "data": {"reference": "REFERENCE-PLACEHOLDER-1", "status": "processing", "amount": "100.00", "fee": "0.00", "provider_name": "Bet9ja", "account_id_masked": "****1234", "account_name": "Sandbox Account"}}
```
**`status` is always `"processing"` here.** Never show "funded" from this response.

Replaying the same `Idempotency-Key` with the same body (`stg-08`, real staging) returns the same 200 and the same `reference`, with no second charge. The same key with a different body (`15`) is 409 `IDEMPOTENCY_CONFLICT`.

Fund errors:

| Capture | Status | `code` | `message` | FE action |
|---|---|---|---|---|
| `11` | 409 | `BETTING_ACCOUNT_NOT_VERIFIED` | `Check the account again before you fund it.` | re-run verify, then retry |
| `16` | 409 | `PRICE_CHANGED` | `The total has changed. Please review it.` (`details.current_amount: "1000.00"`) | show the new total |
| `17` | 401 | `PIN_TOKEN_REQUIRED` | `Missing X-Pin-Token` | ask for the PIN |
| `18` | 422 | `BETTING_LIMIT` | `The amount is below the minimum for this account.` (`details: {"reason": "min_amount", "limit": "100"}`) | show the limit |
| `19` | 422 | `BETTING_LIMIT` | `This is above the most you can fund in one go.` (`details: {"reason": "per_tx", "limit": "50000"}`) | show the limit |
| `20` | 422 | `VALIDATION_ERROR` | `Validation failed` (list under `details`) | the amount had kopo; the input only allows whole naira |

Also possible, **not captured live** (covered by `tests/api/test_betting.py`): 402 `INSUFFICIENT_BALANCE`; 409 `BETTING_PURCHASE_IN_PROGRESS` ("Another betting funding is in progress. Try again in a moment."); 503 `BETTING_PROVIDER_UNAVAILABLE`; `BETTING_LIMIT` with `details.reason` of `daily_amount`, `daily_count`, `account_age`, `daily_total`, `underage`, `dob_missing`.

`BETTING_LIMIT.details.reason` values and the copy to show:

| `reason` | Meaning | Show |
|---|---|---|
| `min_amount` | below the floor (`details.limit`) | "Minimum is ₦{limit}" |
| `per_tx` | above ₦50,000 | "Maximum per funding is ₦{limit}" |
| `daily_amount` | over ₦100,000 in 24 h | "You have reached today's betting limit" |
| `daily_count` | 10 fundings in 24 h | "You have reached today's number of fundings" |
| `account_age` | account under 24 h old | "Betting opens 24 hours after you join" |
| `daily_total` | the shared daily sending limit (betting counts with transfers) | "This would take you over your daily sending limit" |
| `underage`, `dob_missing` | age rule | "Betting is for people aged 18 and over" / "Add your date of birth" |

### 2.6 Recent accounts (`21-recent`)

```json
{"success": true, "data": {"recent": [{"provider": "bet9ja", "provider_name": "Bet9ja", "account_id": "ACCT-PLACEHOLDER-8", "account_name": "Sandbox Account"}]}}
```
Up to five distinct accounts, newest first, from this user's own fundings. The full id is returned because it is the user's own list. Selecting one still needs a fresh verify before funding. Empty (`06`): `{"recent": []}`.

## 3. State machine and polling

The transaction (`GET /transactions/{reference}`) goes `processing` then `success` or `failed`.

| `status` | Meaning | FE |
|---|---|---|
| `processing` (`22`) | money taken, the site has not confirmed | show "Funding in progress" |
| `success` (`stg-10`, real sandbox; also `26`) | the betting site confirmed | show "Funded" |
| `failed` (`30`) | not funded, money returned | show "Not funded, your money is back"; `meta.refunded_amount` and `meta.refund_reference` are set |

On the real sandbox the ₦100 order was already `success` at the first poll, a few seconds after the `processing` answer. Do not rely on that speed in production: keep the polling below.

Poll `GET /transactions/{reference}` every 5 seconds for the first minute, then every 15 seconds, and stop after 10 minutes: show "Still processing, we will notify you" and send them to history. A push `Betting account funded` arrives on success. The server also checks every 2 minutes and settles stuck orders, so the user never needs to retry; **never let them fund again to "fix" a processing order**, it would be a second charge.

Transaction `type` is `betting_funding`. Useful `meta` keys: `bet_provider`, `bet_provider_label`, `account_name`, `account_id_masked`, `account_id`, `sogo_status`. Ignore the `sogo_*` keys and `paid_from` (`"anchor"` on staging) otherwise. A customer never sees `aml_flags` or `account_fp` (confirmed absent in `22`, `26`, `30` and in the real staging `stg-10`).

Real staging `stg-10` (trimmed to `data`):
```json
{"reference": "REFERENCE-PLACEHOLDER-1", "type": "betting_funding", "status": "success", "amount": "100.00", "fee": "0.00", "currency": "NGN", "created_at": "2026-12-09T21:58:37.323790Z", "meta": {"provider": "sogo", "paid_from": "anchor", "account_id": "ACCT-PLACEHOLDER-8", "service_id": "betting", "sogo_status": "completed", "account_name": "Sandbox Account", "bet_provider": "bet9ja", "sogo_reference": "SBX7DSZR8JXTUZS", "account_id_masked": "****1234", "sogo_acknowledged": true, "bet_provider_label": "Bet9ja", "sogo_idempotency_key": "b0a0e937-7a04-577e-a240-c1fb675cb6c1"}}
```

## 4. Field-nesting and shape traps

- `account_id` is the **full** id in verify, recent and in the transaction `meta`; the purchase response has only `account_id_masked`. Use the masked form on receipts and shared screens.
- `verify.min_amount` is **`null` or a whole-naira string**: null on the real sandbox (`stg-05`). Treat null as "no extra floor".
- Money values are strings. `amount` and `fee` in the purchase response are `"100.00"`; `config.min_amount` and `max_amount` are whole-naira strings `"100"`; `config.fee` is `"0"`. Parse as decimals, never compare as strings. `quick_amounts` are JSON **numbers**.
- A permanent Sogo refusal after the debit still returns **200** with `status: "failed"` and the money back (covered by tests, not captured). Always read `status`.
- Error `message` strings are written for the user and safe to show.

## 5. UX consequences to surface

- Show the **account holder name** and make the user confirm it. Funding the wrong account cannot be undone by us.
- After funding, say it can take a minute or two. Do not say "instant".
- Show `age_notice` ("18+") and `play_note` on the funding screen.
- Betting **counts toward the daily sending limit** shared with transfers: a user near the limit can be refused for betting with `daily_total`.
- A brand-new account cannot bet for 24 hours (`account_age`).
- A user with **no date of birth** sees the tile but every verify fails with `dob_missing` (real staging, `stg-00`): route them to the profile screen to add it, then return to the betting flow.

## 6. Verification table

| Behaviour | Verified live? |
|---|---|
| Flag off hides the tile and answers 503 (`01`, `02`) | yes, running app, real Postgres and Redis |
| Services, providers, config, recent bodies (`stg-02`, `stg-03`, `stg-04`, `stg-11`) | **yes, real staging** (fake-client set `04`, `05`, `06`, `21` matches except `enabled` lists more services) |
| Verify happy path and account not found (`stg-05`, `stg-06`) | **yes, real Sogo sandbox** (sandbox name `Sandbox Account`, `min_amount: null`) |
| Verify bad shape, unknown site (`08`, `09`) | yes, running app (refused before Sogo) |
| `dob_missing` refusal (`stg-00`) | **yes, real staging** |
| Fund returns `processing`, replay (`stg-07`, `stg-08`) | **yes, real staging**, one ₦100 sandbox order; wallet ₦774 to ₦674 (`stg-12`) |
| Order reaches `success` (`stg-10`) | **yes, real Sogo sandbox**, a few seconds after the fund. Whether the real webhook or the 2-minute sweep moved it cannot be seen from the API |
| Idempotency conflict (`15`) | yes, running app |
| PIN token, limits, whole-naira, not-verified errors (`11`, `16` to `20`) | yes, running app |
| Webhook completes the order, duplicate ignored (`24`, `25`, `26`) | yes, but the webhook body is **modelled on Sogo's OpenAPI, not a captured Sogo bills webhook** |
| Webhook failure refunds the wallet once (`29`, `30`, `31`) | same caveat; wallet balance in `31` shows the refund |
| Real Sogo sandbox: refunded and stuck outcomes | **not captured**: the refunded sandbox id (ends `0000`) is refused at our verify, so it cannot be funded; the stuck id (ends `9999`) was not run (it would sit `processing` until the 6-hour ops flag). Real bills webhook body still not captured (needs staging logs) |
| `INSUFFICIENT_BALANCE`, `BETTING_PURCHASE_IN_PROGRESS`, `BETTING_PROVIDER_UNAVAILABLE`, `daily_*`, `account_age`, `underage` bodies | **not captured**; covered by `tests/api/test_betting.py` |
| Push notification text | tested in code only, not seen on a device |
