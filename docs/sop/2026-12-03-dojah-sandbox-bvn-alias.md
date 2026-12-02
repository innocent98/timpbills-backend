# SOP: staging-only Dojah sandbox BVN alias (2026-12-03)

## What shipped
`DOJAH_SANDBOX_BVN_ALIASES`, a staging-only setting that lets the KYC L1 BVN cross-check accept the BVN Dojah's sandbox returns for its test BVN. Branch `fix/dojah-sandbox-bvn-alias`, PR to `develop`.

## Why
On the staging device run (2026-12-03) the selfie, liveness and face match all passed at Dojah, but the app showed `id_mismatch`. Dojah's sandbox answers its test BVN with a fixed identity whose own BVN is a different number (checked across every staging session: same returned BVN and phone each time, last 4 digits only). L1 requires the typed BVN to equal Dojah's, so on staging no BVN verification could pass and the Anchor journey could not reach `active`. Production Dojah returns the record for the BVN typed, so production is not affected.

## How
| Piece | Where |
|---|---|
| Setting: `SecretStr`, comma-separated `typed:returned` pairs of 11-digit BVNs | `app/core/config.py` (`DOJAH_SANDBOX_BVN_ALIASES`, `_parse_bvn_aliases`) |
| Startup refusal unless `ENVIRONMENT` is in an allow-list (`staging` plus the dev/test names; so `production`, `prod`, `live` and any other name are refused) AND Dojah calls go to the sandbox host; also on any malformed pair | `Settings._refuse_sandbox_bvn_alias_outside_sandbox`, `SANDBOX_ALIAS_ENVS` |
| One Dojah host resolver shared by the client and the gate, so the gate checks where calls really go (a `DOJAH_BASE_URL` override or a stray space in `DOJAH_ENVIRONMENT` cannot slip past) | `Settings.dojah_base_url()`, `app/integrations/dojah/client.py` `_resolve_base_url` |
| Runtime re-check of both conditions (empty map otherwise) | `Settings.dojah_sandbox_bvn_aliases()` |
| No echo of values in any settings error | `Settings.Config.hide_input_in_errors = True` (applies to every settings error, which also stops secrets such as API keys from being printed on a bad deploy) |
| L1 accepts `alias[typed] == dojah_returned` for BVN only, after the normal exact match fails | `KycService._id_cross_check` |
| Stored and blind-indexed BVN after L1 passes: Dojah's returned BVN when present, else the typed one | `KycService._verified_id`, `_store_verified_id` |

Decisions:
- **Stored BVN = Dojah's returned BVN.** It owns the BVN-record names, gender and phone that we hand to Anchor, so Anchor's tier 2 check gets a consistent identity, and L4 uniqueness is keyed on the identity Dojah actually verified. In production L1 only passes when the two are equal (or via the masked last-2 path, where Dojah sends no full BVN and the typed one is kept), so production stores exactly what it stored before.
- **L3 and L4 unchanged.** L3 (BVN-record phone) already reads Dojah's phone; L4 checks both the typed and Dojah's BVN, so two staging users using the same test BVN collide on Dojah's BVN (`bvn_in_use`), as in production.
- Rejected: hardcoding sandbox digits (they would ship to production code); skipping L1 on staging (would hide real mismatches); asking testers to type the returned BVN (the sandbox only looks up its own test numbers).

- **One user per alias pair.** The returned BVN is stored, so a second staging user with the same test BVN gets `bvn_in_use` (L4), as in production. Use user 2 only after user 1 is done, or not at all.
- Review: one Opus review of the diff; no critical or important findings; its minor findings (allow-list instead of a production deny check, gate on the resolved Dojah host, extra tests) are fixed.

## Verification
- `tests/core/test_config_dojah_sandbox_bvn_alias.py`: refusal in production and outside the env allow-list (`Production`, `prod`, `live`, `preview`), refusal on non-sandbox Dojah, a `DOJAH_BASE_URL` override or a stray space, malformed values refused, no digits in errors or repr, unset is empty.
- `tests/services/test_kyc_service_bvn_capture.py`: alias passes L1 and stores the returned BVN; a non-alias mismatch still fails; the alias needs the exact returned BVN; L4 uses the returned BVN; re-verification keeps the stored identity and does not reopen the account; the alias is ignored at runtime in production and off the sandbox host.
- Live: after the env line lands on staging, a device retry should reach `active` (record the result here).

## Operate / roll back
- Staging only. Add to `.env.staging`: `DOJAH_SANDBOX_BVN_ALIASES=<SANDBOX_TEST_BVN>:<SANDBOX_RETURNED_BVN>` (two 11-digit numbers; the returned one is visible in Dojah's sandbox dashboard for any completed verification, or ask the backend lead to read it from Dojah).
- Never set it in production: the API refuses to start there.
- Roll back: remove the env line (L1 is strict again), or revert the commit.

## Follow-ups
- The device retry result on staging.
- Staging rejects Dojah webhooks with 401 (signature), seen 2026-12-02/03; separate fix.
