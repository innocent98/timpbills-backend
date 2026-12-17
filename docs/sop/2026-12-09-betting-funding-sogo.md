# SOP: betting funding through Sogo (2026-12-09)

## What shipped
Users fund a betting account (14 Nigerian operators) from their wallet through Sogo bills. Behind `BILL_BETTING_ENABLED` (default off).
- **Branch:** `feature/sogo-betting`, PR to `develop` (not merged by the author).
- **Plan:** `docs/superpowers/plans/2026-12-10-sogo-betting-epin.md` (approved with defaults N1 to N14 on 2026-12-09).
- **FE guide:** `docs/fe-integration-guide-sogo-betting-epin.md`, happy path from real staging captures against the Sogo sandbox (`docs/captures/betting-staging/`, 2026-12-09).

## Why
Betting funding is a high-volume bill in Nigeria and Sogo already serves us (gift cards). Sogo pays about 0% commission on betting, so the user fee is ₦0 (N2): the value is retention and the Earn engine, not margin.

## How
| Decision | Why / rejected alternative |
|---|---|
| Reuse `BillService._execute_bill` through a new `purchase_betting` (pending tx, spend lock, Anchor book transfer, provider call) | Rejected: a second debit path next to the most security-critical code |
| New `TransactionType.betting_funding`; migration `202612130001` also adds `epin` so the ePIN PR needs no migration | Enum values cannot be dropped in Postgres; the no-op downgrade is harmless |
| Sogo's first answer is always `processing`. The tx stays `processing` until the webhook, the sweep or admin requery says otherwise | Same rule as gift cards: the webhook is the source of truth |
| Generalised the gift card finaliser, sweep and tx finder with hooks (`_completed_update`, `_after_completed`, `SogoSweepSpec`, `find_sogo_tx`) instead of copying them; proven by the existing gift card tests still passing unchanged | Duplicating refund logic twice invites a divergence on the money path |
| `SogoBillFinaliser` (success = `success`, no codes step, push `betting_funded`). Failed or refunded = one `type=refund` row, never after success | Refund rules identical to gift cards (tx lock, one refund, marker) |
| Sogo `Idempotency-Key` = `uuid5(namespace, tx.reference)`, saved to `meta.sogo_idempotency_key` before the call | Lets the sweep use the lost-response lookup `GET /v1/transactions/{key}?type=bill_payment`; a 404 alone never refunds, a replay needs the same key and body |
| Webhook routes by tx type; accepts `data` flat or nested in `data.transaction`; VTPass webhook ignores any Sogo tx type | The bills webhook body was not capturable before staging; the tolerant unwrap avoids a silent drop |
| Verify first: `POST /bills/betting/verify` stores a Redis marker (user + operator + account fingerprint, 15 min). Purchase refuses with 409 `BETTING_ACCOUNT_NOT_VERIFIED` without it | The user sees the account holder name before paying. Marker is per user, so one user's check never unlocks another |
| Limits (N3): min ₦100 (or Sogo's per-account minimum if higher), ₦50,000 per funding, ₦100,000 and 10 per rolling 24 h over pending, processing and success, none in the first 24 h of the account, whole naira only | Betting is a cash-out route; defaults agreed by Adebayo |
| 18 plus (N5) from `user.date_of_birth`; missing DOB refuses (`dob_missing`); `GET /bills/services` hides `betting` for known minors | The tile is hidden for under-18s; the API refuses regardless |
| Counts toward the shared daily outbound total (N4): `betting_funding` added to `OutboundLimitService.COUNTED_TYPES` | Stops betting being a way around the daily sending limit |
| Per-user purchase lock `betting:purchase_lock:{user}` (120 s), fail closed if Redis errors | Limits are read-then-act |
| AML: if 3 or more distinct users funded one account in 24 h, `meta.aml_flags = ["shared_betting_account"]` and an error log. Flag only, never block, never shown to the customer (`INTERNAL_META_KEYS`) | No tipping off; compliance reviews |
| Account id stored in `meta.account_id` (needed to replay), masked to last four for admin views and in the purchase response; `account_fp` is a keyed hash (blind index) | Never log or show the full id outside the owner's own recent list |
| Opus adversarial review (no critical or high): the 18+ rule trusts `date_of_birth`, so `PATCH /auth/me` now refuses a DOB change once the user is KYC verified (409 `DATE_OF_BIRTH_LOCKED`); verify also applies the 24 h account-age rule so a fresh account cannot harvest holder names | Closes the cheapest age-gate bypass and the name-enumeration route |
| Sweep every 2 minutes (`reconcile_betting`); Sogo still `processing` after 6 h raises an ops alert (`sogo_bill_unresolved`), never a refund | Stuck is a human decision |

## What's involved
- **Integration:** `app/integrations/sogo/{client,fake,schemas}.py` (bills methods, `provider_cost`, `epin_cards`), `SOGO_BILLS_SECRET_KEY` optional override.
- **Services:** `app/services/betting_service.py`, `app/services/sogo_bill_finaliser.py`, `app/services/bill_service.py` (`purchase_betting`), `app/services/gift_card_service.py` (hooks, `find_sogo_tx`), `outbound_limit_service.py`, `admin_service.py` (requery via bills lookup), `notification_service.py` (`betting_funded`), `ops_alerts.py`.
- **API:** `app/api/v1/endpoints/betting.py`: `GET /bills/betting/providers`, `GET /bills/betting/config`, `POST /bills/betting/verify`, `POST /bills/betting`, `GET /bills/betting/recent`. Webhook branch in `app/api/v1/endpoints/webhooks.py`.
- **Workers:** `app/workers/tasks/sogo_bill_tasks.py`, `app/workers/tasks/gift_card_tasks.py` (`SogoSweepSpec`), beat `reconcile-betting-every-2min`.
- **Config:** `BILL_BETTING_ENABLED`, `BETTING_*` (fee, min, max, daily limit and count, min account age, min age, allowed and featured operators, verify TTL).
- **Migration:** `alembic/versions/202612130001_betting_epin_tx_types.py` (down revision `202612110001`; other in-flight migrations must chain after the merge order is known).

## Verification
Local, touched files only: `tests/api/test_betting.py` (30), `tests/api/test_webhooks_sogo_betting.py`, `tests/workers/test_sogo_bill_tasks.py`, `tests/services/test_betting_service.py`, `tests/api/test_admin_requery_betting.py`, plus the unchanged gift card, outbound limit, migration, notification and masking tests. Ruff clean. CI runs the full suite.
Verified live on staging (2026-12-09, `scripts/capture_betting_staging.py`, test user 2, one ₦100 sandbox order): verify returns the sandbox holder name with `min_amount: null`, the fund returns `processing`, replay returns the same order, the order reached `success` within seconds, wallet debited ₦100; a user with no date of birth gets `dob_missing` before any Sogo call. Not verified live: Sogo's real bills webhook body (needs staging logs), the refunded sandbox outcome (its id is refused at our verify) and the stuck outcome (not run).

## Operate / roll back
- On: `BILL_BETTING_ENABLED=true` (staging first). Narrow the operators with `BETTING_ALLOWED_PROVIDERS`.
- Off: flag false; in-flight txs still finish through the webhook and the sweep.
- Rollback: revert the PR; the enum values stay (harmless).
- Sogo float exhausted: the purchase logs `sogo float exhausted` and the user is refunded.

## Follow-ups
- **Decision for Adebayo:** before KYC the date of birth is still self-declared, so the 18+ rule is only as strong as that field. Option: require KYC tier 1 for betting.
- Shared daily total is checked under the betting lock, not `anchor:money:<user>`, so a simultaneous transfer and betting funding can overshoot the daily total by one funding (max ₦50,000). Fix needs the Anchor lock around check and insert in `_execute_bill`.
- An Anchor debit that settles late can leave a betting tx `processing` with no Sogo call; the sweep flags it after 30 minutes for ops (same as gift cards). Auto-refund after a grace period.
- A tx flagged for ops (Sogo `processing` over 6 h) leaves the sweep; only the webhook or admin requery finishes it.
- Daily cap on verify calls per user.
- Capture the real sandbox bills webhook and outcomes on staging, then write the FE guide from those captures.
- Live Sogo operator catalogue fetch (the list of 14 is static today).
- Production needs Sogo live keys and Agent Tier (Adebayo's word only).

## SportyBet IDs typed without the leading 0 (2026-12-17)

**Problem:** on production, a correct SportyBet ID showed "We could not find that account". SportyBet shows the ID as the phone number without the leading 0, and Sogo refuses it that way. Checked from the production server with a real ID (not recorded here): without the 0, 422 `verification_failed` ("Invalid phone number for SportyBet"); with it, 200.

**Fix:** `normalise_account_id(raw, provider)` in `app/services/betting_service.py` puts the 0 back for `sportybet` only, when the ID is 10 digits starting 70, 71, 80, 81, 90 or 91. It applies to check and pay alike, so both ways of typing it match. Other sites are untouched: no evidence they need it.

**Also:** the "not found" path logged nothing, so the cause could not be read from the logs. It now logs `betting verify not found: provider=... code=... status=...` (never the ID).

**Note:** SportyBet returns the number itself as the account name, so the user sees the number, not a holder name.

**Verification:** 22 betting service tests pass (the 8 new ones failed before the fix); ruff clean. Not yet checked through our endpoint on production.

**Roll back:** revert the commit; no data or settings involved.
