# Business onboarding captures (Task B3)

Live request and response pairs behind `docs/fe-integration-guide-business.md`.
Each `onboarding/NN-name.json` holds one call: `request` (method, path, JSON
or form fields, file sizes) and `response` (status, body). The guide cites
them as `[B3-NN]`.

## How they were made (2026-12-10)
- The real app ran under uvicorn on this branch (`feature/business-onboarding-api`),
  against a scratch Postgres migrated to head (`202612250002`) and a scratch Redis.
- `ENVIRONMENT=development` and `business_anchor_mode = fake`: every Anchor call
  went to `FakeAnchorBusinessClient`. **Nothing here was checked against Anchor.**
- `capture_onboarding.py` seeds two throwaway users straight into the database
  (an eligible tier 2 owner and a tier 1 user), mints their access tokens and
  then uses only the HTTP API. To re-derive every file, run it again:

```bash
BASE_URL=http://127.0.0.1:8031 python docs/fe-integration-captures/business/capture_onboarding.py
```

- Files `101-*` were made by the tier 1 user.
- `request_id` is removed from each body (it changes on every call).
- Tokens are never written.

## Placeholders
Every identity number in a request is a fake placeholder. None belongs to a real person:

| Field | Placeholder | Comes back as |
|---|---|---|
| owner BVN | `22200000011` | `****0011` |
| director BVN | `22200000022` | `****0022` |
| second owner BVN | `22200000033` | `****0033` |
| director NIN | `70000000099` | `****0099` |
| passport number | `A00000077` | `****0077` |
| TIN | `12345678` | `****5678` |
| RC number | `RC1234567` | `RC1234567` (not masked; it is public) |

Names (`Adaeze Verified`, `Bola Placeholder`, `Chidi Placeholder`), emails at
`placeholder.example` and `08000000000` are placeholders too. Ids and
timestamps are real values from the scratch run.

## Not from the API
`35-*` and `36-*` run after the script sets the business to `active` directly
in the database. In the product, the KYB and admin steps (Tasks B4 and B5) do
that, and they are not built yet.

# KYB captures (Task B4)

`kyb/NN-name.json`, cited as `[B4-NN]`, made on 2026-12-10 from
`feature/business-kyb-state` with `capture_kyb.py`, against the same scratch
Postgres (migrated to `202612250003`) and Redis.

- The fake Anchor business client keeps its state per process in development,
  so this script runs the real `app.main.app` **in its own process** through
  Starlette's `TestClient` (every middleware and route) instead of uvicorn.
- It seeds one throwaway owner per scenario. Each owner's BVN is a fresh
  placeholder of the form `2220000NNNN` (random last four), so it comes back as
  `****NNNN`. Passport `A00000077`, TIN and RC number as in the table above.
- The business description carries the fake's outcome marker,
  `[kyb:awaiting_documents]`, `[kyb:reenter_information]` or `[kyb:rejected]`.
- **Not from the API:** admin review (Task B5) is not built yet, so the script
  stands in for it. It sets the business to `in_review` and calls
  `BusinessKybService.send_to_anchor` directly. Everything after that, the
  owner's views and uploads, goes through the HTTP API.
- Files `0x` are the awaiting documents scenario, `51` reenter information, `61`
  the partner refusing.

```bash
python docs/fe-integration-captures/business/capture_kyb.py
```

# Admin review captures (Task B5)

`admin/NN-name.json`, cited as `[B5-NN]`, made on 2026-12-10 from
`feature/business-admin-review` with `capture_admin.py`, against the same
scratch Postgres (migrated to `202612250004`) and Redis, fake Anchor.

- Runs the real `app.main.app` in its own process through Starlette's
  `TestClient`, like the KYB captures (the fake keeps its state per process).
- **Admin sign in is not from the API.** Each admin row (compliance, a second
  compliance officer, support, super admin) is seeded in the database and given
  a real server side session through the app's own `AdminSessionStore`, the
  same code the login and 2FA routes call. Requests then carry the session and
  CSRF cookies plus `X-CSRF-Token`, as the console does. One compliance session
  is made with a stale second factor time to capture `STEP_UP_REQUIRED`.
- **The Celery send is not from a worker.** Approve queues
  `send_business_to_anchor` after its commit; there is no broker here, so the
  script records the queue call and runs the **same task** synchronously right
  after the call (`task.apply`). Captures after an approve show its result.
- **Screening matches are set in the database.** Screening runs in Task B6
  (not built), so the script sets an officer's `screening` to `possible_match`
  before the screening decision captures.
- Files `01` to `31` are admin calls; `101` to `104` and `171`, `172` are the
  owner's calls in the same run (changes requested, re upload, resubmit, view
  after the send; view after rejection, create again in the cooldown).
- Document downloads are binary: the capture keeps the status, the headers,
  the byte count and the SHA 256, not the file.
- Admin emails are `capture_<role>_xxxx@placeholder.example`; ids and times
  are real values from the scratch run. BVNs are `2220000NNNN` placeholders
  and come back as `****NNNN` only.

```bash
python docs/fe-integration-captures/business/capture_admin.py
```

# Business account captures (Task B7)

`account/NN-name.json`, cited as `[B7-NN]`, made on 2026-12-11 from
`feature/business-accounts` with `capture_account.py`, against a scratch
Postgres migrated to `202612250005` and a scratch Redis, fake Anchor.

- Runs the real `app.main.app` in its own process through Starlette's
  `TestClient`, like the KYB captures. Reuses `capture_kyb.py` for the owner,
  the business and the submit.
- **Not from the API:**
  - compliance's approval: the script calls `BusinessKybService.send_to_anchor`
    (as the KYB captures do), and the fake partner approves at once;
  - opening the account: the script runs `BusinessAccountService.open_due`,
    the step the 15 minute Celery sweep runs;
  - the money behind `05-account-with-balance`: a placeholder payer
    transaction and the ledger `credit` that the merchant QR payment (Task B8)
    will call. B8 is not built yet.
- Files `01` to `05` and `31` are the owner's calls; `21` is a second,
  unrelated eligible user asking for the owner's account.
- BVNs are `2220000NNNN` placeholders; the account number is the fake
  partner's random last 4.

```bash
python docs/fe-integration-captures/business/capture_account.py
```

# Merchant QR captures (Task B8)

`merchant/NN-name.json`, cited as `[B8-NN]`, made on 2026-12-11 from
`feature/business-merchant-qr` with `capture_merchant.py`, against a scratch
Postgres migrated to `202612250006` and a scratch Redis, fake Anchor (both the
money client and the business client).

- Runs the real `app.main.app` in its own process through Starlette's
  `TestClient`. Reuses `capture_kyb.py` and `capture_account.py` to reach an
  `active` business with an open account.
- **Not from the API:**
  - the business reaching `active` (as the B7 captures);
  - the payer's PIN token: minted in process with the PIN endpoint's own
    function; bearer and PIN tokens are written as `<placeholder>`;
  - `recipient_ref` (a signed JWT) is written as `PLACEHOLDER_RECIPIENT_REF`;
    the script used the real value between calls;
  - switches, the receive limit (`15`) and the frozen account (`16`, `17`):
    set in the database between calls, as an admin would;
  - `11` and `12`: the fake business client was told to answer PENDING, then
    settled; the script ran the sweep step Celery runs every minute.
- Every file is numbered in run order across the owner and the payer.
- In fake mode the payer's sandbox Anchor balance does not move (see Caveats
  in the guide).

```bash
python docs/fe-integration-captures/business/capture_merchant.py
```
