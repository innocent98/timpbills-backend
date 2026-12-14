# FE integration guide: bank suggestion from an account number

**What it is:** while the user is on "Send to bank" and has typed 10 digits but picked no bank, ask the server which banks answer for that number and offer them as one tap choices. Picking a bank by hand keeps working exactly as before.

**Off by default.** Until an admin turns on `bank_suggest_enabled`, the endpoint answers `enabled: false` with an empty list, and the app shows the plain bank picker.

**All bodies below are real responses** from the app run locally with a scratch database and a **fake** bank provider (`scripts/capture_bank_suggest.py`, files in `docs/captures/bank-suggest/`). Nothing here is from staging or production. The fake names any account at any bank, so which banks appear is not evidence of anything. Signed refs are placeholders.

## Endpoint

`POST /api/v1/transfers/bank/suggest`, `Authorization: Bearer <access token>`, same gates as `bank/resolve`.

```json
{ "account_number": "8012345678" }
```

`account_number` is exactly 10 digits.

### Phone style number: wallets answer (`200`)

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "suggestions": [
      {
        "route": "bank",
        "bank_code": "100004",
        "bank_name": "OPAY",
        "logo_url": "http://127.0.0.1:8021/static/bank-logos/100004.png?v=e1ac31bdf3",
        "account_name": "TEST ACCOUNT NAME",
        "beneficiary_ref": "PLACEHOLDER-BENEFICIARY-REF",
        "expires_in": 600
      },
      {
        "route": "bank",
        "bank_code": "100033",
        "bank_name": "PALMPAY",
        "logo_url": "http://127.0.0.1:8021/static/bank-logos/100033.png?v=e754bdbee4",
        "account_name": "TEST ACCOUNT NAME",
        "beneficiary_ref": "PLACEHOLDER-BENEFICIARY-REF",
        "expires_in": 600
      },
      {
        "route": "bank",
        "bank_code": "090405",
        "bank_name": "ROLEZ MICROFINANCE BANK",
        "logo_url": "http://127.0.0.1:8021/static/bank-logos/090405.png?v=f928c0b6cd",
        "account_name": "TEST ACCOUNT NAME",
        "beneficiary_ref": "PLACEHOLDER-BENEFICIARY-REF",
        "expires_in": 600
      }
    ]
  },
  "error": null,
  "request_id": "1e83186d18f84b4bad138512a58053f3"
}
```

`bank_name` is the provider's own name for the code. `090405` is Moniepoint, but the sandbox list still calls it "ROLEZ MICROFINANCE BANK" (the run above copies that).

### Another Timpbills account (`200`)

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "suggestions": [
      {
        "route": "timpbills",
        "bank_code": "000023",
        "bank_name": "PROVIDUS BANK",
        "logo_url": "http://127.0.0.1:8021/static/bank-logos/000023.png?v=3c54c43208",
        "name": "Timpbills user",
        "recipient_ref": "PLACEHOLDER-RECIPIENT-REF",
        "expires_in": 600
      }
    ]
  },
  "error": null,
  "request_id": "c77f5893a8e14be3b0a9e3178a6b82ba"
}
```

### Switched off (`200`)

```json
{"success": true, "data": {"enabled": false, "suggestions": []}, "error": null, "request_id": "324c8a3ac5f14026af5e0c2bfe4c38ff"}
```

### Nothing to suggest (`200`)

The caller's own account number. The same shape comes back when no candidate bank knows the number.

```json
{"success": true, "data": {"enabled": true, "suggestions": []}, "error": null, "request_id": "85a8a9630b524c588cb4cb3cf0cd0bba"}
```

## Field traps

| Trap | Rule |
|---|---|
| `route` decides the other fields | `bank` has `account_name` + `beneficiary_ref`. `timpbills` has `name` + `recipient_ref`. The other pair is absent, not null |
| Holder name | `account_name` or `name`, by route |
| `logo_url` | **absent** here when we have no logo (on `GET /transfers/banks` it is present and `null`) |
| Refs | each row is the same shape `bank/resolve` returns, so picking one needs no second call. It dies after `expires_in` seconds: then ask again |
| `timpbills` route | send it through the free Timpbills flow, not the bank flow |

## Errors

| Status | `error.code` | `error.message` | What the app does |
|---|---|---|---|
| 401 | `UNAUTHORIZED` | `Missing credentials` | normal auth handling |
| 409 | `ACCOUNT_NOT_READY` | `Sending is not available on your account yet.` | hide suggestions |
| 422 | `VALIDATION_ERROR` | `Validation failed` (`details` is a list) | do not call until there are 10 digits |
| 429 | `LOOKUP_LIMIT` | `Too many searches. Please try again later.` | hide suggestions, keep the bank picker usable |
| 503 | `PAYMENTS_UNAVAILABLE` | `Payments are paused for a moment. No money left your account. Please try again shortly.` | hide suggestions |

**Suggestions are optional: never show an error for this call.** Fall back to the bank picker quietly.

## How often to call

* Once per 10 digit number, only while no bank is picked. Keep the answer for that screen until `expires_in` passes.
* Limits: 5 numbers a minute and 30 a day per user. Each name returned also counts against the lookup budget that `bank/resolve` uses, so wasteful calls make the manual name check run out too.
* Ten numbers that no bank knows, within an hour, turn suggestions off for that user for an hour.
* A call may take several seconds (up to 5 name checks). Show "Finding the bank..." and leave the bank picker tappable.

## What the user should understand

* A suggestion is a bank that answered to the number, not proof that it is the right person. Always show the holder name and keep the confirm step.

## Verification

| Behaviour | Status |
|---|---|
| Shapes and status codes above | verified live (local, **fake** bank provider) |
| Which banks a real number belongs to (accuracy) | **NOT VERIFIED**: the Anchor sandbox names any number, so only production can show it |
| Anchor price and rate limit for name checks | **UNKNOWN** |
| Response time with the real provider | **NOT LIVE** (8 second ceiling in code) |
| `200` with an empty list because no bank knew the number | **NOT LIVE** (the fake names every number): from `tests/api/test_bank_suggest.py` |
| Absolute `logo_url` host on staging or production | **NOT LIVE** (built from the request's public origin) |
| Behind a switched off Anchor rollout, or an old app build | **NOT CAPTURED**: same router level refusals as the other `/transfers/bank` calls |
