# FE integration guide: recent recipients and favourites (UI redesign gaps 1 and 2)

Backend PR: `feature/ui-recents-favourites`. Every body below is copied from `docs/captures/ui-recents-favourites/NN-*.json`, captured from the running app (local uvicorn, scratch Postgres + Redis, FAKE Anchor client) by `scripts/capture_ui_recents_favourites.py`. Tokens, ids, signed refs and seeded identity data are placeholders (`PLACEHOLDER-*`, `00000000-...`); the names and numbers are fake. This is a local capture, not a staging one. Anything not exercised live is marked **NOT LIVE**.

## What this is, in the app's terms
* **Recents** feed the "Recent" card on Send to Timpbills: the people the signed-in user sent money to, newest first, one row per person.
* **Favourites** are people and bank accounts the user saved (Send, Favourites screen, the star on the success screen, "Save"). Two kinds: `timpbills` and `bank`. Max 50 per user.

All paths are under `/api/v1`. Every response uses the usual envelope `{ "success", "data", "error", "request_id" }`. Auth: `Authorization: Bearer <access token>`. No PIN token is needed for any of these calls (they move no money). `/transfers/p2p/recents` sits under `/transfers`, so it also answers `426 APP_UPDATE_REQUIRED` to a build below the minimum (send `X-App-Version` and `X-App-Platform` as on the other transfer routes). `/favourites` has no build gate.

## 1. GET /transfers/p2p/recents?limit=10
`limit` 1 to 50, default 10. The `/transfers` router is gated per user like the other transfer routes (a user outside the Anchor rollout gets the same 503 `PAYMENTS_UNAVAILABLE` as on every transfer route; **NOT LIVE**, shared dependency, covered by the existing rollout tests).

Real response (capture `02-recents`, status 200). Ada was sent to twice in the seed history; she appears once, newest first:
```json
{
  "success": true,
  "data": {
    "recipients": [
      {
        "recipient_ref": "PLACEHOLDER-RECIPIENT-REF",
        "name": "Ada Chinwe Obi",
        "phone_masked": "800 *** 0011",
        "account_number": "9000000011",
        "last_sent_at": "2026-12-08T18:17:51.260574Z"
      },
      {
        "recipient_ref": "PLACEHOLDER-RECIPIENT-REF",
        "name": "Kemi Bakare",
        "phone_masked": "800 *** 0013",
        "account_number": "9000000013",
        "last_sent_at": "2026-12-07T18:17:51.260574Z"
      },
      {
        "recipient_ref": "PLACEHOLDER-RECIPIENT-REF",
        "name": "Bayo Eze",
        "phone_masked": "800 *** 0012",
        "account_number": "9000000012",
        "last_sent_at": "2026-12-06T18:17:51.260574Z"
      }
    ]
  },
  "error": null,
  "request_id": "2fcb71e14fc1485eaf98b30cf9f71144"
}
```
* `recipient_ref` is a fresh signed token bound to this user, valid **600 seconds** (same as a lookup). It is accepted by `POST /transfers/p2p` as `recipient_ref` with no lookup first. **NOT LIVE** over HTTP (the fake Anchor balances live inside the server process, so the capture script cannot fund a send); covered by the automated test `test_real_send_then_recents_ref_sends_again`, which sends through the real endpoint, reads recents, and sends again with the recents ref. If the send answers `400 RECIPIENT_EXPIRED` (the screen sat open more than 10 minutes), reload recents or do a lookup.
* `phone_masked` is `"800 *** 0011"`: the three digits after `+234`, then the last four. Never the full number. Show it as is.
* `account_number` is the person's Timpbills account number. The type is nullable but recents always carries it.
* `last_sent_at` is UTC ISO 8601.
* Left out of the list: failed sends, bank transfers, and anyone who can no longer receive (deleted, inactive, no active Timpbills account, outside the rollout). Pending and processing sends count.
* Empty list: `{"recipients": []}`. Hide the card when it is empty.

`?limit=1` (capture `03-recents-limit-1`) returns the first row only. Out of range answers 422 (captures `04-recents-limit-0`, `05-recents-limit-51`):
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Validation failed",
    "details": [
      {
        "type": "greater_than_equal",
        "loc": [
          "query",
          "limit"
        ],
        "msg": "Input should be greater than or equal to 1",
        "input": "0",
        "ctx": {
          "ge": 1
        }
      }
    ]
  },
  "request_id": "fb418477dee2452f986eeedcc100596d"
}
```
Without a token (capture `01-recents-no-token`, status 401):
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "UNAUTHORIZED",
    "message": "Missing credentials",
    "details": null
  },
  "request_id": "3a8f0b7d9f6545fbb9fa889ef995f4a0"
}
```

After the first person is deleted, recents drops her (capture `18-recents-after-person-deleted`):
```json
{
  "success": true,
  "data": {
    "recipients": [
      {
        "recipient_ref": "PLACEHOLDER-RECIPIENT-REF",
        "name": "Kemi Bakare",
        "phone_masked": "800 *** 0013",
        "account_number": "9000000013",
        "last_sent_at": "2026-12-07T18:17:51.260574Z"
      },
      {
        "recipient_ref": "PLACEHOLDER-RECIPIENT-REF",
        "name": "Bayo Eze",
        "phone_masked": "800 *** 0012",
        "account_number": "9000000012",
        "last_sent_at": "2026-12-06T18:17:51.260574Z"
      }
    ]
  },
  "error": null,
  "request_id": "fbbffef93dd2485cb2a54fb5f57c7ecf"
}
```

## 2. Favourites
### Shape of one favourite
Every favourite carries the same seven keys. Keys that do not apply are present and `null`, never absent:

| key | timpbills | bank |
|---|---|---|
| `id` | uuid string | uuid string |
| `kind` | `"timpbills"` | `"bank"` |
| `name` | full verified name, read live | the label saved |
| `account_number` | **masked** (`"******0011"`), for display only; **null** if the person can no longer receive | the full 10 digit account number |
| `bank_code` | null | Anchor bank code, e.g. `"000013"` |
| `bank_name` | null | from our bank list; null only if the list was unavailable at save time |
| `recipient_ref` | fresh signed ref (600 s), **null** if the person can no longer receive | null |

Trap: a Timpbills favourite's `account_number` is masked on purpose (a favourite is added from a lookup, which never reveals the number). Show it as text, never use it as a payee; send with `recipient_ref`. Recents carry the full number because the user already paid that person.

Field-nesting trap: `recipient_ref` is on a favourite only for `timpbills`, and it is minted on every list/add call. Do not store it. The id used for DELETE is `id`, never the ref.

### GET /favourites
Empty (capture `06-fav-list-empty`):
```json
{
  "success": true,
  "data": {
    "favourites": []
  },
  "error": null,
  "request_id": "0f0985ab20c04388bc5e93538f90a2bf"
}
```
After saving two bank accounts and one person (capture `17-fav-list`), newest first:
```json
{
  "success": true,
  "data": {
    "favourites": [
      {
        "id": "fd3b6d20-c16d-4584-805e-8fcdbbc06452",
        "kind": "bank",
        "name": "TEST ACCOUNT NAME",
        "account_number": "0123456789",
        "bank_code": "000014",
        "bank_name": "ACCESS BANK",
        "recipient_ref": null
      },
      {
        "id": "29695a2a-bd55-4830-b1b8-833727f30f58",
        "kind": "bank",
        "name": "KEMI BAKARE STORES",
        "account_number": "3003386977",
        "bank_code": "000013",
        "bank_name": "GTBANK PLC",
        "recipient_ref": null
      },
      {
        "id": "e332ae82-8262-440f-b9ba-b402b47807c6",
        "kind": "timpbills",
        "name": "Ada Chinwe Obi",
        "account_number": "******0011",
        "bank_code": null,
        "bank_name": null,
        "recipient_ref": "PLACEHOLDER-RECIPIENT-REF"
      }
    ]
  },
  "error": null,
  "request_id": "ab5a060be06740529ae4b7f0d1a15846"
}
```
No token: 401, as in capture `07-fav-no-token`.

### POST /favourites, Timpbills person
Body (capture `08-fav-add-timpbills`): `recipient_ref` from a lookup, a bank resolve (route `timpbills`), a recents row, or a favourites row.
```json
{
  "kind": "timpbills",
  "recipient_ref": "PLACEHOLDER-RECIPIENT-REF"
}
```
Response, status 201 (a new favourite):
```json
{
  "success": true,
  "data": {
    "id": "e332ae82-8262-440f-b9ba-b402b47807c6",
    "kind": "timpbills",
    "name": "Ada Chinwe Obi",
    "account_number": "******0011",
    "bank_code": null,
    "bank_name": null,
    "recipient_ref": "PLACEHOLDER-RECIPIENT-REF"
  },
  "error": null,
  "request_id": "5e9b604bd9be480c8d652e05d7d0b9ae"
}
```
Saving the same person again answers **200** with the same `id` (capture `09-fav-add-timpbills-again`, status 200). Nothing is added. Treat 201 and 200 both as success.

### POST /favourites, bank account, typed
Body (capture `11-fav-add-bank`): `name` is the label to show. `bank_name` is never taken from the app; send only `account_number`, `bank_code`, `name`.
```json
{
  "kind": "bank",
  "account_number": "3003386977",
  "bank_code": "000013",
  "name": "KEMI BAKARE STORES"
}
```
Response, status 201:
```json
{
  "success": true,
  "data": {
    "id": "29695a2a-bd55-4830-b1b8-833727f30f58",
    "kind": "bank",
    "name": "KEMI BAKARE STORES",
    "account_number": "3003386977",
    "bank_code": "000013",
    "bank_name": "GTBANK PLC",
    "recipient_ref": null
  },
  "error": null,
  "request_id": "4356e0a0594e458693347c945c16c73f"
}
```
Saving the same account at the same bank again answers 200 and the **first** saved name stays (capture `12-fav-add-bank-again`, sent with the name "A different label", status 200):
```json
{
  "success": true,
  "data": {
    "id": "29695a2a-bd55-4830-b1b8-833727f30f58",
    "kind": "bank",
    "name": "KEMI BAKARE STORES",
    "account_number": "3003386977",
    "bank_code": "000013",
    "bank_name": "GTBANK PLC",
    "recipient_ref": null
  },
  "error": null,
  "request_id": "4b5b76e84f464ce7bbb3ab4426e0f3cb"
}
```
The same account number at a different bank is a separate favourite.

### POST /favourites, bank account, from a resolve (preferred after a send)
Take the `beneficiary_ref` of `POST /transfers/bank/resolve` (capture `15-bank-resolve`) and post it alone. The name, bank and number then come from the resolved account, not from the app (capture `16-fav-add-bank-from-beneficiary-ref`):
```json
{
  "kind": "bank",
  "beneficiary_ref": "PLACEHOLDER-BENEFICIARY-REF"
}
```
```json
{
  "success": true,
  "data": {
    "id": "fd3b6d20-c16d-4584-805e-8fcdbbc06452",
    "kind": "bank",
    "name": "TEST ACCOUNT NAME",
    "account_number": "0123456789",
    "bank_code": "000014",
    "bank_name": "ACCESS BANK",
    "recipient_ref": null
  },
  "error": null,
  "request_id": "9a72e0ed87e0431da61a30c5e76a7918"
}
```
The `beneficiary_ref` lives 600 seconds and only works for the user it was issued to. If resolve answers `route: "timpbills"` (a Timpbills account number typed in "To bank"), save it as kind `timpbills` with that `recipient_ref`, not as a bank favourite. **NOT LIVE**: the capture's resolve returned the bank route.

### DELETE /favourites/{id}
Real response (capture `22-fav-delete`, status 200):
```json
{
  "success": true,
  "data": {
    "id": "e332ae82-8262-440f-b9ba-b402b47807c6",
    "deleted": true
  },
  "error": null,
  "request_id": "75acc676578e4aeda5ff3d52e019b8e7"
}
```
Deleting again, deleting a garbage id and deleting someone else's id all answer the same 404 (captures `23-fav-delete-again`, `24-fav-delete-garbage-id`):
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "FAVOURITE_NOT_FOUND",
    "message": "Favourite not found.",
    "details": null
  },
  "request_id": "32ee596c7db44dccb50a9e7f8cd10663"
}
```

## 3. A favourite whose person can no longer receive
When the person is deleted, inactive, off Timpbills or outside the rollout, the favourite is kept but neutral (capture `19-fav-list-person-unreachable`): the person row in the list becomes
```json
{
  "kind": "timpbills",
  "name": "Timpbills user",
  "account_number": null,
  "bank_code": null,
  "bank_name": null,
  "recipient_ref": null
}
```
(`id` omitted here; the real row, with its `id`, is in the capture.) **UX instruction:** render a row with `recipient_ref == null` as unavailable (greyed, "Not available"), disable tapping it to send, and keep the delete action. Never show the stale name from your own cache.

Adding a person who has become unreachable answers 404 with the neutral code (capture `20-fav-add-timpbills-person-unreachable`):
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECIPIENT_NOT_FOUND",
    "message": "We could not find a Timpbills account that can receive money with these details.",
    "details": null
  },
  "request_id": "60b75b9876134e089fa5e1fca95433a5"
}
```

## 4. Errors the app must handle
| Case | Status | `error.code` | `error.message` (exact, from captures) | Capture |
|---|---|---|---|---|
| No / bad token | 401 | `UNAUTHORIZED` | `Missing credentials` | `01`, `07` |
| Timpbills `recipient_ref` expired, malformed or issued to another user | 400 | `RECIPIENT_EXPIRED` | `Search for the person again.` | `10-fav-add-timpbills-bad-ref` |
| Person cannot receive, or is the caller | 404 | `RECIPIENT_NOT_FOUND` | `We could not find a Timpbills account that can receive money with these details.` | `20` |
| `beneficiary_ref` expired, malformed or issued to another user | 400 | `BENEFICIARY_EXPIRED` | `Check the account again.` | `21-fav-add-bank-bad-beneficiary-ref` |
| Typed bank code not in our bank list | 422 | `BANK_NOT_SUPPORTED` | `This bank is not supported.` | `13-fav-add-bank-unknown-bank` |
| Bad body (kind, 10 digit number, name 1 to 120 chars, missing fields, mixed fields) | 422 | `VALIDATION_ERROR` | `Validation failed`, with `details` | `14-fav-add-bank-bad-body` |
| Already 50 favourites | 409 | `FAVOURITES_LIMIT` | `You can save up to 50 favourites. Remove one to add another.` | `25-fav-add-at-limit` |
| Unknown / foreign / malformed favourite id on DELETE | 404 | `FAVOURITE_NOT_FOUND` | `Favourite not found.` | `23`, `24` |

Bodies of the 404 `RECIPIENT_NOT_FOUND`, the 400s and the 409:
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECIPIENT_NOT_FOUND",
    "message": "We could not find a Timpbills account that can receive money with these details.",
    "details": null
  },
  "request_id": "60b75b9876134e089fa5e1fca95433a5"
}
```
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "BENEFICIARY_EXPIRED",
    "message": "Check the account again.",
    "details": null
  },
  "request_id": "a14748722d8d48628e1654f7b9467ae4"
}
```
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "FAVOURITES_LIMIT",
    "message": "You can save up to 50 favourites. Remove one to add another.",
    "details": null
  },
  "request_id": "1203530da46a44fd92e42ef1d1a708aa"
}
```
Validation 422 (capture `14`):
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Validation failed",
    "details": [
      {
        "type": "value_error",
        "loc": [
          "body",
          "account_number"
        ],
        "msg": "Value error, account number must be 10 digits",
        "ctx": {
          "error": {}
        }
      }
    ]
  },
  "request_id": "74d8c67937ed458b8319bcabe34403d3"
}
```
Unknown bank (capture `13`):
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "BANK_NOT_SUPPORTED",
    "message": "This bank is not supported.",
    "details": null
  },
  "request_id": "6cc9401d741f439588a4fa76a8034d77"
}
```
The ref error for a Timpbills favourite (capture `10`):
```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "RECIPIENT_EXPIRED",
    "message": "Search for the person again.",
    "details": null
  },
  "request_id": "9fc9d2644d374360ad21ec38b8a82ab7"
}
```

## 5. UX consequences to surface
* A saved name is the label the owner chose (bank) or the person's current verified name (Timpbills). It can change under the user for Timpbills favourites; that is intended.
* Saving something already saved is not an error. The first label wins; do not tell the user the name was updated.
* At 50 favourites the app must show the 409 message and offer removal, not retry.
* A Timpbills favourite that goes neutral is permanent until deleted by the user; the person is not coming back to that row if their account is anonymised (the row is purged then).
* Recents and favourites are private to the signed-in user and are never shown to the other person.
* Refs expire in 10 minutes: reload recents/favourites when the Send screen opens, and on `RECIPIENT_EXPIRED` reload once before showing an error.

## 6. Verification table
| Behaviour | Verified |
|---|---|
| Recents shape, ordering, one row per person, limit bounds, 401 | live (local, captures 01 to 05) |
| Recents drops an unreachable person | live (capture 18) |
| Recents ref works for `POST /transfers/p2p` without a lookup | automated test only, **NOT LIVE** |
| Favourite add (timpbills, bank typed, bank from resolve), idempotent 200, delete, 404s | live (captures 08 to 25) |
| Neutral favourite for an unreachable person | live (capture 19, 20) |
| 50 cap | live (capture 25, filler rows seeded straight into the DB) |
| Timpbills number typed in "To bank" saved as kind timpbills | **NOT LIVE** (rule from the resolve route; the fake resolve returned the bank route) |
| Rollout gate 503 on recents | **NOT LIVE** (shared dependency; existing rollout tests) |
| Seed history | the caller's `p2p_sent` rows and book transfers were inserted directly into the scratch DB with the columns the send writes; every endpoint response is real |
