# Business staging captures (Task B10)

Live calls against `staging-api.timpbills.com`, 2026-12-14 and 15. Files 01 to 39 ran on backend `9612dcb` with the **fake** Anchor client. Files 40 and above ran with `business_anchor_mode=sandbox` (**Anchor's sandbox**, no real money) on `9b8602d7` and `e95d034`.

- Test users and business details are placeholders. Phones, names, dates of birth and BVNs are replaced with `<field>`; ids are the test business and test admins on staging.
- `business_enabled` and `business_qr_enabled` were on for the calls only, then off; `business_anchor_mode` is back to `fake`.
- Each file holds `request`, `status` and `response` (admin calls also `as`, the role).

| Files | What |
|---|---|
| 01 to 25 | eligibility, create, officers, uploads, submit, edit after submit (fake client) |
| 30 to 39 | admin queue, detail, claim, request changes, owner view (fake client) |
| 40 | required documents in sandbox mode (Anchor's own list) |
| 41 to 78 | resubmit, claim, approve loops; officer address, contact and title edits; rename; approve queued the send; `kyb_submitted` in admin and owner views |
| 79, 80 | documents sent to Anchor (`sent`; `TIN` stays `uploaded`), KYB still `pending` |
| 81 to 83 | account and merchant code before verification (404s) |
| 84, 85 | final owner and admin views (`officer_titles` present) |
| 86 to 94 | admin suspend and reactivate refusals, rescreen, risk rating up, lower (202) and second admin approval |
| 95 to 97 | officer bad title, bad phone, edit while with the partner |

Some files are the **refused** attempts on purpose (46, 53, 59, 65, 70: approve answered 200 but Anchor's sandbox then refused the send; 47, 54, 60, 66, 71 show the admin view with no `anchor.customer_id`).

**Not captured (and why):** KYB `verified` or rejected, the business account, merchant code, QR, payment, suspend with freeze, lift, screening decisions, complete review. The sandbox never moved the business past KYB `pending` (about two hours watched), so a verified business never existed on staging. The sandbox refusal texts (businessBvn, phone, share, officer details, title list) were read by a script from Anchor's answers and are not saved as captures: they are listed in the FE guide.
