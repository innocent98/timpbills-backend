# Service logos: betting sites and Showmax

## What shipped
`GET /bills/betting/providers` returns `logo_url` per site, and the logo files are served at `/static/betting-logos/{slug}.png`. No logo files are included yet, so every value is `null` until files are added.

`GET /bills/cable/providers` also returns a new `streaming` list with Showmax and its VTPass image.

PR: innocent98/timpbills-backend#192.

## Why
Adebayo reported that betting sites show no icons. Sogo, our betting provider, sends no logos (the app showed two letters on a colour). Serving our own files means a logo can be added without an app release, the same as bank logos.

The app showed a plain 'SM' tile for Showmax: the cable list leaves Showmax out (it needs no smartcard), so its image never reached the app.

## How
- `LogoRegistry` (the former body of `BankLogoRegistry`) now takes a file name pattern and a route prefix. Banks use NIP code names, betting uses the operator slug.
- `app/services/betting_logos.py` holds the betting registry. Only files the registry loaded are served, with the same headers as bank logos (`nosniff`, sandboxing CSP, one day cache).
- Rejected: bundling logos in the app (needs a release for every change).
- Showmax goes in a separate `streaming` list. Adding it to `providers` would make installed apps offer it as a smartcard provider. No cache to clear: the cached value is the raw VTPass catalog, and filtering happens on each request.

## What's involved
| Path | Change |
|---|---|
| `app/services/bank_logos.py` | generic `LogoRegistry`; `BankLogoRegistry` subclasses it |
| `app/services/betting_logos.py` | new |
| `app/api/v1/endpoints/bank_logos.py` | adds the betting file route |
| `app/api/v1/endpoints/betting.py`, `app/schemas/betting.py` | `logo_url` |
| `app/api/v1/endpoints/bills.py`, `app/schemas/bills.py` | `streaming` on the cable list |
| `app/integrations/vtpass/fake.py` | Showmax in the fake TV catalog |
| `app/static/betting_logos/README.md` | slugs and naming |
| `scripts/capture_service_logos.py`, `docs/captures/service-logos/` | evidence |

No migration and no config.

## Verification
`tests/api/test_betting_logos.py`, plus the betting, bank logo, favourites and frequent banks tests (93 passed); Showmax and cable tests (52 passed). Response shapes captured from the running app with the fake providers. Not checked on staging.

## Operate / roll back
Add a logo: commit `app/static/betting_logos/<slug>.png` and deploy (the registry loads once per process). Roll back by reverting; the app treats a missing `logo_url` as `null` and a missing `streaming` as empty.

## Follow-ups
Logo files for the operators, once their source is approved.
