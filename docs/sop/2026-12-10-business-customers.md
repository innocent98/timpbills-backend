# SOP: Business customers framework (business plan, 2026-12-10)

> Plan: `docs/superpowers/plans/2026-12-10-business-customers.md` (PR #146), decisions B1 to B20 approved at the defaults on 2026-12-10 10:24.
> The framework **only receives money** (B9). Every switch is off by default and production has a second, env level stop. No live Anchor business call is made: the Anchor business client is `fake` everywhere until Adebayo's go per environment.
> One section per plan task. Each says what shipped in that PR.

| Task | Branch | PR | State |
|---|---|---|---|
| B1 Models, migration, flags, officer id encryption | `feature/business-models` | #153 | PR open, not merged |
| B2 Anchor business client and fake | `feature/business-anchor-client` | see below | PR open, not merged (stacked on #153) |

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
| Migration | `alembic/versions/202612250001_business_customers.py` (off `202612200003`) |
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
- Merge order: this migration chains off `202612200003`; re-chain at merge time behind whatever the lead merges first (#142, #145, #148, #140).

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
