# Business staging captures (Task B10, in progress)

Live calls against `staging-api.timpbills.com` on 2026-12-14 and 15, backend `9612dcb` and later. The Anchor business client was the **fake** for every file here.

- Test users and business details are placeholders. Phones, names, dates of birth and BVNs in bodies are replaced with `<field>`.
- `business_enabled` and `business_qr_enabled` were on for these calls only, then turned off.
- Captured: eligibility, create, officers, uploads, submit, admin queue, detail, claim and request changes.
- Not yet captured: approve, Anchor, account, merchant code, payment, suspend and freeze (they wait for the sandbox setting).
