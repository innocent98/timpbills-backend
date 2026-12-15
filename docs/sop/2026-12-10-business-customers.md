# SOP: Business customers framework (business plan, 2026-12-10)

> Plan: `docs/superpowers/plans/2026-12-10-business-customers.md` (PR #146), decisions B1 to B20 approved at the defaults on 2026-12-10 10:24.
> The framework **only receives money** (B9). Every switch is off by default and production has a second, env level stop. No live Anchor business call is made: the Anchor business client is `fake` everywhere until Adebayo's go per environment.
> One section per plan task. Each says what shipped in that PR.

| Task | Branch | PR | State |
|---|---|---|---|
| B1 Models, migration, flags, officer id encryption | `feature/business-models` | #153 | Merged to develop (95504de1) |
| B2 Anchor business client and fake | `feature/business-anchor-client` | #155 | Merged to develop (b51a4079) |
| B3 Onboarding API | `feature/business-onboarding-api` | #159 | Merged to develop (0009b96d) |
| B4 KYB with Anchor, webhooks, sweeper | `feature/business-kyb-state` | #161 | Merged to develop (f7e130e9) |
| B5 Admin review API and permissions | `feature/business-admin-review` | #165 | Merged to develop (34cb26b5) |
| B6 AML additions | `feature/business-aml` | #190 | PR open, not merged |
| B7 Business account and ledger | `feature/business-accounts` | #174 | PR open, not merged |
| B8 Merchant QR and paying a business | `feature/business-merchant-qr` | PR pending (builds on #174) | PR open, not merged |
| B10 Staging proof (Anchor sandbox) | `docs/business-guide` | docs PR (this one) + backend #193, #198, #200, #201, #202 | See the B10 section: partly proven, KYB never finished in the sandbox |

---

## B1: Models, migration, flags, officer id encryption

### What shipped
The tables, the switches and the identity encryption the rest of the framework builds on. No route, no service behaviour and no Anchor call yet: nothing a user or admin can reach changes.

### Why
Every later task (onboarding API, KYB state machine, admin review, AML additions, business accounts, merchant QR) needs one agreed data model. The plan's Review Focus 4 (officer identity leaks) is decided here: how a director's BVN is stored decides whether it can ever leak.

### How
- **Seven tables** (plan 4.2): `businesses`, `business_officers`, `business_documents`, `business_accounts`, and three **append only** tables, `business_verification_events`, `business_risk_rating_events` and `business_ledger_entries`. On Postgres a trigger refuses UPDATE, DELETE and TRUNCATE for every role, the same guard as `admin_audit_log`.
- **Statuses are VARCHAR with a CHECK**, not native Postgres enums: Anchor's lists (registration types, document types) may grow, and widening a CHECK is one ordinary migration where `ALTER TYPE ... ADD VALUE` is not. Python `str` enums in `_enums.py` stay the single source; `values_sql()` builds each CHECK from them.
- **Officer identity numbers** (BVN, ID number, NIN) are written only through `set_bvn`, `set_id_number` and `set_nin`: `encrypt_pii` ciphertext, a `blind_index` (BVN and NIN, for the owner match in B3; both indexed) and a last four for display. The ID document number has no blind index on purpose: nothing looks an officer up by it. No column holds a plain number. `__repr__` shows ids and roles; `audit_view()` is the only shape an audit `before`/`after` or an admin screen may use, and it carries masks (`****1234`) only.
- **Roles** are two booleans (`is_director`, `is_owner`) with a CHECK that at least one is set, instead of an array column: simpler queries, and it works on the SQLite unit test database.
- **One open profile per owner (B3)**: a partial unique index on `owner_user_id` that ignores `closed` and `rejected`. The 30 day wait after a rejection is the onboarding service's rule (B3 task).
- **Receive only, in the schema**: `business_ledger_entries.direction` has a CHECK `= 'in'` and `source IN ('merchant_qr')`, so a payout row cannot be written, not merely is not written. `payer_transaction_id` and `anchor_transfer_id` are unique, so a replayed completion cannot credit twice. `business_accounts.balance` has `CHECK (balance >= 0)`. Nothing references `wallets`.
- **Documents** keep `file_ciphertext` (sealed later with `app/core/sealed_bytes.py`, owner `business_document:<id>`) or `text_value` (for `RC_NUMBER`, `TIN`), never both (CHECK), and at most 10 MB (CHECK, B16).
- **Switches** (plan 4.8) are registered in `EDITABLE_SETTINGS`, so they change only through the admin settings flow with a second approver. Compliance owns the switches (`aml.rules.request` / `aml.rules.approve`); ops owns the two money limits (`settings.limits.*`). Readers in `app/services/business_settings.py` fail closed: a missing or garbage value reads as off, `fake` or `noop`.
- **Env stops above the switches** (`app/core/config.py`): the framework follows `business_enabled` only on a known dev, test or staging environment (`SANDBOX_ALIAS_ENVS`); anywhere else (`production`, `prod`, a typo) it is off unless `BUSINESS_PRODUCTION_ALLOWED=true`. An allow list, not a deny list, so a misspelt environment fails closed; the Anchor business client mode is `fake` unless the stored mode is listed in `BUSINESS_ANCHOR_MODES_ALLOWED` (default `fake`). A stray admin change cannot turn on real Anchor business calls.
- **The allowed registration types are fixed in code**, not a setting: widening B2 (trustees, cooperatives and so on) is a product and Anchor (K1) decision. No stored row can widen them.
- **Model and migration agree, server defaults included**: every column default exists both as a Python `default` and a `server_default`, so `create_all` (Postgres tests) builds the same schema as the migration.
- **Test harness**: `tests/pg/conftest.py` empties every table between Postgres tests with one TRUNCATE. The new guarded tables hang off tables it must empty, so the reset lifts their triggers for that TRUNCATE only, inside the same transaction (`APPEND_ONLY_TABLES` registry in `_append_only.py`). Without this every Postgres test in CI would have failed.
- Rejected: keeping business money in `wallets` (B8: business money never mixes with personal money); storing roles as a Postgres array (no SQLite parity).

### What's involved
| Area | Path |
|---|---|
| Enums and CHECK helper | `app/db/models/_enums.py` (`BusinessStatus`, `BusinessRegistrationType`, `BusinessRiskRating`, `BusinessVolumeBand`, `OfficerIdType`, `OfficerIdentityCheck`, `OfficerScreening`, `BusinessDocumentStatus`, `BusinessAccountStatus`, `BusinessActorType`, `values_sql`) |
| Append only guard | `app/db/models/_append_only.py` |
| Models | `app/db/models/business.py`, `business_officer.py`, `business_document.py`, `business_verification_event.py`, `business_risk_rating_event.py`, `business_account.py`, `business_ledger_entry.py` |
| Migration | `alembic/versions/202612250001_business_customers.py` (off `202612230003`, cards C8; re-chained 2026-12-11) |
| Switches | `app/services/business_settings.py`, `app/services/app_setting_admin_service.py` (`EDITABLE_SETTINGS`), `app/core/config.py` (`BUSINESS_PRODUCTION_ALLOWED`, `BUSINESS_ANCHOR_MODES_ALLOWED`) |
| Tests | `tests/business/test_business_models.py`, `tests/business/test_business_settings.py`, `tests/pg/test_business_append_only.py`, factories in `tests/business/_factories.py` (placeholder identity numbers only) |

### Switches (all default off)
| Setting | Default | Who changes it |
|---|---|---|
| `business_enabled` | `false` | compliance, with approval |
| `business_qr_enabled` | `false` (also needs `business_enabled`) | compliance, with approval |
| `business_anchor_mode` | `fake` (`sandbox`, `live` also need the env list) | compliance, with approval |
| `business_identity_checker` | `noop` (`fake` for staging and tests) | compliance, with approval |
| `business_owner_threshold_percent` | `5` (1 to 25) | compliance, with approval |
| `business_daily_receive_limit` | ₦10,000,000 | ops, with approval |
| `business_balance_limit` | ₦20,000,000 | ops, with approval |
| allowed registration types | `Business_Name, Private_Incorporated` | code only (not a setting) |

### Verification
- Plan tests: `test_officer_bvn_only_ciphertext_bidx_last4` (no full number in any column of the raw row), `test_officer_repr_and_audit_mask_ids`, `test_events_append_only` (Postgres, all three tables, UPDATE, DELETE and TRUNCATE), `test_one_open_business_per_owner` (SQLite and Postgres), `test_business_account_balance_non_negative`; plus receive only ledger, document file or text and size cap, unknown status refused, and the switch readers (default off, production stop, unknown environments count as production, Anchor mode env list, garbage fails closed).
- Opus review: nothing blocking. Three should-fixes applied: the production stop became an allow list; `nin_last4` and an index on `nin_bidx` were added; model `server_default`s now match the migration. The nit (a stored row could widen the registration types) was fixed too.
- Local, bounded: the touched test files and `tests/pg/test_admin_audit_trigger.py` (the neighbour that shares the reset fixture), ruff check on `app tests`, ruff format on the new files.
- Migration: one head (`202612250001`), upgrade, downgrade, upgrade on a scratch Postgres 16, and the model to database comparison (`compare_type` and `compare_server_default` on) shows no drift on the business tables. Container removed.

### Operate / roll back
- Nothing to switch on. The switches stay off; the env stops stay at their defaults on staging and production.
- Roll back: revert the PR. The migration downgrade refuses while any `businesses` row exists (it would destroy KYB records and a ledger).

### Follow-ups
- B2 onwards per the plan. B3 seals documents with `sealed_bytes` and enforces the 30 day wait after a rejection.
- Merge order: re-chained 2026-12-11 off `202612230003` (cards C8, develop 9cea024e).

---

## B2: Anchor business client and fake

### What shipped
The interface every later task uses to talk to Anchor about a business (`AnchorBusinessApi`), a real HTTP client for it, and a fake that scripts every KYB outcome. Nothing calls it yet; with the switches off nothing can.

### Why
Anchor's business customer API (create a `BusinessCustomer`, officers, documents, KYB, a `CURRENT` account) is the second half of the review (B7). The plan builds everything against a fake first (no live business call until Adebayo's go per environment), so the fake has to be good enough to prove the whole journey on staging (Task B10).

### How
- **Docs re-read 2026-12-10** (creation, KYB, manage, deposit account, fetch documents). The parsers accept every spelling the docs use: industry with underscore (enum) or hyphen (examples); `percentageOwned` (request) or `percentOwned` (answers); `basicDetail` (create) or `detail` (answers); officer id as `officerId` (create answer) or `data.id` (add officer answer); document type as `documentType` or `type`.
- **Industry**: we store our own key (`commerce_physical_goods`), Anchor gets its enum value (`Commerce_PhysicalGoods`), mapped only at the edge (`business_schemas.INDUSTRIES`, 75 values from Anchor's list; `Nonprofits_NGOs` becomes `nonprofits_ngos`). An unknown key is refused before any call.
- **KYB status**: only `unverified` is documented for a business. `normalize_kyb_status` maps any casing or event suffix (`awaitingDocument`, `customer.identification.manualReview`, `REJECTED` ...) to one of `unverified, pending, awaiting_documents, manual_review, approved, rejected, reenter_information, error, unknown`. **Not verified against Anchor** until K6.
- **Documents**: the pre-onboarding list (`GET /documents?registrationType=&registrationDate=`) has no usable ids (all `"0"`), so it only names types; a customer's own documents (`GET /documents/{customerId}`) carry the ids uploads need. Upload is multipart with `fileData` and/or `textData` (RC, BN and TIN numbers go in `textData`, sent as a plain form field inside the multipart body). POSTs are never retried, like every Anchor create.
- **Officer roles**: Anchor takes one role per officer. The onboarding task decides how a director who also owns shares is sent (K2/K4 are open); the client sends `percentageOwned` only for `OWNER` ("applies only to OWNER").
- **Identity numbers**: officer BVN and ID number exist on `OfficerInput` in memory for the one request, hidden from `repr`. Anchor's answers carry full BVNs; the parsers never read `bvn` or `idDocumentNumber`. Every error from the business client has runs of 10+ digits redacted (Anchor may echo a BVN).
- **Account number**: the create answer's number is kept masked only (`******7470`); a full number in the answer is cut to its last four.
- **Mode and host guard**: `select_anchor_business_client(db)` returns the fake unless `business_anchor_mode` and `BUSINESS_ANCHOR_MODES_ALLOWED` both allow `sandbox` or `live`. A real client refuses to start when its mode does not match the host (`sandbox` must talk to a `*sandbox*` host, `live` must not), so a staging key cannot be pointed at production by a setting.
- **The fake** (`fake_business.py`): the outcome is a marker in the business description, `[kyb:approved|awaiting_documents|manual_review|rejected|reenter_information|error]` (none means approved). `awaiting_documents` asks again for `PROOF_OF_ADDRESS`; uploading it approves. `set_kyb_status` moves a business by hand (tests, staging). A `CURRENT` account opens only once approved (else 412 `AnchorKycRequired`, as Anchor). Freeze and unfreeze behave like the real ones (freeze returns False when already frozen).
- **Fake state across processes**: staging runs several web and Celery processes, so the fake keeps its state in Redis there (`anchor:fakebiz:*`, 30 days); dev and tests use memory. The fake stores no identity numbers (role, names and share only).
- **Fake document lists**: `Private_Incorporated` follows Anchor's example; the `Business_Name` list is our guess (Anchor does not document it, K5) and the FE guide will say so.
- Separate files (`business.py`, `business_schemas.py`, `fake_business.py`) instead of editing `client.py`, `schemas.py`, `fake.py` and `factory.py`: the cards client (#149) is changing those, and this keeps the two PRs independent.

### What's involved
| Area | Path |
|---|---|
| Interface, real client, selection | `app/integrations/anchor/business.py` |
| Shapes, industry map, status normaliser | `app/integrations/anchor/business_schemas.py` |
| Fake and its store | `app/integrations/anchor/fake_business.py` |
| Tests | `tests/integrations/test_anchor_business_client.py`, `tests/integrations/test_anchor_fake_business.py` |

### Verification
- Plan tests: `test_create_maps_industry_spelling` (all 75 values round trip, both spellings), `test_percent_owned_both_spellings`, `test_rc_number_sent_as_text_document`, `test_upload_multipart_fields`, `test_fake_scripts_every_outcome` (six outcomes), `test_mode_fake_by_default` (a stored `live` stays fake until the env lists it). Plus: create body and parsed answer (no BVN survives parsing), officer `repr` hides ids, add officer reads `data.id`, upload never retried, errors redact echoed BVNs, document lists, KYB trigger and `CURRENT` account body, full account number cut, status spellings, mode and host guard, the fake's awaiting documents flow, document lists per type, account only after approval, freeze round trip, officer add/update/remove, no identity numbers in the fake store, state shared between two fake instances on one store.
- Local: the two test files (39 pass), ruff check on `app tests`, ruff format on the new files.
- Not verified live: every Anchor shape above comes from the docs, not a capture. K6 (a sandbox way to get each KYB outcome) decides when the sandbox mode can be tried.

### Follow-ups
- B3 uses the client to fetch required documents; B4 calls create, upload and KYB, and confirms each webhook with `get_business_customer`.
- The fake's Redis store needs nothing on staging beyond the existing `REDIS_URL`.

---

## B3: Onboarding API (profile, officers, documents, submit)

### What shipped
`/api/v1/businesses`: a verified user creates a business profile, lists its directors and owners, uploads its KYB documents and submits it for review. Also: a second migration (`202612250002`, document history), an upload size middleware, and the FE guide `docs/fe-integration-guide-business.md` built from live captures. PR #159 (stacked on #155).

### Why
Plan 4.3 and 4.4: the customer half of business onboarding. Nothing after `submitted` exists yet (B4 sends it to Anchor, B5 is the admin review), so this task ends at a clean `submitted` record with everything the reviewers and Anchor will need.

### How
- **Gates, in order:** `business_enabled` (403 `FEATURE_DISABLED`), then eligibility (B1): tier 2 or above, a verified BVN, an Anchor wallet, normal standing. Otherwise 403 `BUSINESS_NOT_ELIGIBLE` with `reason` `verification` or `account`.
- **One open profile per person:** a service check, plus the partial unique index from B1 (a race answers 409, not 500). A 30 day wait after a rejection (`BUSINESS_COOLDOWN`, `retry_after`).
- **Owner is an officer (Review Focus 2):** a BVN whose blind index equals the user's is treated as self, and `is_self` with any other BVN is refused (`OWNER_DETAILS_MISMATCH`). The owner's names, middle name and date of birth come from the verified record (`AnchorAccount`, `users.date_of_birth`), never from the request. A missing record is refused (`OWNER_DETAILS_UNAVAILABLE`). A NIN on the self officer must match `users.nin_bidx` when the user has one.
- **Other officers:** names and date of birth as typed. BVN, NIN and ID numbers are encrypted write-only fields, returned masked. Linked to an existing user by `bvn_bidx` (not shown to the owner). The identity checker (`noop` by default, `fake` for tests) runs on add and again on any NIN or ID change.
- **5% rule (B5):** any unlisted remainder at or above `business_owner_threshold_percent` blocks submit (`OWNERSHIP_INCOMPLETE`, with `unlisted_percent` to 2 decimals). Known gap: many small holders that together pass 5% (K4).
- **Documents (B16):** the required list comes from the Anchor business client (the fake here). Files are sniffed by magic bytes (PDF, PNG, JPG), capped at 10 MB and sealed with `seal_bytes` bound to `business_document:<id>`. The TIN is `encrypt_pii`'d onto the business and shown masked. An upload of a type already present replaces it: deleted in `draft`, kept with `superseded_at` once past draft (it may have been reviewed or sent to Anchor). A partial unique index keeps one current document per type.
- **Edits:** allowed in `draft` and `changes_requested`. After verification (B18) an edit moves `active` to `under_review` (still receiving). There, officer changes must keep the officer and ownership rules (`CHANGE_INCOMPLETE`). The one exception is a total over 100%, which is the only way to move a share between owners; submit still refuses it.
- **Concurrency:** every write takes `SELECT ... FOR UPDATE` on the business row and checks the status again. A concurrent admin move or a double submit can't overwrite each other.
- **Screening carry over:** an officer re-added with the same BVN inherits the last non `not_run` screening result, so removing and adding back can't clear an open check.
- **Anchor down after a write:** create and edit answer with `required_documents: null` and `can_submit: false` rather than a 503 that would hide a committed save.
- **Upload size before spooling:** `BodySizeLimitMiddleware` answers 413 on a `Content-Length` over 10 MB plus 1 MB of multipart overhead. A chunked body is counted as it arrives. This runs before auth and the rate limiter, because Starlette would otherwise write the whole body to disk first.
- **Customer text:** neutral wording (no screening, AML or investigation words; `OFFICER_DETAILS_PENDING` says only that a check is running). No dashes: Anchor's document descriptions go through `_plain()`.
- **Alternatives rejected:** sending the owner's typed name and date of birth (the review showed it lets a typed identity onto a verified officer); hard deleting replaced documents (loses what compliance reviewed); allowing any edit after verification without the officer rules (an owner could drop every other owner while still receiving).

### What's involved
| Area | Path |
|---|---|
| Routes | `app/api/v1/endpoints/businesses.py`, registered in `app/api/v1/api.py` |
| Service rules | `app/services/business_service.py` |
| Status moves and events | `app/services/business_state.py` |
| Officer identity checker | `app/services/officer_identity.py` |
| Request shapes | `app/schemas/business.py` |
| Upload size cap | `app/middleware/body_size_limit.py`, registered in `app/main.py` |
| 422 scrub (`nin`, `text_value`) | `app/middleware/error_handler.py` |
| Document history | `app/db/models/business_document.py`, `alembic/versions/202612250002_business_document_history.py` |
| Tests | `tests/business/test_businesses_api.py`, `tests/business/test_body_size_limit.py` |
| FE guide and captures | `docs/fe-integration-guide-business.md`, `docs/fe-integration-captures/business/` |

### Verification
- Tests: `tests/business` (59 pass), plus the B2 Anchor test files (98 in all). They cover the gates, one profile and the cooldown, the owner BVN and NIN, verified owner details, the 5% rule, write-only identity numbers, document type, size, sealing and replacement, submit and its missing items, open screening and identity mismatch, edit windows, after-verification rules, the create race, the identity re-check, screening carry over, Anchor down after a save, the size middleware and dash stripping.
- Live: 37 calls against the real app under uvicorn (scratch Postgres and Redis, fake Anchor), all with the expected status, and no response echoing an identity number. Captures and their script are in `docs/fe-integration-captures/business/`.
- Migration `202612250002`: one head; upgrade, downgrade, upgrade on scratch Postgres.
- Opus review: nothing blocking. All 8 should-fixes and the nits are applied (above).
- Locally: ruff check on `app tests`; ruff format and mypy (advisory in CI) on the touched files; mypy shows only the codebase-wide `Column[...]` pattern.

### Operate / roll back
- Nothing is reachable while `business_enabled` is off (the default everywhere).
- Roll back the code by reverting the PR. The `202612250002` downgrade refuses while any superseded document exists. Archive those rows first.
- An upload limit at the proxy (`client_max_body_size`) would back up the middleware. Worth adding on staging and production when business opens.

### Follow-ups
- B4: done in its own PR (below).
- B5: the admin review that moves `submitted` on, and its reason text for `changes_requested`.
- K4: dispersed small holders under the 5% rule.
- Staging captures for this guide after merge (B10), with the fake client.

---

## B4: KYB with Anchor, webhook routing, KYB sweeper

### What shipped
After compliance approves (B5 will call it), a business is sent to Anchor for KYB, and Anchor's answers move it through our states. Anchor webhooks for business customers go to a business path that never touches a person's KYC, and the reverse. A 15 minute Celery sweep reads the status of every business still with Anchor. PR #161: commits `80ec33eb` (feature) and `23ceed58` (Opus review fixes), plus docs.

### Why
Plan 4.1 and 4.5: a business is only verified when Anchor's KYB approves it, and the same Anchor webhook types (`customer.identification.*`, `document.*`) arrive for people and businesses. Review Focus 1: a business event must never mark a person verified, and an individual event must never move a business.

### How
- **Send (`BusinessKybService.send_to_anchor`)**: needs `in_review`. Creates the Anchor business customer once, its officers, uploads every `uploaded` document to Anchor's slot, starts KYB, moves to `kyb_submitted`, then reads the status at once.
  - **A committed claim, not a lock across calls.** `kyb_send_started_at` is set in a short locked step and committed; a second send while it is set (15 minute TTL for a dead worker) gets `KybNotReady(reason="send_in_progress")`. No row lock is held across an `await` (a sync session in async code would stall the event loop against an owner edit). Any failure clears the claim.
  - **Never two Anchor customers.** `anchor_create_attempted_at` is committed before the create call. If it is set and there is still no `anchor_customer_id` (the answer was lost), the send stops with `KybCreateUnknown` and an ops alert (`business_kyb_create_unknown`); someone checks Anchor first.
  - **Resumable.** Each step commits (customer id, each officer id, each document `sent`), so calling again skips what is done.
  - **Officers, one id column per role.** Anchor takes one role per entry, so a person who is both director and owner is two entries (K2 open). `anchor_officer_id` is always the DIRECTOR entry, `anchor_owner_officer_id` always the OWNER entry. Ids are matched by role and name, then by position within the same role only. A resend removes officers we removed, updates the rest, adds new ones; a role change is a remove plus an add; Anchor's 404 on remove or update counts as done.
- **Apply (`apply_kyb_status`)**: status always comes from Anchor's `GET`, never from the webhook body. A read that started before the last applied read is dropped (`kyb_checked_at`), so answers never apply out of order. Mapping: `awaiting_documents` to `awaiting_documents`; `manual_review` to `kyb_manual_review`; `approved` to `verified`; `rejected` to `kyb_rejected` then straight to `in_review` (compliance decides); `reenter_information` to `changes_requested`; `error` stays put with one ops alert when it first appears (`kyb_last_status`); anything else stays put. Anchor's `detail` goes only into the internal event note, with digit runs of 6 or more redacted.
- **Awaiting documents.** The documents Anchor asks for become `rejected` (or a `missing` placeholder row), but only when Anchor's own slot says it holds nothing: a fresh upload Anchor has not reviewed yet stays `sent`. The owner may upload only those types; the upload is sent on at once and the status re-read. Each such upload writes a `kyb_document_uploaded` event; if the business is then approved, the `verified` event says so and `next_review_at` is set to now so compliance reviews documents it never saw.
- **Webhooks (`anchor_events.route_identification_event`, `route_document_event`)**: business when Anchor's type is `BusinessCustomer` or the id is in `businesses.anchor_customer_id`; a conflict (our map says business, Anchor says person) acts on neither. Flag off: stored and marked processed, nothing acted on; the sweep catches up once the flag is on.
- **Sweeper (`business_tasks.sweep_business_kyb`, beat every 15 min)**: up to 50 businesses in KYB, not read in the last 10 minutes, oldest first. One failure does not stop the rest, and a failing business is stamped so it goes to the back of the queue.

Rejected alternatives: holding `FOR UPDATE NOWAIT` across the whole send (deadlock risk, and the lock drops at the first commit anyway); trusting the webhook's event type (spoofable and unordered); marking every awaited type `rejected` without checking Anchor's slot (a fresh upload would be asked for again).

### What's involved
| Area | Files |
|---|---|
| KYB service | `app/services/business_kyb.py` |
| Webhook routing | `app/services/anchor_events.py`, `app/services/business_events.py` |
| Upload while awaiting | `app/services/business_service.py` (`upload_document`), `app/api/v1/endpoints/businesses.py` |
| Sweeper | `app/workers/tasks/business_tasks.py`, `app/workers/celery_app.py` (include and beat) |
| Models | `app/db/models/business.py` (`kyb_checked_at`, `kyb_last_status`, `kyb_send_started_at`, `anchor_create_attempted_at`, partial index `ix_businesses_kyb_sweep`), `app/db/models/business_officer.py` (`anchor_owner_officer_id`) |
| Migration | `alembic/versions/202612250003_business_kyb.py` (down revision `202612250002`) |
| Tests | `tests/business/test_business_kyb.py` (23) |
| FE guide and captures | `docs/fe-integration-guide-business.md` (KYB section), `docs/fe-integration-captures/business/kyb/`, `capture_kyb.py` |

### Verification
- Tests: `tests/business` plus the Anchor webhook files, 138 pass; the B2 Anchor client and fake files, the Anchor webhook files and `tests/workers/test_anchor_replay.py`, 156 pass; the neighbouring Anchor and beat test files (145) passed before the review fixes. The plan's names are all there (business event never touches user KYC, individual event never touches business, event confirmed by GET, awaiting documents records the list, reenter information, rejected back to compliance, every transition writes an event, illegal transition refused, flag off webhook stored not acted on) plus: send, resume, the claim and its TTL, the unanswered create, stale read dropped, fresh upload not asked for again, error alert once, redaction, the awaited upload through the API and its compliance flag, resend after changes, sweeper isolation and queue order, sweeper off.
- Live: 7 captures on the real app in process (fake Anchor; admin approval stood in by the script because B5 isn't built), all with the expected status, no identity number echoed.
- Migration `202612250003`: one head; upgrade, downgrade, upgrade on a fresh scratch Postgres; no drift between the business models and the migrated schema.
- Opus review: nothing blocking. The 7 should-fixes and the nits are applied (above).
- Locally: ruff check and format on the touched files; mypy (`--python-version 3.12`) shows only the codebase-wide `Column[...]` pattern.

### Operate / roll back
- Nothing runs while `business_enabled` is off: the sweep returns 0 and webhooks are stored without action.
- `KybCreateUnknown` alert: look the business up at Anchor by its ref (our business id). If the customer exists, set `anchor_customer_id` to it; if not, clear `anchor_create_attempted_at`. Then send again.
- A stuck claim clears itself after 15 minutes.
- Roll back by reverting the PR; the `202612250003` downgrade drops the new columns and the index (KYB progress stamps are lost; statuses stay).

### Follow-ups
- B5: the admin approve endpoint calls `send_to_anchor` (run it in Celery or after the response, not inside a request that holds a lock); reason texts.
- K2 (open): confirm with Anchor that a dual role person as two entries is right.
- K6: Anchor's real `requiredDocuments` and slot `submitted` behaviour while awaiting, checked on staging (B10).
- Pushes to the user on KYB status changes are not built.
- Two concurrent paths (sweeper and the upload endpoint) can send the same awaited upload twice; harmless (same slot) and left as is.

---

## B5: Admin review API and permissions

### What shipped
The compliance side of business onboarding: a review queue with the review clock, the business profile for reviewers, audited document downloads, claim, request changes (with neutral reasons the owner now sees), reject, approve, and screening decisions, behind five new permissions. Approve records the decision and queues the send to Anchor in Celery, so no request holds a row lock across Anchor calls. A business with a PEP officer needs a super admin, or two people through the approvals inbox. Migration `202612250004` adds `businesses.review_reason_codes`. Commits `454a8b77` (feature), `0242311a` (Opus review fixes), plus docs.

### Why
Plan 4.1, 4.4 (admin table), 4.7 (tipping off), 4.9 and Task B5. B3 and B4 let an owner submit and let Anchor run KYB, but nothing moved `submitted` on: compliance had no way to review, ask for changes, refuse or approve, and the owner had no reason text for `changes_requested`. Review Focus 4: officer identity numbers must never leave as more than a mask, to any admin role.

### How
- **Permissions** (`app/services/admin_permissions.py`):

| Permission | Roles | Allows |
|---|---|---|
| `business.view` | super admin, compliance, support | queue, profile (no screening, PEP, identity check, risk reasons, internal notes) |
| `business.review` | super admin, compliance | claim, request changes, reject, screening decisions, document downloads, reason lists |
| `business.approve` | super admin, compliance | approve a business with no PEP officer |
| `business.approve_pep` | super admin | approve a PEP business directly |
| `business.approve_pep.request`, `.approve` | compliance (request and approve), super admin (approve) | the two person PEP approval |

- **The send only sends what was approved this round** (Opus review fix). The Celery task calls `send_to_anchor(..., require_approval=True)`: inside the claim lock it needs a `compliance_approved` event newer than the last real move into `in_review` (`current_review_round`), and no open screening match or failed identity check now. A retry that outlives a request for changes and a new claim ends `not_ready:not_approved`; a reopened check ends `not_ready:checks_open`. If a send outlives its 15 minute claim and the business moved meanwhile, the claim is freed and nothing moves (`not_ready:moved`).
- **Approve without a lock across Anchor.** `BusinessAdminService.approve` takes the row lock, checks (`in_review`, no send running, no unanswered create, no open screening match, no failed identity check), writes a `compliance_approved` event (from = to = `in_review`) and the `business.approve` audit row, commits, and only then queues `send_business_to_anchor`. The task calls `BusinessKybService.send_to_anchor`, which claims the send itself and moves `in_review` to `kyb_submitted` with the approving admin as actor. `KybNotReady` (moved on, or a send already running) and `KybCreateUnknown` (ops already alerted) end the task quietly; an `AnchorError` is retried 3 times with back off (1, 2, 4 minutes), then an ops alert `business_kyb_send_failed`. A failed enqueue is logged; the business stays `in_review` with the approval on record, and approving again queues it again.
- **PEP.** With a PEP officer, a super admin approves directly. Compliance gets **202** and a `business.approve_pep` request in the approvals inbox; a different admin with `business.approve_pep.approve` approves it, and the executor repeats every check, records the approval as the approver (with `approval_id` on the audit row) and queues the send after the commit. Break glass is off for this action. The request stores the review round (`review_round`, set by the server); a request from an earlier round answers 409 `APPROVAL_STALE`.
- **Screening decisions** (`POST .../officers/{id}/screening`), only on a `possible_match`: `false_positive` clears it, `pep` clears it and marks the officer a PEP, `sanctions` confirms it (approval stays blocked; B6 adds the automatic reject and AML case).
- **Request changes and reject.** Request changes takes one or more codes from `CHANGE_REASONS` (neutral customer text, no dashes) and an internal note; the owner sees the codes and texts under `review_reasons` on `GET /businesses/me`, and a resubmit clears them. Anchor's `reenter_information` now sets `OTHER_DETAILS`. Reject takes an internal code from `REJECT_REASONS` (`screening_match` among them) and a note; the owner only ever sees `BUSINESS_NOT_APPROVED`, "We are unable to approve this business profile.", and the B3 30 day cooldown applies. Both are refused while a send to Anchor runs.
- **Queue and clock.** Oldest first; the clock starts at the last submission, or again when Anchor refuses and the business comes back to `in_review` (`review_started_at`); due time from AML N7 (high risk 1 business day, medium 3, low 7, weekends skipped); `overdue=true` is filtered in Python (business days), capped at 1000 rows.
- **Audit.** Every write writes its chained audit row in the same transaction (`business.claim`, `business.request_changes`, `business.reject`, `business.approve`, `business.screening_decision`); the profile GET writes `business.view`; a document download writes `business.document_download` and commits it before any byte is returned. No audit row holds an officer identity number.
- **Step up.** Approve, reject, screening decisions and downloads need a second factor proved in the last 5 minutes (`STEP_UP_REQUIRED`).

Rejected alternatives: calling `send_to_anchor` inside the approve request (a slow Anchor holds the request and its session); a background task in the request (lost on a restart, no retries); support downloading documents (identity documents carry full ID numbers); a new state for "approved, sending" (the claim and the `compliance_approved` event already say it, without touching the B4 state machine).

### What's involved
| Area | Files |
|---|---|
| Service | `app/services/business_admin_service.py` |
| Neutral reasons | `app/services/business_review_reasons.py` |
| Routes | `app/api/v1/endpoints/admin_businesses.py`, `app/api/v1/api.py` |
| Permissions and PEP approval | `app/services/admin_permissions.py`, `app/services/admin_approval_actions.py` (`business.approve_pep`) |
| Celery send | `app/workers/tasks/business_tasks.py` (`send_business_to_anchor`, `run_kyb_send`) |
| Owner view | `app/services/business_service.py` (`review_reasons`, cleared on submit), `app/services/business_kyb.py` (reenter sets a reason) |
| Model and migration | `app/db/models/business.py` (`review_reason_codes`), `alembic/versions/202612250004_business_review_reasons.py` |
| Tests | `tests/business/test_business_admin.py`; pin tables `tests/api/test_admin_permissions.py` (GOLDEN, REPRESENTATIVE) and `tests/api/test_admin_audit_log.py` (WRITE_CASES) |
| FE guide and captures | `docs/fe-integration-guide-business.md` (admin section), `docs/fe-integration-captures/business/admin/`, `capture_admin.py` |

### Operate / roll back
- Admin routes work with `business_enabled` off (nothing reaches them without submitted businesses); approve refuses with `FEATURE_DISABLED` so no Anchor call is queued.
- `business_kyb_send_failed` alert: check Anchor reachability, then approve again (the send resumes; nothing is sent twice).
- Roll back by reverting the PR; the `202612250004` downgrade drops `review_reason_codes` (owners lose the reason text; states stay).

### Verification
- Tests: `tests/business/test_business_admin.py` 30 (the plan's seven names: every business admin route has a permission, approve blocked with an open match, PEP approval needs the PEP permission, document download audited, support cannot see screening, rejection text has no AML words, admin never sees full officer ids; plus the queue clock, claim, request changes reaching the owner and clearing on resubmit, reject with cooldown, writes refused while a send runs, the approve then Celery send, the two person PEP flow, screening decisions, and one test per review fix). With `tests/business/test_business_kyb.py`: 53 pass. Pin tables and neighbours (`tests/api/test_admin_permissions.py`, `tests/api/test_admin_audit_log.py`, `tests/services/test_admin_permissions.py`, `tests/services/test_admin_approval_service.py`, the other `tests/business` files): 242 pass. The full suite is CI's.
- Live: 37 captures on the real app in process against the scratch Postgres and Redis, fake Anchor (`docs/fe-integration-captures/business/admin/`), every status as expected, no identity number in any body. Not from the API: admin sign in (sessions made by the app's own session store), the Celery worker (the same task run right after approve), screening matches (set in the database until B6).
- Migration `202612250004`: one head; upgrade, downgrade, upgrade on the scratch Postgres; `alembic check` shows nothing for the business tables (only older, unrelated drift).
- Opus review: nothing blocking. Three should-fixes (send needs this round's approval; support saw internal reject codes; a PEP request outlived its round) and two nits (clock after a partner refusal; a moved business kept the claim) applied, each with a test.
- Locally: ruff check and format on the new files; mypy (`--python-version 3.12`) shows only the codebase-wide `Column[...]` pattern and the existing untyped helpers in `admin_approval_actions.py`.

### Follow-ups
- B6: screening provider (sets `possible_match`), automatic reject and AML case on a confirmed sanctions match, risk rating changes, suspend and reactivate (`business.suspend`), rescreen.
- B9: the admin console screens on these routes (FE guide admin section).
- No push or email to the owner on changes requested or rejection yet; the app sees it on `GET /businesses/me`.
- A lost Celery enqueue has no automatic backstop: the console shows `kyb_send_queued: false` and the reviewer approves again.
- Open decisions carried (not blocking): K2 dual role officers as two Anchor entries; `OWNERSHIP_OVER_100` allowed transiently after verification.
- Rebase note: the stack's admin pin tables (GOLDEN, WRITE_CASES) will need the routes develop added since; resolve at re chain time.

---

## B6: AML additions for business accounts

### What shipped
Screening of directors, owners and the business name; a business risk rating that rules raise and two admins lower; suspend, reactivate and an account freeze that lifts only our own; a periodic review; the ₦10,000,000 corporate line in the large transaction export; and four alert only monitoring rules (R16 to R19). Branch `feature/business-aml`, migration `202612290001` (on `202612280001`).

### Why
Anchor requires AML before live access (decision B11 to B13, plan 4.3 and 4.7). Until now officers were never screened (`screening: not_run`), no admin could suspend a business, and large business money was invisible to the reports.

### How
- **Screening** (`business_screening.py`): every officer and the registered name go through the AML `ScreeningService` when an officer is added or changed, at submit, on a name change, on rescreen and at each review. A match blocks submit (`BUSINESS_DETAILS_PENDING` or `OFFICER_DETAILS_PENDING`, neutral words) and approval. A false positive or accepted PEP is not raised again for the same person (matched by BVN blind index) while the name and birth date are the same; a confirmed sanctions match is never skipped. An officer with an open or confirmed match cannot be removed by the owner. Screening never sets anything a customer can read.
- **Confirmed sanctions** (`business_compliance_service.confirmed_sanctions`): risk high, AML case on the **owner** with the R13 alerts (cases are kept on a person), and the business is rejected (not yet verified) or suspended (verified). It can never be reactivated while the match stands.
- **Risk** (`business_risk_service.py`): high for a PEP officer, a foreign officer, a screening match, a high risk industry (betting, money transfer, real estate, used cars) or registration under 6 months. Rules only raise. Lowering high needs a second admin (`business.risk_lower`); the reasons that admin saw are accepted, a new one raises again, and new evidence after the request makes the approval fail (`RISK_RATING_NEW_EVIDENCE`).
- **Suspension** (`business_freeze_service.py`): a business is suspended while compliance holds it or its owner is suspended or closed (an owner who is only restricted keeps receiving). `apply_state` moves the status in the caller's transaction; `converge` freezes the account at the partner under the account row lock, claims only a freeze we placed and lifts only that one. Run after every owner access change, after suspend or reactivate, and daily at 03:53.
- **State machine**: B6 adds `verified -> suspended`, `suspended -> verified | under_review` and every state before verification `-> rejected`. A business that got its account while suspended is lifted to `active`, not `verified`.
- **Reactivate**: direct only for the reasons users are lifted for directly; anything else needs a second admin (`business.reactivate`), bound to that suspension (`APPROVAL_STALE` if suspended again since).
- **Periodic review** (`business_review_service.py`, daily 04:07): recompute risk, set a missing review date, and once per due date screen again and raise alert `R20` on the owner. High risk yearly, others every three years. `complete-review` also returns an `under_review` business to `active` (there was no path back before).
- **Cash report**: `GET /admin/aml/reports/ctr` adds business account money of ₦10,000,000 or more (inclusive) with `account_type: "business"`; personal rows keep ₦5,000,000. One large merchant payment can show on both sides, on purpose.
- **Rules** (`services/aml/rules/business.py`): R16 received more than the declared monthly band in 30 days; R17 many payers who joined in the last 7 days; R18 the owner paying their own business 3 times in a week; R19 ₦1,000,000 or more within 90 days of CAC registration. High risk businesses have tighter thresholds. They follow `aml_engine_mode`; with it off nothing is raised.
- Rejected: an AML case with the business as its subject (the case table needs a user; the business id is in the note and alert context); a new "review task" table (an alert already has owner, due date and queue).

### What's involved
| Area | Files |
|---|---|
| Services | `app/services/business_screening.py`, `business_risk_service.py`, `business_freeze_service.py`, `business_compliance_service.py`, `business_review_service.py` (all new) |
| Hooks | `business_service.py`, `business_admin_service.py`, `business_kyb.py`, `user_access_service.py` |
| AML | `aml/screening.py` (`ignore`, `alert_context`), `aml/watchlist_service.py` (business rows are decided on the business), `aml/rules/business.py`, `aml/alert_admin.py` (R20), `aml/str_export.py` |
| Admin | `api/v1/endpoints/admin_businesses.py` (6 new routes), `admin_permissions.py` (`business.suspend`: compliance, super admin), `admin_approval_actions.py` (2 actions, no break glass) |
| Worker | `workers/tasks/business_tasks.py`, `workers/celery_app.py` (2 daily beats) |
| Model, migration | `businesses.compliance_suspended_at`, `compliance_suspend_reason`, `suspended_from`; `business` added as a screening subject; rules R16 to R19 seeded |

### Verification
- `tests/business/test_business_aml.py`, including the plan's nine B6 tests (`test_merchant_payment_writes_both_facts` is in the B8 file).
- Neighbours (bounded): `tests/business/`, screening, STR export, case service, AML alerts, watch list, reports, admin permissions, audit log, user access.
- Updated pins: 6 routes in the permission table and audit write cases, business route count 9 to 15, rule count 14 to 18.
- Migration: one head; upgrade, downgrade, upgrade on a scratch Postgres 16.
- Imports and the new tests also run on Python 3.11 (CI's version).

### Operate / roll back
- **B6 does not lift the 503 `PAYMENTS_UNAVAILABLE` on staging.** That refusal comes from the business partner client still being the fake while the payer money client is real (see B8, "Fake mode"). Lifting it needs `BUSINESS_ANCHOR_MODES_ALLOWED` to include `sandbox` and the setting `business_anchor_mode=sandbox`, which needs Adebayo's go.
- Alerts only appear when `aml_engine_mode` is `shadow` or `live`; screening, suspension, the report and R20 work whatever it is.
- Screening uses the provider set for AML (`noop` today) plus the internal watch list. With `noop`, only the watch list finds anything.
- Businesses that existed before this: the daily run rates them and sets a review date; officers still `not_run` are screened at approve.
- Roll back: revert the PR. The downgrade fails while business **name** screening rows exist (they are evidence); it removes R16 to R19 and the three columns.

### Follow-ups
- Admin console: rescreen, name screening decision, risk rating and history, suspend, reactivate, complete review (FE guide admin section).
- A director who is also a Timpbills user with a confirmed match is handled through the case; their personal account is not held automatically.
- Officer changes made after verification are not sent to the partner again (B18).
- The declared industry list has no crypto or jewellery value; compliance raises those by hand.
- A missed freeze queue is repaired by the daily run, so up to a day late at the partner; the payment check reads the owner live, so no money gets in meanwhile.

---

## B7: Business account opening and receive only ledger

### What shipped
A verified business gets its own Anchor `CURRENT` account, opened by the backend, mirrored in `business_accounts` with an append only, receive only ledger; the owner can read it at `GET /api/v1/businesses/{id}/account`. Branch `feature/business-accounts`, migration `202612250005`.

### Why
Decision B8: a business's money lives in its own account and ledger, never in the owner's personal wallet. Decision B9: this framework only receives. Task B8 (merchant QR) needs an account to pay into and a ledger function to record each payment.

### How
- **Opening** (`BusinessAccountService.open_account`): only for `verified`. A committed claim (`businesses.account_open_started_at`, `UPDATE ... RETURNING`, 10 minute TTL) means no row lock is held across Anchor calls and two workers never both call Anchor. The time written is the claim's token: a worker only clears its own claim, so one that outlived the TTL cannot free a claim another worker took over; if two accounts still land, the second is not dropped silently (ops alert `business_account_duplicate_at_anchor` with both ids). Adoption prefers an `ACTIVE` account. Anchor's list of the customer's accounts is read **before** creating one, so a create that timed out but landed is adopted, not repeated (two accounts at Anchor raise an ops alert). Then the account row is written and the business moves `verified -> active` (event `account_opened`, actor `system`). Any Anchor failure releases the claim and leaves the business `verified`.
- **Triggers**: the 15 minute business sweep (`open_due`, the backstop), the KYB webhook handler, and the Celery KYB send task, each right after the KYB status is applied. The KYB state machine itself is unchanged.
- **Ledger** (`credit`): one `in` entry per paying transaction (unique `payer_transaction_id`) and the mirror balance raised by the same amount, under the `business_accounts` row lock, in the caller's transaction. A replay returns the first entry; the same transaction with other details raises. Money already at Anchor is recorded even if the account was frozen meanwhile. Only source `merchant_qr` exists.
- **Reconcile** (`reconcile_business_ledgers`, nightly 03:41 UTC): mirror vs `sum(ledger)` read in one statement (a credit landing mid run is not a false alarm), then Anchor's ledger balance vs mirror (skipped for 10 minutes after a credit). No transaction is held open across the Anchor calls. A mismatch raises an ops alert (`business_ledger_drift`, `business_anchor_drift`, ids and kobo only); nothing is repaired automatically. It runs whatever the switches say. It also fills in a masked number that was unknown at opening.
- **No money out** (B9): no route, service function or code path lowers a business balance; `test_no_money_out_path_exists` pins the routes, the service's public names and a source scan, and the ledger CHECK refuses `direction = 'out'`.
- Rejected alternatives: opening inside `apply_kyb_status` (would change the B4 state machine and every B4 test that ends `verified`); a Redis lock for the claim (the B4 claim column pattern is DB only and testable on Postgres); holding the business row lock across the Anchor create.

### What's involved
| Area | Files |
|---|---|
| Service | `app/services/business_account_service.py` (new) |
| Wiring | `app/workers/tasks/business_tasks.py` (sweep, send task, reconcile task), `app/services/business_events.py`, `app/workers/celery_app.py` (beat `reconcile-business-ledgers-daily`) |
| Anchor | `app/integrations/anchor/business.py` (`get_account_numbers`, `get_balance` on the protocol, inherited from `AnchorClient`; `mask_account_number` public), `fake_business.py` (both, plus `credit_account` for tests) |
| API | `GET /api/v1/businesses/{id}/account` in `app/api/v1/endpoints/businesses.py` |
| Model, migration | `businesses.account_open_started_at`; `alembic/versions/202612250005_business_account_open.py` |
| Tests | `tests/business/test_business_accounts.py`, `tests/pg/test_business_account_concurrency.py`; B4 and B5 tests that ended at `verified` after a webhook, sweep or send now end at `active` |
| Docs | FE guide section "Business account (Task B7)", captures `docs/fe-integration-captures/business/account/` |

### Verification
- `tests/business/test_business_accounts.py` (18): the plan's `test_account_opened_only_after_verified`, `test_open_account_idempotent_after_timeout`, `test_ledger_append_only_and_balance_matches_sum`, `test_nightly_ledger_reconcile_alerts_on_drift`, `test_no_money_out_path_exists`, plus claim takeover, moved on while opening, Anchor KYC not complete, the three triggers, the endpoint, and the beat entry.
- `tests/pg/test_business_account_concurrency.py` (Postgres): two opens make one account at Anchor; two concurrent credits keep balance equal to the ledger; a concurrent replay credits once. Each was checked to fail with its guard removed (the claim, the account row lock, the replay check).
- Opus review: nothing blocking; 3 should fixes applied with tests (reconcile reads mirror and ledger in one statement; claim token on release plus a duplicate alert; the race test asserts the winner and the loser); nits applied (adopt an active account, replay check covers source and transfer id, no idle transaction in reconcile).
- Neighbours: all of `tests/business/` and the Anchor business client and fake tests (168 passed); admin permission, contact masking, pocket task pins.
- Migration `202612250005`: one head, upgrade, downgrade, upgrade on a scratch Postgres.
- Live captures: 7 calls against the app in process with the fake partner (`[B7-NN]`).

### Operate / roll back
- Nothing runs while `business_enabled` is off, except the nightly reconcile (which only reads, and has nothing to read until an account exists).
- An ops alert `business_ledger_drift` or `business_anchor_drift` needs a human: compare the ledger rows with Anchor's account statement; never edit `balance` by hand without a ledger reason.
- A business stuck `verified`: check `account_open_started_at` and the logs (`business account: open failed`); the next sweep retries after the claim TTL.
- Roll back: revert the PR; the migration downgrade drops only the claim column.

### Follow-ups
- B6 (waiting for AML Tasks 8, 10, 11): freezing the business account on suspension (`compliance_frozen_at`), risk, screening.
- B8: the merchant QR payment calls `credit`; the business receive limits (B10) are checked there.
- No push or inbox message to the owner when the account opens.
- `business_anchor_drift` also fires every night for money that reached the Anchor account outside this ledger (a direct bank transfer to the real account number, a fee). Expected until payouts and statements exist: ops should read it as "money at Anchor we have not recorded".
- `open_due` takes the 50 oldest verified businesses; one that keeps failing stays at the head. Only matters with more than 50 failing at once.
- Anchor's real account number arrives by `accountNumber.created`; we read it with `get_account_numbers` and keep only the last 4. Not checked against Anchor (fake partner, K6).

---

## B8: Merchant QR and paying a business account

### What shipped
A business that can receive (`active` or `under_review`, account `active`, owner not suspended or deleted) gets a merchant QR (kind `M`); a payer scans it, sees the registered name and the verified mark, and pays through the unchanged `POST /api/v1/transfers/p2p`. The money goes by one Anchor book transfer into the **business** account and is recorded in the business ledger; never in a personal wallet. Also merchant request QRs (set amount, single use), the owner's code reset, the business side payment facts, and the business receive limits (B10). Branch `feature/business-merchant-qr`, migration `202612250006`, built on B7 (#174).

### Why
Decision B8 (business money never mixes with personal money) and the plan's Task B8: customers must be able to pay a verified business by QR, the business must see it in its own account, and AML (Task 6b facts, B6 later) needs a fact for both sides.

### How
- **Codes** (`app/services/scan_code.py`): kind byte `M`, AES SIV, `M | business id (16) | merchant_epoch (uint16)`. Reset bumps `businesses.merchant_epoch` under a row lock (5 a day, Redis counter `reset:merchant`); an old epoch resolves as `QR_CODE_INACTIVE`.
- **Resolve** (`scan_to_pay_service.resolve`): a merchant code or merchant request checks `payable_business` (switch, business status, account status, owner state) and returns `business_name` and `verified_business: true`, never a personal name. The `recipient_ref` carries `rcp` = business id and claim `biz`. `P2PRecipientService.read_ref` refuses any ref with `biz`, so money requests and favourites can never target a business id as a person.
- **Routing** (`transfers.send_p2p`): a ref with `biz` goes to `BusinessPaymentService.pay`; everything else to `AnchorMoneyService.send_p2p` as before.
- **Paying** (`app/services/business_payment_service.py`, the card funding outbox shape):
  - Under the payer's Redis money lock: the P2P switch, payer account not frozen, `ensure_ready`, spend lock, `MIN_TRANSFER`, `OutboundLimitService.check` (business payments count as `p2p_sent`), `spendable_now` (includes open business payments), `TransactionGate.enforce(rail="p2p", counterparty_key="business:<id>")`.
  - Business limits (B10): received today (Lagos day) plus open payments plus the amount within `business_daily_receive_limit`; balance plus open plus the amount within the balance limit. Checked unlocked, then again under `FOR UPDATE` on `business_accounts` until the row commits. A breach is 422 `RECIPIENT_CANNOT_RECEIVE`.
  - One commit writes the payer's `p2p_sent` transaction (pending, counterparty `business:<id>`) and the `business_payments` row (`pending`). Then one Anchor book transfer, payer deposit account to business deposit account, reference `<tx ref>-m`; it is never sent twice. A lost answer marks the row `submitted` and it is looked up by reference.
  - On `COMPLETED`, one commit: payer mirror debit (`ForcedDebit.anchor_mirror`, key `business_payment:<row>`), business ledger `credit` (source `merchant_qr`), business side fact, row `completed`, transaction `success`. A mirror short locks the payer's spending (as cards).
  - Failure fails the row and the transaction; nothing is credited.
- **Sweeper** (`sweep_business_payment_rows`, every minute): due `pending`/`submitted` rows (SKIP LOCKED): look up by reference; absent 3 times and older than 10 minutes fails the row as `absent`; such a row is looked up hourly for 24 hours and reopened if it turns up; ops alert after 1 hour stuck.
- **Webhook** (`anchor_events.handle_book_transfer`): a book transfer matching a business payment is applied by the business service and returns before the P2P planner, so it can never be settled as a P2P credit to a wallet.
- **In flight**: `AnchorMoneyService.in_flight_outbound_total` includes the payer's open business payments, so the same money cannot be promised twice across P2P, bank, card and business.
- **Facts**: the payer fact through `TransactionService.create(counterparty=business_counterparty(...))`; the business fact in `business_payment_facts` (keyed by ledger entry: payer transaction, counterparty, owner payment flag, device, IP). An owner paying their own business sets `owner_payment` on the row and the fact (the AML rule reads it in B6).
- **Merchant request QRs**: `qr_payment_requests.business_id` (nullable); `POST /scan/request-code` with `merchant: true`; claimed once, like personal requests.
- Rejected alternatives: reusing the P2P book transfer purpose (its settle path credits the recipient's **wallet**); a `TransactionFlag` for owner payments (needs an admin `set_by`); a ledger row on a user transaction for the business side (the business has no user transaction).

### What's involved
| Area | Files |
|---|---|
| Service | `app/services/business_payment_service.py` (new) |
| QR | `app/services/scan_code.py`, `app/services/scan_to_pay_service.py`, `app/schemas/scan_to_pay.py`, `app/api/v1/endpoints/scan_to_pay.py` (`GET /transfers/scan/merchant-code`, `POST /transfers/scan/merchant-code/reset`) |
| Pay route | `app/api/v1/endpoints/transfers.py`, `app/services/p2p_errors.py` (`RECIPIENT_CANNOT_RECEIVE`), `app/services/qr_errors.py` (`MERCHANT_NOT_AVAILABLE`), `app/services/p2p_recipient_service.py` (`biz` claim refused) |
| Money | `app/services/anchor_money_service.py` (in flight), `app/services/anchor_events.py` (webhook routing), `app/services/transaction_facts_service.py` (`business_counterparty`) |
| Anchor | `app/integrations/anchor/business.py` (book transfer methods on the protocol), `fake_business.py` (book transfers, hold, settle, fail) |
| Worker | `app/workers/tasks/business_tasks.py`, `app/workers/celery_app.py` (beat `sweep-business-payments-every-minute`) |
| Model, migration | `app/db/models/business_payment.py` (`business_payments`, `business_payment_facts`), `QrPaymentRequest.business_id`; `alembic/versions/202612250006_business_merchant_payments.py` |
| Tests | `tests/business/test_business_merchant_qr.py`, `tests/pg/test_business_payment_concurrency.py`, `tests/services/test_scan_code.py` (one example byte changed: `M` is now merchant) |
| Docs | FE guide section "Merchant QR and paying a business (Task B8)", captures `docs/fe-integration-captures/business/merchant/` |

### Verification
- `tests/business/test_business_merchant_qr.py` (18): the plan's 11 B8 tests, B6's `test_merchant_payment_writes_both_facts`, plus a merchant ref refused for requests and favourites, pending then settled, a lost answer looked up and not resent, a refused transfer crediting nothing, a never sent row failed as absent, and a webhook applied as a business payment and not P2P.
- `tests/pg/test_business_payment_concurrency.py` (Postgres): two payers racing at the receive limit, one passes; checked to fail with the account row lock removed.
- Neighbours (bounded): scan to pay API, scan code, P2P send, book P2P webhooks, B7 accounts, KYB, facts, recipient service, in flight reconcile, book sweep, pockets, AML tasks, P2P money service: all passed.
- Migration `202612250006`: one head, upgrade, downgrade, upgrade on a scratch Postgres; no model drift on the new tables.
- Opus review: one blocking finding fixed (the fake business client paired with a real money client would have debited real payers' mirrors with no money moving: `pay` now refuses with 503 `PAYMENTS_UNAVAILABLE`, `test_fake_business_client_refused_with_real_money_client`, checked to fail without the guard); a REVERSED transfer after completion now raises an ops alert (`test_reversal_after_complete_alerts`); nits applied (rollback before a refused limit re check frees the account lock; the found after absent alert names a merchant request that may have been paid twice). The review found no path from business money to a personal wallet.
- Live captures: 20 calls against the app in process with the fake partner (`[B8-NN]`).

### Operate / roll back
- Off unless `business_enabled` and `business_qr_enabled` are both on. The sweeper runs every minute whatever the switches say (it only touches open rows).
- **Fake mode:** with `business_anchor_mode` = `fake` (the default) a payment only goes through when the money client is the money fake too (local, tests, captures). Where the money client is real (staging, production) `POST /transfers/p2p` to a business answers 503 `PAYMENTS_UNAVAILABLE` and writes nothing, so no payer is ever debited for money that did not move. Business payments on staging therefore wait for B10's real client.
- Ops alerts (`[Timpbills ops] Business payments: ...`): stuck over an hour, mismatch between our row and Anchor's answer, mirror short, found after absent (follows Anchor on its own), completed at Anchor after we failed it and reversed after we completed it (both need a hand reconcile). Each names the row id; check Anchor by the row's `reference` before touching anything.
- Roll back: switch `business_qr_enabled` off (codes resolve inactive at once); revert the PR; the downgrade drops both tables and the request column. Do not downgrade while rows are `pending` or `submitted`.

### Follow-ups
- B6 (waiting for AML Tasks 8, 10, 11): rules reading `business_payment_facts` (owner payment, structuring), CTR, freezing the business on suspension.
- Pushes to the payer and the owner for business payments (none yet).
- A reversal after completion is only alerted: nothing gives the money back on our side automatically (needs payouts or an admin adjustment flow).
- A merchant request QR can be paid twice if its first payment failed as absent and later turned up (short window; the alert names the request).
- B10 staging run with the real business client: book transfer into a `CURRENT` account, webhook shape, timings.

---

## B10: Staging proof against the Anchor sandbox (2026-12-14 and 15)

### What shipped
A real run of the business framework on staging with `business_anchor_mode=sandbox` (Anchor's sandbox, no real money): onboarding, review, approval and the send to Anchor. It found five backend problems, all fixed and merged. It could **not** prove verification, the business account, the merchant code, a payment, or suspend with freeze, because the sandbox never finished KYB. Captures and the FE guide section carry the real responses. Docs PR: the one that adds this section.

| Piece | Reference |
|---|---|
| Staging env line `BUSINESS_ANCHOR_MODES_ALLOWED=sandbox` (the second switch; the setting alone silently stays fake) | backend #193 |
| Send the proprietor's BVN as `businessBvn`; a plain 400 or 422 refusal frees the create marker | #198, `docs/sop/2026-12-15-business-anchor-business-bvn.md` |
| Director share 0; phones in Anchor's 11 digit local form | #200, `docs/sop/2026-12-15-business-anchor-officer-fields.md` |
| Officer address, phone, email and a title from Anchor's list are required to submit (decided by Adebayo) | #201, `docs/sop/2026-12-15-business-officer-required-details.md` |
| Documents Anchor had no slot for at the create are sent on a later read | #202 |

### Why
The business plan left Anchor's business behaviour open (questions K1 to K6). Only the real sandbox could answer them, and the fake client had hidden each of these gaps.

### How the run went (decisions)
- One staging business, one test owner, sandbox only, flags on for the run and off after (`business_enabled`, `business_qr_enabled` false and `business_anchor_mode` fake again at the end).
- The sandbox refuses a create one field at a time, so each refusal was read with a one off script in the api container that printed only the status and Anchor's detail. A probe create with made up identity data (in memory, never saved) found the full list at once; it left one stray sandbox customer that blocked the real business name, so the business was renamed.
- The owner BVN for the officer was read once on staging, passed straight into the request and never shown or saved (Adebayo's yes).
- Rejected: editing the database to push the business to `verified`. That would have proven nothing about Anchor.

### What's involved
Captures `docs/fe-integration-captures/business/staging/` (README), FE guide section "Staging run (Task B10)", the backend PRs above. Run scripts and the ledger: `timp/docs/ledgers/2026-12-14-business-b6/` (outside this repo).

### Verification
| Proven live on the sandbox | Not proven |
|---|---|
| Anchor's own required document list; create accepted; officers and documents sent; KYB started and read as `pending`; request changes and resubmit loops; admin risk rating up, down and second admin approval; refusals for suspend, reactivate and unverified account and merchant code | KYB result (`verified`, rejected, awaiting documents), account opening and balance, merchant code and QR, paying a business, suspend with freeze and lifting it, screening decisions, complete review, other registration types |

### Operate / roll back
Staging settings are back to off and fake. The business `6962443e...` stays at `kyb_submitted` on staging (name "Placeholder Staging Traders Two") with Anchor sandbox customer `179734314216141-anc_bus_cst`; with the switches off nothing touches it. A second sandbox customer from the probe exists (`179733930942422-anc_bus_cst`, made up data). To finish the proof: have Anchor approve the sandbox customer (their dashboard or support), turn the switches on again, let the sweep move the business to `verified`, then capture the account, merchant code, payment, suspend and freeze.

### Follow-ups
- Ask Anchor how to complete a sandbox business KYB (K6), then finish the proof above.
- The mobile app has no business screens: it needs the officer form (address, phone, email, title picker from `officer_titles`) and the review states (plan B19).
- Admin console gaps (officer decision, name screening decision, rescreen, risk rating and history, suspend and reactivate with hold, complete review, CTR business rows) are in the shared notes of this session.
- Officer changes after verification are not synced to Anchor (B18); no crypto or jewellery industry; a linked user officer is not held personally.

