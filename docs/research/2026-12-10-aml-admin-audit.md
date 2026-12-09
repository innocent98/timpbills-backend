# Audit: what Timpbills has today for AML and an admin back-office (2026-12-10)

Read-only audit of `origin/develop` at `06cbaad` (backend) and `main` at `1f6bd9a` (marketing repo, route `/platform-admin`). Every claim carries a `file:line`; where something does not exist it says NOT FOUND and what was searched. No secrets, PINs, BVNs or phone numbers were read or printed. The design that follows from this audit is in `docs/superpowers/plans/2026-12-10-aml-admin-backoffice.md`.

Paths are relative to the backend repo unless they start with `MKT:` (the marketing repo, `app/platform-admin` shortened to `PA`).

## Headline (plain words)

| Question | Answer |
|---|---|
| Can ops stop a rogue user today? | **No.** There is no suspend, freeze, restrict or close button, no API for it and no script. The only ways are raw database edits or the account deletion flow (which needs a zero balance). |
| Is there an audit trail of what admins did? | **Barely.** No audit table exists. Manual refunds and requeries leave a row tied to the transaction. User edits, retries and every login leave a log line at most, or nothing. |
| Do admin roles work? | **No.** A `role` column exists but nothing reads it. Every active admin can do everything, including refunds. |
| Is admin login strong? | **Password only.** No 2FA, no lockout per account, no IP restriction, an 8 hour session that never expires while in use. |
| Is there any automated AML monitoring, screening or case handling? | **None.** No rules, no alerts, no cases, no sanctions or PEP check in our code (Anchor does its own checks at onboarding). |
| Is the admin screen fake? | **No, it is live.** The older note that said "mock-data front end" is out of date: 8 of 10 pages call the real API. Only Bookings is an empty placeholder. 9 backend endpoints have no screen yet. |
| Erroneous transfer reports? | **Recorded, not acted on.** A report is a database row plus one error log line. Nobody is notified, no money is held, and resolving only saves a note. |
| Money-out safety checks that DO exist | PIN on every payment, PIN lockout, idempotency, per-transfer and daily limits for transfers, rate limits, spend lock, kill switches. Missing: velocity, fraud scoring, new-recipient checks, device or IP records, name checks, KYC expiry. |

## A1. Admin endpoints (22 routes)

Auth = session cookie (`require_admin`, `app/api/deps.py:238`). Write routes also need the double-submit CSRF header (`require_admin_csrf`, `app/api/deps.py:281`). No route checks the admin role.

| Method and path | Line | What it does | Money? | Audit record |
|---|---|---|---|---|
| POST `/admin/login` | `admin_auth.py:63` | password login, cookie session, 5/min per IP (`:64`) | no | none (only `last_login_at` overwritten, `:98-99`) |
| POST `/admin/logout` | `admin_auth.py:116` | deletes session | no | none |
| GET `/admin/overview` | `admin.py:388` | dashboard numbers | read | n/a |
| GET `/admin/transactions` | `admin.py:400` | list, filters: type, status, dates, user, q | read | n/a |
| GET `/admin/transactions/{ref}` | `admin.py:436` | detail, user, payment, event timeline | read | n/a |
| POST `/admin/transactions/{ref}/requery` | `admin.py:454` | re-asks VTpass, Paystack or Sogo and applies the outcome | **yes** | `transaction_events` row with admin id (`admin_service.py:1241,1282`) |
| GET `/admin/users` | `admin.py:499` | list with full PII | read | none (PII reads are not recorded) |
| GET `/admin/users/{id}` | `admin.py:785` | profile, wallet, referral, 10 recent txs | read | none |
| PATCH `/admin/users/{id}` | `admin.py:803` | edit name, email, phone only (`admin_user_update.py:34`); no reason, no before/after | no | **log line only** (`admin_service.py:1172-1178`) |
| POST `/admin/users/{id}/resend-verification-email` | `admin.py:289` | resends email OTP | no | **nothing** (`admin.py:313-315`) |
| GET `/admin/refunds` | `admin.py:364` | refund list | read | n/a |
| POST `/admin/refunds/{ref}/trigger` | `admin.py:113` | forces a full refund; reason 3 to 500 chars | **yes** | `transaction_events` row with admin id and email (`admin.py:227-240`) |
| GET `/admin/notifications` | `admin.py:525` | delivery log, read only | read | n/a |
| GET `/admin/anchor/accounts` | `admin.py:553` | accounts needing review | read | n/a |
| GET `/admin/anchor/drifts` | `admin.py:588` | balance drifts | read | n/a |
| GET `/admin/anchor/book-transfers` | `admin.py:606` | book transfer outbox | read | n/a |
| GET `/admin/anchor/nip-transfers` | `admin.py:626` | bank transfer outbox | read | n/a |
| GET `/admin/anchor/migrations` | `admin.py:645` | Paystack to Anchor move list | read | n/a |
| POST `/admin/anchor/book-transfers/{id}/retry` | `admin.py:664` | schedules a retry | indirect | **log line only** (`admin_service.py:828`) |
| POST `/admin/anchor/drifts/{id}/acknowledge` | `admin.py:700` | marks drift acknowledged with note | no | actor, time, note on the drift row plus log line (`admin_service.py:853-859`) |
| GET `/admin/transfer-reports` | `admin.py:734` | reports list | read | n/a |
| POST `/admin/transfer-reports/{id}/resolve` | `admin.py:752` | closes a report with a note, moves no money | no | actor, time, note on the report row plus log line (`admin_service.py:969-974`) |

Ops by command line (no admin identity, no audit): `scripts/ops_unlock_user.py`, `scripts/reset_kyc.py`, `scripts/create_admin.py` (the only way to create an admin, `:19-50`), others for Anchor migration and notices.

## A2. What the admin screen really does (marketing repo)

| Page | File | Real or fake |
|---|---|---|
| Login | `MKT:PA/page.tsx:78` | live (`POST /admin/login`) |
| Overview | `MKT:PA/overview/page.tsx:192` | live; fixed 7 day range |
| Transactions + detail | `MKT:PA/transactions/page.tsx:72`, `[ref]/page.tsx:98` | live, with requery and refund |
| Refunds | `MKT:PA/refunds/page.tsx:53` | live |
| Users + detail | `MKT:PA/users/page.tsx:55`, `[id]/page.tsx:24` | live; edit basic info and resend email |
| Notifications | `MKT:PA/notifications/page.tsx:66` | live, read only |
| Bookings (2 pages) | `MKT:PA/bookings/page.tsx:11-31` | empty placeholder, no data, no mock |

Gaps found: 9 backend endpoints have no screen (5 Anchor lists, 2 Anchor actions, 2 transfer-report endpoints). Sidebar has 6 items and no "coming soon" items (`MKT:PA/components/Sidebar.tsx:13-20`); the bottom admin card is hardcoded "Ops Admin" and its "log out" only navigates to the login page and never ends the session (`Sidebar.tsx:119-128`). The login screen has no 2FA field and the page ignores the role returned by login (`MKT:PA/page.tsx:78`); there is no `GET /admin/me`. No global 401 handler (a session that expires mid-page shows an error, not a redirect), and `?next=` is written but never read. The "type" filter knows 9 of the 18 transaction types (`PA/transactions/page.tsx:29`). `SearchBox`, `FilterChip`, `SegmentTabs`, `Pagination` in `tables.tsx` are unused static mocks; every page copy-pastes its own pagination and modal. The marketing repo has no tests and no CI (`.github/` does not exist), `package.json` has no typecheck or test script, and the checklist records that `npm ci` fails on `main` (lockfile out of sync). Design tokens live in `MKT:PA/theme.ts` (primary `#5A3FE8`, inline styles, no Tailwind). The new app handoff (`docs/UI-handoff/Timpbills App.html`, 2026-12-09) uses primary `#5B3FE6`, ink `#1D2939`, surface `#F5F6F8`, success `#067647` (most used colours in the bundle); the console should align to it (plan 4.10).

## A3. Admin security: auth, roles, 2FA, sessions, audit

| Topic | Today | Evidence |
|---|---|---|
| Admin storage | table `admin_users`: email, argon2 hash, name, `role` (`superadmin` or `support`), `is_active`, `last_login_at` | `app/db/models/admin_user.py:11-30` |
| Roles | column exists, **never enforced**; `support` is "reserved for v2" | `admin_user.py:13`; `deps.py:238-278` reads no role |
| 2FA / TOTP | NOT FOUND (searched `totp`, `pyotp`, `2fa`, `mfa`, `pyproject.toml`) | |
| Login protection | 5/min per IP only; no per-account lockout; no failed-login record; no IP allow-list | `admin_auth.py:64`; NOT FOUND `ip_allow`, `allowlist` |
| Session | Redis, opaque id, **8 hour sliding** (refreshed on every call, so it never ends while someone is working); no absolute cap; unlimited parallel sessions; no "sign out everywhere" for an admin | `admin_session_store.py:20-41`; `config.py:404`; `deps.py:277` |
| Disabling an admin | takes effect on the next call (`is_active` is re-read from the DB) | `deps.py:272-276` |
| CSRF | double-submit header equal to cookie; plain `!=` compare, not tied to the session | `deps.py:281-292` |
| Create / change / disable admins | command line only, always `superadmin` | `scripts/create_admin.py:19-50` |
| Audit table | **NOT FOUND** (searched models and migrations for `audit`, `AuditLog`, `admin_action`) | |
| Editable settings | `app_settings` is a key/value text table with read helpers and a 60 second per-process cache; **no write service, no admin endpoint, no validation, no history**; changed by raw SQL | `app/services/app_setting_service.py:39-123`; `docs/deployment/anchor-cutover-runbook.md:11` |

## A4. User states: can a user be suspended, frozen or closed?

| Flag | What it is | Who can set it | Evidence |
|---|---|---|---|
| `users.is_active` | false = login refused (401 `ACCOUNT_DISABLED`) | **only** account deletion (and raw DB) | `user.py:60`; `deps.py:223-228`; setters `account_deletion_service.py:84,116` |
| `wallets.spend_locked` + reason (`over_cap`, `migrating`) | blocks every outbound money move (bills, gift cards, P2P, bank); inbound still lands | the system only; no admin route or script sets or clears it | `wallet.py:41-46`; `_enums.py:54-56`; `wallet_service.py:354-361` |
| `anchor_accounts.status = frozen` | blocks P2P and bank out locally | only the deletion sweep (never ops, never a webhook) | `anchor_account.py:29`; `account_tasks.py:51,110` |
| suspended / restricted / closed / lien / PND | **NOT FOUND** (searched models and services) | | |

What a spend lock does: it is set when money lands above the tier balance cap or during the Paystack to Anchor move, and is cleared by a KYC tier upgrade (`kyc_service.py:386-392`, `wallet_service.py:363-384`, which only clears the `over_cap` reason) or migration completion. The lock is a single flag plus one reason, so a second reason would overwrite the first.

What `is_active=false` does NOT do: stop money arriving (Anchor and Paystack funding webhooks ignore user state, `account_tasks.py:156-160`), freeze the Anchor account, or revoke refresh tokens until the next call. Bill purchases do not read the local `frozen` flag; they rely on Anchor rejecting the debit (`anchor_money_service.py:519-520`).

Account deletion refuses with a non-zero balance, sets `is_active=false`, revokes tokens, and does **not** freeze Anchor for the 30 day grace period; the freeze happens in the daily sweep (`account_deletion_service.py:74-102`; `account_tasks.py:117-206`). `cancel_deletion` flips `is_active` back to true (`:105-119`), so any future admin "disable" built on `is_active` would be undone by this path.

Sessions: ops cannot kill a user's sessions without changing a credential. Revoke-all fires on user password or PIN change, phone change, biometric "not me", refresh replay, or an admin phone edit (`admin_service.py:1151-1169`), and in `scripts/ops_unlock_user.py`. There is no endpoint. Mechanism exists: `users.tokens_revoked_at` plus Redis `revoke_all` (`deps.py:212-218`, `token_store.py:80-87`).

Anchor API surface in our client: `freeze_account` exists (reason hard-coded `OTHER`, used only by the deletion sweep, `app/integrations/anchor/client.py:773-783`). NOT implemented: unfreeze, close, restrict, lien, post-no-debit. Anchor docs capture: freeze is `POST /api/v1/accounts/{id}/freeze` (docs show reason `FRAUD`), unfreeze is `POST /api/v1/accounts/unfreeze`, no close endpoint, transfers out of a frozen account fail `ACCOUNT_FROZEN` and transfers into it fail `ACCOUNT_FROZEN_DESTINATION` (sandbox proven) (`docs/research/2026-12-01-anchor-api-notes.md:149-154`). `account.frozen`, `account.unfrozen`, `account.closed` webhooks are stored but have **no handler** (`app/services/anchor_events.py:277-287`). Anchor's public docs (read 2026-12-09, added after the first audit): freeze and unfreeze are documented as above; `DELETE /api/v1/customers/{id}` exists with undocumented effect; no lien, post-no-debit, credit-only, restrict, account close or reversal endpoint was found (12 docs pages read; `https://docs.getanchor.co/docs/manage-deposit-account.md`, `event-types-1.md`, `manage-individual.md`); the freeze response shows `frozenBy: CUSTOMER` for a freeze the integrator started (meaning unclear). Anchor's 2022 Terms of Use put licences and legal compliance on the partner and say Anchor "may" offer AML compliance services only on subscription (`https://getanchor.co/terms-and-conditions.html` s.12, 9.2, 18.1); its privacy policy keeps data at least 5 years after last use (`privacy-policy.html` s.9.1). Sources and confidence: plan section 3.4. The Anchor design spec planned "freeze/unfreeze" on the admin user page (spec `:145`); it was never built.

## A5. Security checks on money moves today

| Check | Exists? | Detail and evidence |
|---|---|---|
| PIN on every money-out | yes | `X-Pin-Token`, `deps.py:327-368` |
| PIN token reuse | **weak** | valid 5 minutes, not used up, not tied to amount or recipient: one PIN entry covers any number of payments of any size in 5 minutes (`pin_service.py:45,103-110`; `deps.py:339-368`) |
| PIN lockout | yes | 5 wrong PINs, 30 minute lock, shared by all PIN paths (`pin_service.py:46-47,89-101`); lock events are Redis counters only, no record kept |
| Password lockout per account | NO | only 5/min per IP (`auth.py:344-345`) |
| Idempotency (double submit) | yes | Redis 24 h, header required (`idempotency_service.py:20-120`); no "same recipient and amount within minutes" check |
| Per-transfer and daily limits | partly | P2P and bank only: tiers 0 to 2 are ₦100,000 per transfer and ₦200,000 per day; tier 3 ₦5,000,000 and ₦5,000,000; minimum ₦50 (`outbound_limit_service.py:28-36`). **Hard-coded in code, not settings.** Bills and gift cards are not counted in the daily total. Bills have no daily cap. Tiers 0, 1, 2 share identical limits |
| Balance caps by tier | yes | ₦50k, ₦300k, ₦500k, unlimited (`wallet_service.py:23-26`); over-cap money lands and locks spend |
| Velocity | NO | gift cards only: 5 purchases and ₦300,000 per rolling 24 h, account must be 24 h old (`gift_card_service.py:223-248`) |
| Rate limits | yes | 30/min per user on money routes; transfer reports 5/hour (`transfers.py:120-669`; `transactions.py:187`) |
| Device binding / device id on payments | NO | device id exists only for biometric login (`biometric_key.py:24`) |
| IP or device saved on a transaction | NO | no such column (`transaction.py`; searched `device_id`, `user_agent`, `request.client`) |
| Fraud or risk score | NO | searched `fraud`, `velocity`, `suspicious`, `risk`, `blacklist`, `watchlist` |
| New-recipient or cooling-off check | NO | |
| Dormant account check | NO | |
| Name match (sender vs beneficiary) | NO | name is shown to the user, not compared (`bank_transfer_lookup_service.py`) |
| Sanctions, PEP, watchlist | NO in our code | searched `sanction`, `PEP`, `OFAC`, `screening`; Anchor screens at onboarding (`app/integrations/anchor/fake.py:58`), what it covers is not documented |
| KYC refresh or expiry | NO | |
| Recipient reachability (P2P) | yes | signed lookup ref, recipient must be an active Anchor user (`p2p_recipient_service.py:98-117`) |
| One money move at a time per user | yes | Redis lock (`anchor_money_service.py:703-727`) |
| Kill switches | yes | `anchor_rollout`, bank-out switch (`bank_out_gate.py:24-37`) |
| Anchor webhook hardening | yes | IP allow-list, signature, API re-fetch (`webhooks.py:971-1000`) |

Data available for monitoring: `transactions` has `user_id`, `type`, `status`, `amount`, `fee`, `meta` JSON, timestamps, and **no** direction, counterparty, IP or device column; its only indexes are `(user_id, created_at)` and unique `reference` (`transaction.py`; migration `202604171200_wallets_transactions_payments.py:92-93`). Counterparty facts live in `meta`: P2P `recipient_name` and `counterparty_reference`; bank transfers `account_number` (10 digits), `bank_code`, `account_name`; inbound credits `sender_name`, `sender_bank`, masked sender account (`anchor_money_service.py:829-839,1020-1031`; `anchor_bank_transfer_service.py:303-340`; `anchor_inbound_service.py:196-212`). P2P counterparty is also in the indexed `anchor_book_transfers.counterparty_user_id`. So cross-user monitoring queries (by time window, by counterparty, by type) would scan the table today; device-sharing and impossible-travel rules cannot be built from stored data.

## A6. Erroneous transfer report, end to end today

1. The user (sender, or recipient via their own `p2p_received` row, or the payee of a money request) taps report on a P2P or bank transfer: reason `wrong_person`, `wrong_amount`, `suspicious` or `other`, optional 500 character note; 5 per hour; one open report per person per target (`transfer_report_service.py:27-143`; `_enums.py:122-126`).
2. A `transfer_reports` row is created, status `open`. The only alert is one ERROR log line `transfer_report_opened` carrying ids and reason (`transfer_report_service.py:148-157`). No email, no push, no notification to the reporter, the counterparty or ops.
3. Ops can list open reports (`admin.py:734`) and resolve one with a note (`admin.py:752`): sets `resolved`, who, when, note. **It moves no money, holds nothing, calls nobody, and notifies nobody** (`admin_service.py:946-981`).
4. Tools ops has afterwards: none for the money. No freeze, no hold. `POST /admin/refunds/{ref}/trigger` rejects `bank_transfer` but has **no guard for `p2p_sent` or `p2p_received`** (`admin.py:162-203`), so a manual refund of a P2P row would credit the sender from Master while the recipient keeps the money (derived from the guard list, not exercised). No reverse-book-transfer method exists in the Anchor client.
5. Report states are only `open` and `resolved`.

## A7. What ops can do to a rogue user today (honest answer)

| Wish | Possible today? |
|---|---|
| Stop them signing in | Only by a raw database edit of `users.is_active` (then 401 `ACCOUNT_DISABLED`); not via the admin screen |
| Stop them spending | Only by a raw database edit of `wallets.spend_locked` (no reason value exists for it) |
| Stop money arriving | No (inbound ignores user state, Anchor is not frozen) |
| Freeze at Anchor | Only the deletion sweep calls it; nobody can unfreeze from our side |
| Kill live sessions | Only by changing a credential or the CLI script |
| Hold or block one transaction | No |
| Recall an erroneous transfer | No; report is a note |
| Record who did what | Partly; most actions leave only a log line |
| Tell the user | Only fixed templates; no admin message, no "restricted" event |

## A8. Defects found during the audit (to fix in the build, not parked)

| # | Defect | Evidence | Plan PR |
|---|---|---|---|
| D1 | Manual refund has no guard for `p2p_sent`/`p2p_received`, no status check (a `success` tx can be refunded), no cap, no second approver | `admin.py:162-275` | PR 0 and PR 4 |
| D2 | Account deletion does not freeze Anchor for 30 days; `cancel_deletion` would reverse any admin disable built on `is_active` | `account_deletion_service.py:83-119` | PR 5 |
| D3 | Funding webhooks credit regardless of user or account state | `account_tasks.py:156-160` | PR 5 (documented behaviour: restricted users still receive; suspended are frozen at Anchor) |
| D4 | Admin session never expires while in use; the sidebar "log out" does not log out | `deps.py:277`; `Sidebar.tsx:119-128` | PR 3, FE-0 |
| D5 | Admin CSRF cookie is not bound to the session | `deps.py:281-292` | PR 3 |
| D6 | Outbound limits are code constants (cannot change without a deploy) | `outbound_limit_service.py:28-36` | PR 4 |
| D7 | Memory note that the console is "mock-data" is stale | `MKT:PA` pages above | note corrected |

## A9. Facts the plan relies on

| Fact | Evidence |
|---|---|
| Alembic head `202612110001` (single head); file names `YYYYMMDDNNNN_<desc>.py`, id equals the number; PG enums are named | `alembic/versions/`; `202612110001_user_last_seen_app_build.py` |
| Backend CI: `ci.yml` (ruff check and format, mypy, alembic upgrade on fresh Postgres, pytest with coverage, Semgrep, Trivy), `cd.yml`, `docker.yml` | `.github/workflows/` |
| Admin test pattern: `admin_ctx` and `login_admin` fixtures, CSRF header `X-CSRF-Token`; 18 admin test files | `tests/api/conftest.py:24-90` |
| Notifications: push (FCM) and email from a fixed event enum (about 35 events), `security` category always on; no event for restriction, report outcome or KYC re-check; no admin free-text message | `notification_service.py:50-160` |
| No private file storage exists (avatars go to public Cloudinary) | `avatar_service.py:1-20` |
| `pyotp` and a fuzzy-matching library are not dependencies; `cryptography` is | `pyproject.toml:21,36,48` |
| Mobile sends `X-App-Version` on every request; no device id header | `timpbills/lib/core/network/app_version_interceptor.dart:7,46` |
| No staging admin account exists (admins are created only by script, and none was created on staging without Adebayo's yes) | handoff, lead 8 and 9 notes |
