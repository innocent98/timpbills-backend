# Production switches off before the next release (2026-12-16)

## What shipped

`.env.production.enc`: `ANCHOR_ENABLED`, `BILL_SHOWMAX_ENABLED` and `BILL_JAMB_ENABLED` set to `false`.
`AML_COUNTERPARTY_HASH_KEY` added (random, 64 hex characters). **Never change it** once transaction facts
exist: a new key breaks the account history the AML rules compare against.

Nothing reaches production until the next release (`develop` to `main`).

## Why

A pre-release check found all three on. Anchor is meant to stay in sandbox, and one database setting
(`anchor_rollout=public`) would then open it to everyone and retire card funding. Showmax and JAMB
would have appeared for current app users.

## Verification

Decrypted copy differs from the previous one in those three lines plus the added key; decrypt round trip
matches.

## Before releasing

- Tier 1 maximum balance drops from ₦300,000 to ₦200,000. On the server, in the production deploy folder:

```bash
docker compose -f docker-compose.prod.yml exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT u.kyc_level, count(*) FROM users u JOIN wallets w ON w.user_id = u.id
WHERE u.kyc_level IN ('tier_0','tier_1') AND w.balance > 200000
GROUP BY u.kyc_level;
SQL
```

- Release the admin console right after the backend (new sign in).
- Do not set a minimum app build: the 1.2.7 app sends no version and would be blocked.
- Re-enable the Sogo webhook once its route no longer answers 404.

## Operate / roll back

To turn one on again, edit the flag, `scripts/env.sh encrypt production`, and release.

## All Sogo services on (2026-12-16, Adebayo: "we need all sogo services on in production")

`BILL_BETTING_ENABLED=true` and `BILL_EPIN_ENABLED=true`, beside gift cards which were already on.
Anchor, Showmax and JAMB stay off.

| Service | State before release |
|---|---|
| Gift cards | Live purchase and refund seen once from a local server; no live delivery yet |
| Betting funding | Tried on the Sogo sandbox only. Fee 0, so no margin from our fee |
| ePIN recharge cards | **Never run against Sogo, sandbox or live.** Buy the smallest card first |

Unverified: that the live Sogo key has the bills scope betting needs. Store app 1.2.7 has no screens for
these, so test with a new app build against production.

## Released, 2026-12-16

| What | Result |
|---|---|
| Backend `develop` into `main` | #209, `efc5811`, merged 22:55 WAT; deployed 23:27 |
| Admin console into `main` | marketing #24, `4838f56`, 23:28 |
| Backup first | manual dump at 17:01 and a script backup at 17:09 (426K) |
| From outside | `/health` 200; `/webhooks/sogo` answers 405 to a GET (route exists); services list 401 without sign in |
| On the server (Adebayo, 23:43) | api, worker, beat, broadcast worker and db healthy; two nightly backup crontab lines |
| Admin sign in | done by Adebayo |
| Sogo webhook | turned back on in the Sogo dashboard by Adebayo |

Not yet verified: the store app 1.2.7 against this server; any live Sogo delivery (gift card, betting,
ePIN), which needs a new app build pointed at production; a real webhook from Sogo.

Deploy note: opening a `develop` into `main` pull request also starts a staging deploy from its own CI
run, and that one fails at the image build ("cache write denied"). The push-triggered deploy is the real
one.
