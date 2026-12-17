# SOP: Anchor live for staff only, and the SportyBet fix (2026-12-17)

## What shipped
Production release of backend #216 (main `cc341361`, deployed 14:52 WAT), carrying #213 (Anchor settings), #214 (SportyBet IDs) and #215.

## Why
Adebayo wants to test Anchor with real money before users see it, and a correct SportyBet ID was refused.

## How
| Item | Detail |
|---|---|
| Anchor settings | Live API key and webhook secret, `ANCHOR_ENABLED=true`, and `ANCHOR_BASE_URL=https://api.getanchor.co`. The address was missing: the code default is the **sandbox**, so the live key would have gone there |
| Who sees it | `app_settings`: `anchor_rollout=staff`, `anchor_staff_user_ids` = one account. Nobody else |
| SportyBet | A phone number typed without its leading 0 gets it back (`docs/sop/2026-12-09-betting-funding-sogo.md`) |
| Pocket test | It used a fixed "today" while a forced debit read the real clock, so it expired on 17 December and failed every PR. Test only |
| Sogo webhook test | Looked for `4321`, which can appear inside a random id. Now looks for `ZQ-4321` |

## Cloudflare (same day, set up by Adebayo)
`docs/deployment/CLOUDFLARE.md`. API and staging API are proxied; website and mail records are DNS only.
nginx reads the real visitor address (`CF-Connecting-IP`), trusted only from Cloudflare's ranges.

The domain's `MX` records had pointed at Cloudflare nameservers, so `info@` could not receive. They now point at Namecheap Private Email.

## Verification
| Check | Result |
|---|---|
| Settings load before release | the app's settings accept the production file |
| `/health`, signed out calls | 200, 401 |
| Anchor dashboard webhook Test | refused before the deploy (old secret), accepted after: address allow-list and new secret both good |
| nginx access log | real client address shown, not Cloudflare's |
| Public `MX` | `mx1` and `mx2.privateemail.com` |
| SportyBet on production through our API | **not yet** |
| A real Anchor account, money in, money out | **not yet** |

## Operate / roll back
- Hide Anchor again: `anchor_rollout=off` (no deploy). Money already at Anchor keeps settling.
- Bank transfers out stay off until `anchor_bank_out_enabled=true`.
- Cloudflare: set the API record to DNS only.

## Follow-ups
- Live proof (runbook Stage 2): fund the Anchor master account first.
- `support@`, `hello@`, `privacy@`, `legal@`, `dpo@` are published but do not exist: add as aliases of `info@`.
- Website records aside, close the direct route to the server (allow 80 and 443 only from Cloudflare) after a day.
- A release pull request from develop starts a staging deploy that fails on a cache permission. Harmless, worth fixing.
