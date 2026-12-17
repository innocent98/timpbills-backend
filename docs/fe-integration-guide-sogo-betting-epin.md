# FE integration guide: betting funding and recharge cards (Sogo)

Part 1 is betting funding. **Part 2 (recharge cards, ePIN) starts at the heading “Part 2” near the end.**

> **Status of the evidence.** Two capture sets, both from the real API:
> - **Staging against the real Sogo sandbox** (`docs/captures/betting-staging/NN-*.json`, `scripts/capture_betting_staging.py`, 2026-12-09, staging test user, one ₦100 sandbox order). Cited as `stg-NN`. This is the authority for the happy path: services, providers, config, verify, fund, replay, the order reaching `success`, recent, wallet, and the `dob_missing` refusal.
> - **Local app with the fake Sogo client** (`docs/captures/betting/NN-*.json`, `scripts/capture_betting.py`). Cited as a bare number. Still used for the error cases the sandbox run did not exercise (limits, PIN token, idempotency conflict, webhook signature, refund). Each is marked inline.
>
> The ePIN captures are in `docs/captures/epin/NN-*.json`, produced by `scripts/capture_epin.py` the same way (fake Sogo client, real app, real Postgres and Redis, real item encryption keys). Part 2 says the same about its own evidence.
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
**`logo_url` (added 2026-12-14).** Each provider now also carries `logo_url`: our own hosted logo, or `null` when we have no file for that site. Sogo sends no logos. Files ship for `sportybet`, `betking`, `1xbet`, `betway` and `livescorebet`; the other nine are `null` today. Never hard-code which ones have a logo. Captured from the running app with the fake providers (`docs/captures/service-logos/01-providers.json`, not staging):

```json
{"slug": "bet9ja", "name": "Bet9ja", "init": "BE", "logo_url": null}
{"slug": "sportybet", "name": "SportyBet", "init": "SP", "logo_url": "http://127.0.0.1:8029/static/betting-logos/sportybet.png?v=fb501ffa4c"}
```
The URL is public (no auth). `?v=` changes when the file changes. A missing file answers 404 `NOT_FOUND`. Show `init` while the image loads, when `logo_url` is null and when it fails. The older captures below predate the field.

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


---

# Part 2: Recharge cards (ePIN)

> **Evidence.** Bodies come from `docs/captures/epin/NN-*.json` (`scripts/capture_epin.py`): the running app, real Postgres and Redis, real AES-GCM sealing, **fake Sogo client** (a 1×1 placeholder WebP stands in for a card image; stock is a fixed table). It is not a Sogo sandbox or live capture. Image bytes are not stored in the captures: `18` and `19` record the status, headers, length and SHA-256 only.

## 7. What the feature is

One screen, two tabs.

- **Airtime PIN** (Sogo). The user picks a network (MTN, Glo, Airtel, 9mobile), a card value (₦100, ₦200, ₦500, ₦1,000) and a number of **packs**. One pack is **10 cards** of that value, so a ₦500 pack costs **₦5,000**. Up to 5 packs per order. After payment the user gets each pack as **one image** (a sealed sheet of 10 cards) that they view, save or share from the app. The card numbers are **inside the image**: the API never returns them as text.
- **Exam PIN** (VTPass, WAEC only today). This is the existing WAEC purchase behind the same screen. The PINs are **text**, read from the transaction detail exactly as before.

Not available: NECO and NABTEB. VTPass does not list them (checked 2026-12-09 on sandbox and production: `Service is Not Valid`). JAMB is not on this screen (it needs a profile check, keep using the JAMB flow).

Behind two server flags. `GET /bills/services` (`03`) lists `"epin"` for the airtime tab and `"waec"` for the exam tab; both missing means hide the screen. With both off (`01`, `02`) the catalogue is `{"tabs": [], "unavailable": []}`.

## 8. Endpoints (all under `/api/v1`)

### 8.1 Catalogue (`04-catalog`)

`GET /bills/epin/catalog`, bearer only. Response 200 (long arrays trimmed to the first and last item):
```json
{"success": true, "data": {"tabs": [
  {"id": "airtime", "label": "Airtime PIN", "delivery": "image",
   "networks": [
     {"slug": "mtn", "name": "MTN", "init": "MT", "values": [100, 200, 500, 1000]},
     "... glo, airtel ...",
     {"slug": "9mobile", "name": "9mobile", "init": "9M", "values": [100, 200, 500]}],
   "values": [100, 200, 500, 1000], "min_qty": 1, "max_qty": 5, "unit": "pack", "cards_per_pack": 10},
  {"id": "exam", "label": "Exam PIN", "delivery": "text",
   "items": [
     {"id": "waec:waecdirect", "name": "WAEC Result Checker PIN", "price": "900.00", "max_qty": 5},
     {"id": "waec-registration:waec-registraion", "name": "WAEC GCE Registration PIN", "price": "14450.00", "max_qty": 1}],
   "min_qty": 1, "max_qty": 5}],
 "unavailable": []}}
```
- A network's `values` lists only card values **in stock right now** (9mobile has no ₦1,000 packs in the capture). Stock is cached 60 seconds, so a value can still sell out between catalogue and purchase: handle `EPIN_OUT_OF_STOCK`.
- Airtime prices are **face value × 10 × quantity**: no fee, no discount shown. The airtime tab has no price field: compute `value × 10 × packs` and send it as `expected_amount`.
- Exam `price` is a **per-PIN** price (money string); total is `price × quantity`; use the item's own `max_qty`.
- `unavailable` names a tab (`"airtime"` or `"exam"`) that is on but whose provider could not answer; show it greyed out with "Try again shortly". A tab whose flag is off is just missing from `tabs`.
- The `"waec-registration:waec-registraion"` code really is spelled that way (it is VTPass's spelling). Treat `id` as opaque.

### 8.2 Buy (`11-buy-processing`)

`POST /bills/epin`. Headers: bearer, `X-Pin-Token`, fresh `Idempotency-Key`. Airtime body:
```json
{"tab": "airtime", "network": "mtn", "value": 500, "quantity": 2, "expected_amount": "10000"}
```
`expected_amount` is the total the user saw. Response 200:
```json
{"success": true, "data": {"reference": "202612091851TMPa0fed5EX35WJ2Y6V", "status": "processing", "total": "10000.00", "title": "MTN airtime PIN x2", "quantity": 2}}
```
**`status` is `"processing"` here, always.** The response never contains card data. Replaying the same key and body (`12`) returns the same 200 and reference with no second charge; the same key with a different body (`13`) is 409 `IDEMPOTENCY_CONFLICT`.

Exam body (`26`): `{"tab": "exam", "item_id": "waec:waecdirect", "quantity": 2, "expected_amount": "1800"}`. Response 200:
```json
{"success": true, "data": {"reference": "202612091851TMPa0fed58EW86SVXTX", "status": "success", "total": "1800.00", "title": "WAEC PIN x2", "quantity": 2}}
```
Same five fields. The exam purchase follows the existing WAEC rules (same errors, `status` may be `success` at once); read the PINs from `GET /transactions/{reference}` as the education guide says (`docs/fe-integration-guide-new-services.md`).

Buy errors (airtime):

| Capture | Status | `code` | `message` | FE action |
|---|---|---|---|---|
| `05` | 401 | `PIN_TOKEN_REQUIRED` | `Missing X-Pin-Token` | ask for the PIN |
| `06` | 422 | `INVALID_EPIN_REQUEST` | `Choose a card value.` | the value is not one of 100/200/500/1000 |
| `07` | 422 | `INVALID_EPIN_REQUEST` | `You can buy 1 to 5 packs at a time.` | clamp the stepper |
| `08` | 409 | `PRICE_CHANGED` | `The total has changed. Please review it.` (`details.current_amount: "10000.00"`) | show the new total |
| `09` | 409 | `EPIN_OUT_OF_STOCK` | `That card value is out of stock. Try a smaller pack or another value.` | refresh the catalogue |
| `10` | 422 | `EPIN_LIMIT` | `This is above the most you can buy in one order.` (`details: {"reason": "per_tx", "limit": "20000"}`) | show the limit |
| `27` | 400 | `UNKNOWN_EDUCATION_PRODUCT` | `Unknown exam product` | exam tab: `item_id` is not a WAEC item |

Also possible, **not captured live** (covered by `tests/api/test_epin.py`): 402 `INSUFFICIENT_BALANCE`; 409 `EPIN_PURCHASE_IN_PROGRESS` ("Another recharge card order is in progress. Try again in a moment."); 503 `EPIN_PROVIDER_UNAVAILABLE` ("Recharge cards are temporarily unavailable. Try again shortly."; nothing was charged); 503 `SERVICE_UNAVAILABLE` when the flag is off; `EPIN_LIMIT` with `details.reason` `daily_amount`, `daily_count`, `account_age`.

`EPIN_LIMIT.details.reason`:

| `reason` | Meaning | Show |
|---|---|---|
| `per_tx` | above ₦20,000 in one order (`details.limit`) | "Maximum per order is ₦{limit}" |
| `daily_amount` | over ₦50,000 in 24 h | "You have reached today's recharge card limit" |
| `daily_count` | 5 orders in 24 h | "You have reached today's number of orders" |
| `account_age` | account under 24 h old | "Recharge cards open 24 hours after you join" |

### 8.3 Pack image (`18-image-pack-0`)

`GET /bills/epin/{reference}/packs/{index}/image`, **bearer only** (no PIN, no idempotency key). `index` is 0-based, `0` to `quantity - 1`. Response 200 is the **raw image**, not JSON:

```
Content-Type: image/webp
Cache-Control: no-store
X-Content-Type-Options: nosniff
Content-Disposition: inline; filename="recharge-pack-1"
```
- Anything wrong is the **same** 404 (`15`, `20`, `21`): `{"success": false, "error": {"code": "NOT_FOUND", "message": "Not found"}}`. That covers an unknown reference, **someone else's order** (not captured live, covered by a test that fails if the owner check is removed), an index past the end, an order that has not succeeded yet (`15`), and a pack that cannot be opened. Do not tell the user "not yours"; treat 404 as "not ready or not found".
- No bearer is 401 `UNAUTHORIZED` (`22`).
- `no-store`: do **not** persist the bytes in a disk cache, a shared gallery or a log. Hold them in memory for the screen, and let the user save or share on purpose. On cold start, fetch again.
- Fetch with the auth header (an `<img src>` without headers will 401). Load each pack when the user opens it.

## 9. State machine and polling

`GET /transactions/{reference}` (`type: "epin"`). Two things move: `status` and `meta.packs_status`.

| `status` | `meta.packs_status` | Meaning | FE |
|---|---|---|---|
| `processing` (`14`) | absent | paid, Sogo has not confirmed | "Getting your cards" |
| `success` (`17`) | `delivered` | cards ready (`meta.pack_count` packs) | show the packs, fetch images |
| `success` | `pending` | paid and confirmed, images still being fetched (**not captured live**, covered by tests) | "Almost ready", keep polling |
| `success` | `ops_review` | images still missing after 24 h (**not captured live**) | "We are checking this for you, contact support"; the money is **not** refunded automatically |
| `failed` (`25`) | absent | not delivered, money returned; `meta.refunded_amount`, `meta.refund_reference` set | "Not delivered, your money is back" |

Poll every 5 seconds for the first minute, then every 15 seconds, stop after 10 minutes and say "Still processing, we will notify you". A push **Recharge cards ready** arrives when the packs are ready (tested in code only, not seen on a device). The server also settles stuck orders every 2 minutes, so the user never needs to retry. **Never let them buy again to "fix" a processing order**: it would be a second charge.

Useful `meta` keys: `title`, `network`, `network_name`, `denomination`, `quantity`, `pieces_per_pack`, `packs_status`, `pack_count`. Ignore `sogo_*`. The images and ciphertext are never in the transaction body (checked in `17`).

## 10. Field-nesting and shape traps

- Buy response uses `total` (money string `"10000.00"`); the transaction detail uses `amount` for the same number, and `fee` is always `"0.00"`.
- `quantity` means **packs** for airtime and **PINs** for exam. `value` is a JSON **number** in the request and the catalogue; `expected_amount`, `total`, `price` are strings.
- `status` is `success` on an order whose packs are still `pending`: read `packs_status` before showing cards.
- The exam tab returns **text PINs in the transaction detail**; the airtime tab returns **images from a separate endpoint**. Do not look for card numbers in JSON for airtime.
- `GET /bills/services` `enabled` contains `"epin"` (airtime) and `"waec"` (exam) separately.
- Error `message` strings are written for the user and safe to show.

## 11. UX consequences to surface

- **Say what a pack is** before payment: "1 pack = 10 cards of ₦500 = ₦5,000". The price looks large to anyone expecting a single card.
- **Cards are only as private as the screen.** Show a short "Anyone who sees these can use them" warning on the packs screen, and do not screenshot-share it for the user.
- Cards are **not refunded or replaced by us** once delivered. Tell the user to redeem them promptly and keep them safe. A card already redeemed by someone else is a support case.
- After payment, say it can take a minute or two. Do not say "instant".
- A user can see their cards again any time from history (bearer only, no PIN), as long as they are logged in. Do not ask for the PIN again, but do not cache the images to disk.
- A brand-new account cannot buy for 24 hours (`account_age`).
- Out of stock is normal for 9mobile ₦1,000: hide values that are missing from the catalogue instead of showing them disabled.

## 12. Verification table (Part 2)

| Behaviour | Verified live? |
|---|---|
| Flags off: empty catalogue, `enabled` empty (`01`, `02`) | yes, running app |
| Catalogue with airtime and exam tabs (`03`, `04`) | yes against the fake Sogo stock and the fake VTPass catalogue; real stock and prices come from Sogo and VTPass |
| Buy, replay, idempotency conflict (`11`, `12`, `13`) | yes, running app |
| PIN token, invalid value and quantity, price changed, out of stock, per-order limit (`05` to `10`) | yes, running app |
| Cards sealed at rest (AES-GCM, key id `k1`), not in meta, response or idempotency cache | yes in the capture run (real key); also unit tested |
| Webhook completes the order and packs show as delivered (`16`, `17`) | yes, but the webhook body is **modelled on Sogo's OpenAPI, not a captured Sogo bills webhook** |
| Image endpoint: 200 headers, bytes, 404s, 401 (`15`, `18` to `22`) | yes, running app; the bytes are a **placeholder 1×1 WebP**, not a real Sogo card sheet |
| Webhook failure refunds the wallet once (`23` to `25`, `28`) | same webhook caveat |
| Exam tab: WAEC buy and unknown product (`26`, `27`) | yes against the fake VTPass client |
| Real Sogo: stock shape, cards in the 201, download URL, card retention, refund after delivery | **not yet**; staging capture against the Sogo sandbox, and a first live purchase for real images |
| Pack fetch after a webhook with no cards (`packs_status: pending`, 24 h `ops_review`) | **not captured**; covered by `tests/workers/test_epin_tasks.py` |
| Someone else's order gives 404 | **not captured**; covered by `tests/api/test_epin.py` (mutation-checked) |
| `INSUFFICIENT_BALANCE`, `EPIN_PURCHASE_IN_PROGRESS`, `EPIN_PROVIDER_UNAVAILABLE`, daily and age limits | **not captured**; covered by `tests/api/test_epin.py` |
| Push notification text | tested in code only, not seen on a device |

## SportyBet: the returned `account_id` can differ from the one sent (2026-12-17)

For `sportybet`, a 10 digit phone number without the leading 0 is accepted and the 0 is added: send `7000000000` (placeholder), get `account_id: "07000000000"`. Do not compare the returned `account_id` with the typed text to decide whether the check is current. SportyBet also returns the number as `account_name`.

Not verified live through our endpoint (unit tests only). The need for the 0 was seen live at Sogo on 2026-12-17.
