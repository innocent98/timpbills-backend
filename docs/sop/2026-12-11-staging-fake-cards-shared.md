# SOP: Shared staging fake cards and the fake card details route (2026-12-11)

> Status: **PR open to `develop`** on `fix/staging-fake-cards-shared`. Affects staging and
> the fake card client only (`ANCHOR_CARDS_FAKE=true`). Production cannot turn it on
> (boot refusal, unchanged) and has no fake details route. No migration.

## What shipped
- With `ANCHOR_CARDS_FAKE` on, the fake Anchor card client keeps its cards, balances,
  card transfers, payments and reveal tokens in **Redis**, so every gunicorn worker and
  Celery process sees the same fake cards and they survive restarts and redeploys.
- A card our `cards` table knows but Redis does not (made before this fix, or expired) is
  **rebuilt from its DB row** on first read: ACTIVE (PENDING if the row is still creating,
  INACTIVE if frozen or closing, CANCELLED if terminated), balance from `balance_cached`.
- New route `GET /api/v1/cards/fake-details` that answers what the app reads from Anchor's
  card details call (JSON:API `CardDetails`: `pan`, `cvv`, `expiryMonth`, `expiryYear`),
  for a live reveal token. The fake's `card_details_url()` now points at it.

## Why
Found live on staging 2026-12-11. The fake was an in-memory per process singleton.
Staging runs gunicorn with `WEB_CONCURRENCY=4` plus Celery, so a card created in one worker
did not exist in the others: `POST /cards/{id}/fund` hit 500 then 503
`CARD_PROVIDER_UNAVAILABLE` (`card_funding_service._fresh_card()` found no card). Every
restart also wiped all fake cards while the DB rows stayed. Separately, the fake's
`details_url` was `https://cards.fake-anchor.test/...`, a host that never resolves, so
"Show details" always failed in the app.

## How
- **Pluggable state** (`app/integrations/anchor/fake_cards_state.py`): `MemoryCardState`
  (plain dicts, the default) and `RedisCardState` (one Redis hash per map under
  `anchor:fakecards:*`, one 90 day TTL refreshed on every hash at each write, so a card
  never outlives its balance). The mixin's dict attributes
  (`_cards`, `_card_balances`, ...) are now views onto the state, so tests that poke them
  still work. Balance changes go through `add_balance` (`HINCRBY`, atomic across workers).
- **Selection** (`factory.select_anchor_card_client`): the dev rule still returns the one
  in-memory fake shared with the money fake. Otherwise `ANCHOR_CARDS_FAKE` returns
  `shared_fake_cards()`: `FakeAnchorClient(card_state=RedisCardState.from_url(REDIS_URL,
  rebuild=card_from_db))`, built once per process. Unit tests never need Redis: they run
  under the dev rule (memory) or pass a fakeredis client explicitly.
- **Ids** are random in shared mode (`fake-card-<hex>`), because a per process counter
  would collide across workers and restarts. Memory mode keeps the sequential ids tests
  read.
- **Reveal tokens** are stored only as their SHA-256 (`reveal:<sha256>`, 5 minute TTL),
  mapped to the card id. The fake details are derived from the card id (stable per card):
  16 digits, the card's BIN and `last4`; not a usable card.
- **Route gates** (`app/api/v1/endpoints/fake_card_details.py`): registered only when
  `ENVIRONMENT` is dev, test or staging (`include_fake_card_details`, included before the
  cards router so `/cards/{card_id}` does not swallow it); at request time 404 unless
  `ANCHOR_CARDS_FAKE` is on in one of those environments. Unauthenticated apart from the
  reveal token (the app calls `details_url` with only `Authorization: Bearer <token>`),
  rate limited 30/minute, `Cache-Control: no-store`. A plain `def` route (sync Redis and
  DB reads run in the threadpool). The fake logs `fake_card_details_url_not_https` when the
  shared fake's base URL is not https.
- **New setting** `API_PUBLIC_BASE_URL` (the API origin, no `/api/v1`); unset falls back to
  `SERVER_HOST`. The app only calls an https `details_url`.

Rejected: one shared Redis fake for the money side too (staging money is the real Anchor
sandbox, so only cards need sharing); a path token (`/fake-details/{token}`) as first
suggested (the app sends the token as a Bearer header to a fixed URL, so the route
matches that instead); refusing boot when `API_PUBLIC_BASE_URL` is unset (a missing value
would crash loop staging for a fake feature; it only breaks "Show details").

## What's involved
| Area | Files |
|---|---|
| Fake state | `app/integrations/anchor/fake_cards_state.py` (new), `app/integrations/anchor/fake_cards.py`, `app/integrations/anchor/fake.py` (`card_state` argument) |
| Selection | `app/integrations/anchor/factory.py` (`shared_fake_cards`) |
| Route | `app/api/v1/endpoints/fake_card_details.py` (new), `app/api/v1/api.py` |
| Config | `app/core/config.py` (`API_PUBLIC_BASE_URL`) |
| Tests | `tests/integrations/test_anchor_fake_cards_shared.py` (new, 12), `tests/api/test_cards.py` (+11 cases, reveal URL updated), `tests/integrations/test_anchor_fake_cards.py` (factory test updated) |
| Docs | `docs/fe-integration-guide-cards.md` (reveal section, new staging-only subsection, verification rows), captures `docs/captures/cards/95` to `98` |

## Verification
- Bounded card set: `test_anchor_fake_cards*.py`, `test_anchor_cards_client.py`,
  `test_card_{service,funding,freeze,reveal,admin,payments,settings}.py`, `tests/api/test_cards.py`,
  `tests/api/test_admin_cards.py`: all green (baseline 164 green on the 7 core files before
  the change; 2 expected updates: the details URL and the staging factory choice).
- The staging bug reproduced as a test: card made by one fake client, funded through
  `CardFundingService` with another on the same Redis server: `completed`, balance cached.
- Production: route not registered for `production`/`prod`/`live`; 404 at runtime with the
  flag on and `ENVIRONMENT=production`; 404 with the flag off; settings still refuse
  `ANCHOR_CARDS_FAKE` outside dev, test and staging.
- Smoke against a real Redis 7 (scratch container, removed): fund across two clients,
  restart, DB rebuild hook, reveal key stored hashed with a 300 s TTL.
- Review (Sonnet code reviewer): no high or medium findings; 4 lows fixed (hash TTLs
  refreshed together, `creating` rebuilt as PENDING, sync route, https warning), each
  with a test where it changes behaviour. 254 tests green on the bounded card set.
- `ruff check app tests` clean; touched files formatted; mypy clean on the new modules.

## Operate / roll back
- **Required on staging:** add `API_PUBLIC_BASE_URL=https://staging-api.timpbills.com` to the
  staging env (`.env.staging.enc`), or "Show details" gets a non https URL and the app
  refuses it. Funding works without it.
- Inspect: `redis-cli --scan --pattern 'anchor:fakecards:*'`; `HGETALL anchor:fakecards:balances`.
  Reset all fake card state: `redis-cli DEL` those keys (cards rebuild from the DB on next read,
  with their cached balance).
- Roll back: revert the PR. Staging returns to per process fakes (the bug above).

## Follow-ups
- Re-check on staging after deploy: create, fund, Show details on the simulator.
- Scripted test hooks (`card_transfer_outcome`, `card_fail_next`, ...) stay per process; on
  staging they are not used.
- Review lows left as is (staging fake only): the duplicate reference and unfund balance
  checks are check then act across processes (the services already serialise per user and
  claim the outbox row); `values()` reads one key at a time (a handful of cards on staging).
- A card rebuilt after its Redis state expired has no transfer or payment history in the
  fake (staging only).
