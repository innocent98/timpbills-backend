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
