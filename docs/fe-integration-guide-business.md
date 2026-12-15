# FE integration guide: open a business profile (business customers, Tasks B3, B4, B5 and B7)

Every body here is copied from a live call against the **local app** on 2026-12-10 (branch `feature/business-onboarding-api`, scratch Postgres and Redis). The captures are in `docs/fe-integration-captures/business/onboarding/`, cited as `[B3-NN]`, and their README explains the placeholders. Anchor was the **fake client** for the whole run: anything that depends on Anchor's real answers is marked **NOT verified against Anchor**. A staging pass follows after merge (Task B10). See the verification table at the end.

The KYB section (Task B4) cites `[B4-NN]` captures from `docs/fe-integration-captures/business/kyb/`, made the same day on branch `feature/business-kyb-state`. Admin review (B5) isn't built yet, so for those captures a script stood in for compliance approving the business; everything the app did after that went through the HTTP API.

The admin review section (Task B5) cites `[B5-NN]` captures from `docs/fe-integration-captures/business/admin/`, made the same day on branch `feature/business-admin-review` with the real admin routes; its README lists what was not from the API (admin sign in, the Celery worker, screening matches).

The business account section (Task B7) cites `[B7-NN]` captures from `docs/fe-integration-captures/business/account/`, made on 2026-12-11 on branch `feature/business-accounts` with the real route; its README lists what a script did in place of steps not built yet (compliance approval, the 15 minute sweep, the B8 payment).

Out of scope here: the merchant QR and paying a business (B8). This guide grows as it ships.

## What the feature is (app terms)
- **Open a business profile.** A verified Timpbills user registers their business: its details, the people who run it and own it, and its CAC documents. They then submit it for review.
- **Who can.** Only users at tier 2 or above, with a verified BVN, an Anchor wallet and an account in normal standing. Everyone else gets `BUSINESS_NOT_ELIGIBLE` [B3-101].
- **Behind a switch.** While `business_enabled` is off, every route answers 403 `FEATURE_DISABLED` [B3-01]. It is off everywhere today; production stays off. Hide the entry point unless the user is eligible and the feature is on (see "Showing the entry point").
- **Receive only.** A verified business will be able to receive money (QR, later tasks). There are no business payouts.
- **One profile per person.** A second create while one is open answers 409 `BUSINESS_EXISTS` [B3-05]. After a rejection, a new profile can start only 30 days later (`BUSINESS_COOLDOWN`, not captured, see the verification table).
- **Kinds of business.** Only `Private_Incorporated` (RC, limited company) and `Business_Name` (BN, sole proprietor) for now [B3-02].

## Auth and headers
Every call: `Authorization: Bearer <access token>`. The user must have passed the usual gates (email, phone, PIN set); otherwise the shared `VERIFICATION_REQUIRED` 403 applies, as on every protected route. No PIN token and no `Idempotency-Key` are needed: nothing here moves money.

Rate limits per user: create and submit 10 a minute; edits 30 a minute; uploads 20 a minute; `GET /me` 60 a minute.

## Showing the entry point
Call `GET /api/v1/businesses/me`:
- 403 `FEATURE_DISABLED`: hide the feature [B3-01].
- 403 `BUSINESS_NOT_ELIGIBLE`: hide it, or show why. `details.reason` is `"verification"` (send them to identity verification) [B3-101] or `"account"` (account restricted or not on Anchor; show the message, no action).
- 200 with `"business": null`: show "Open a business profile" [B3-03].
- 200 with a business: show it by `status` (see "State machine").

```json
{"success": false, "data": null, "error": {"code": "FEATURE_DISABLED", "message": "This feature is not available yet.", "details": null}}
```
[B3-01]
```json
{"success": false, "data": null, "error": {"code": "BUSINESS_NOT_ELIGIBLE", "message": "Complete your identity verification to open a business profile.", "details": {"reason": "verification"}}}
```
[B3-101]

`reason: "account"` carries `"Your account cannot open a business profile right now."` (from the code, **NOT verified live**).

## 1. Create: `POST /api/v1/businesses`
Request [B3-04]:
```json
{
  "legal_name": "Placeholder Traders Ltd",
  "registration_type": "Private_Incorporated",
  "registration_number": "RC1234567",
  "date_of_registration": "2020-01-15",
  "industry": "commerce_physical_goods",
  "description": "Sells household goods in Ikeja",
  "email_general": "hello@placeholder.example",
  "email_support": "help@placeholder.example",
  "email_dispute": "disputes@placeholder.example",
  "phone": "08000000000",
  "registered_address": {"address_line1": "1 Placeholder Road", "city": "Ikeja", "state": "Lagos"},
  "operating_address": {"address_line1": "1 Placeholder Road", "city": "Ikeja", "state": "Lagos"},
  "expected_monthly_volume": "1m_to_10m"
}
```
- `registration_type`: `Private_Incorporated` or `Business_Name`. Anything else answers 422 `REGISTRATION_TYPE_NOT_ALLOWED`, and `details.allowed` lists what is open [B3-02].
- `industry`: one of our industry keys (snake case, such as `commerce_physical_goods`). An unknown key answers 422 `INDUSTRY_UNKNOWN`.
- `expected_monthly_volume`: `under_1m`, `1m_to_10m`, `10m_to_50m` or `over_50m` (naira a month).
- Optional: `trading_name`, `website`; address `address_line2`, `postal_code`, `country` (defaults to `NG`).
- Formats (a miss answers 422 `VALIDATION_ERROR`, same shape as [B3-08]): `registration_number` up to 2 letters then 1 to 10 digits (`RC1234567`); `phone` 10 to 14 digits, optional leading `+`; `description` 10 to 500 characters; address `city` and `state` 2 to 60 characters; the three emails must be valid.

Response 201: the full business view (section 7), with `status: "draft"`, no officers, no documents, and `missing` listing everything still needed [B3-04]. The first three items of `missing` on a new profile:
```json
[{"code": "DIRECTOR_REQUIRED", "message": "Add at least one director."},
 {"code": "OWNER_NOT_LISTED", "message": "Add yourself as a director or an owner."},
 {"code": "OWNERSHIP_INCOMPLETE", "message": "List everyone who owns 5% or more of the business.", "threshold": 5, "unlisted_percent": "100.00"}]
```

```json
{"success": false, "data": null, "error": {"code": "BUSINESS_EXISTS", "message": "You already have a business profile.", "details": null}}
```
[B3-05]
```json
{"success": false, "data": null, "error": {"code": "REGISTRATION_TYPE_NOT_ALLOWED", "message": "We cannot open a profile for this kind of business yet.", "details": {"allowed": ["Business_Name", "Private_Incorporated"]}}}
```
[B3-02]

## 2. Edit the profile: `PATCH /api/v1/businesses/{id}`
Send only the fields that change; the body takes the same fields as create, and all are optional. Response 200: the business view [B3-30]. `registration_type` can change only before verification.

When it can be edited: see `can_edit` in the view. Otherwise the answer is 409 [B3-33]:
```json
{"success": false, "data": null, "error": {"code": "BUSINESS_NOT_EDITABLE", "message": "This business cannot be changed right now.", "details": {"current_status": "submitted"}}}
```

## 3. Officers (directors and owners)

> **Changed after the staging run (B10, PR 201): four officer details are now required to submit.** Every officer (not only the owner) needs `address`, `phone`, `email` and `title` before `POST /submit` is accepted. A draft still saves without them. `title` is one of `CEO, COO, CFO, President, CIO, VP, Treasurer, Controller, Manager, Partner, Member` (the list is in `officer_titles` on every business view; render a picker from it, never free text). `phone` is stored as 11 digit local (`+2348012345678` is saved as `08012345678`); anything not 11 digits after that is a 422. See "Staging run" below for the captured error bodies. The officer bodies further down in this section were captured before this change and show `title`, `email`, `phone` and `address` as `null`: that is still what a draft officer looks like.
### Add: `POST /api/v1/businesses/{id}/officers`
The owner adds **themself first**, with `is_self: true` and their own BVN [B3-09]:
```json
{"is_self": true, "is_director": true, "is_owner": true, "percentage_owned": "60",
 "bvn": "22200000011", "id_type": "PASSPORT", "id_number": "A00000077",
 "first_name": "Bola", "last_name": "Placeholder", "date_of_birth": "1985-07-09"}
```
Response 201 [B3-09]:
```json
{"officer": {"id": "e7ad767e-9db4-40af-a246-4f1c9cc26cab", "is_self": true, "is_director": true, "is_owner": true,
  "first_name": "Adaeze", "middle_name": null, "last_name": "Verified", "date_of_birth": "1988-03-04",
  "nationality": "NG", "title": null, "email": null, "phone": null, "address": null,
  "percentage_owned": "60.00", "bvn": "****0011", "id_type": "PASSPORT", "id_number": "****0077",
  "nin": null, "details_status": "ok"}}
```
**Trap:** for the owner, the server ignores the typed names and date of birth. It copies them from the verified identity record (above: `Bola`/`1985-07-09` was sent, `Adaeze`/`1988-03-04` came back). Prefill the owner's row from their profile, show it read only, and don't send those fields.

Another person [B3-11]:
```json
{"is_director": true, "first_name": "Bola", "last_name": "Placeholder", "date_of_birth": "1985-07-09",
 "bvn": "22200000022", "id_type": "PASSPORT", "id_number": "A00000077", "nin": "70000000099", "title": "Director"}
```
- At least one of `is_director` or `is_owner` must be true (`OFFICER_ROLE_REQUIRED`).
- An owner must send `percentage_owned` (`OWNERSHIP_SHARE_REQUIRED`); a director who is not an owner must not (`OWNERSHIP_SHARE_NOT_ALLOWED`).
- Others need `first_name`, `last_name` and `date_of_birth` (`OFFICER_DETAILS_REQUIRED`).
- `bvn` (required) and `nin` (optional) are exactly 11 digits. `id_type` (required) is `PASSPORT`, `DRIVERS_LICENSE`, `VOTERS_CARD`, `NATIONAL_ID` or `NIN_SLIP`; `id_number` (required) is 5 to 20 letters and digits. `percentage_owned` is above 0 and at most 100, 2 decimals. Optional: `middle_name`, `maiden_name`, `email`, `phone`, `nationality` (default `NG`), `title`, `address`.

Errors:
```json
{"success": false, "data": null, "error": {"code": "OWNER_DETAILS_MISMATCH", "message": "The BVN does not match the one on your Timpbills account.", "details": null}}
```
[B3-07] Self with a BVN that is not the user's own. The same code, with "The NIN does not match the one on your Timpbills account.", comes back for a wrong NIN when the account has one (tested, **NOT captured live**).
```json
{"success": false, "data": null, "error": {"code": "OFFICER_DUPLICATE", "message": "This person is already listed.", "details": null}}
```
[B3-12] (same BVN twice)
```json
{"success": false, "data": null, "error": {"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "string_pattern_mismatch", "loc": ["body", "bvn"], "msg": "String should match pattern '^\\d{11}$'", "ctx": {"pattern": "^\\d{11}$"}}]}}
```
[B3-08] Note that the typed value is **not** echoed back (no `input` key), on purpose.

`OWNER_DETAILS_UNAVAILABLE` (422, "We could not load your verified details. Please contact support.") comes back if the owner's verified record has no date of birth or name. This should not happen for an eligible user (tested, **NOT captured live**).

### Edit: `PATCH /api/v1/businesses/{id}/officers/{officer_id}`
Editable: `is_director`, `is_owner`, `percentage_owned`, `title`, `email`, `phone`, `nationality`, `address`, `id_type` + `id_number`, `nin`. **Names, date of birth and BVN cannot be edited**: remove the person and add them again. Response 200 [B3-13]:
```json
{"officer": {"id": "cda7f306-969b-4510-b32c-3a5fe96ee760", "is_self": false, "is_director": true, "is_owner": false,
  "first_name": "Bola", "middle_name": null, "last_name": "Placeholder", "date_of_birth": "1985-07-09",
  "nationality": "NG", "title": "Managing Director", "email": "bola@placeholder.example", "phone": null, "address": null,
  "percentage_owned": null, "bvn": "****0022", "id_type": "PASSPORT", "id_number": "****0077", "nin": "****0099", "details_status": "ok"}}
```
A new `id_type` without `id_number` answers 422 `ID_NUMBER_REQUIRED`. Changing the NIN or ID number runs the details check again, so `details_status` can change.

### Remove: `DELETE /api/v1/businesses/{id}/officers/{officer_id}`
Response 200 `{"removed": true}`. The owner cannot remove themself [B3-10]:
```json
{"success": false, "data": null, "error": {"code": "OWNER_OFFICER_REQUIRED", "message": "You must stay listed as a director or an owner.", "details": null}}
```
An unknown or removed officer id answers 404 `OFFICER_NOT_FOUND`.

**Removing a person can be refused (Task B6, not captured):** 409 `OFFICER_DETAILS_PENDING`, "We are still checking some details. Please try again later." Show the message; do not retry in a loop.

## 4. Documents
### What is needed: `GET /api/v1/businesses/{id}/required-documents`
Response 200 [B3-06] (fake Anchor list for `Private_Incorporated`; **NOT verified against Anchor**, which decides the real list):
```json
{"required_documents": [
  {"doc_type": "CERTIFICATE_OF_INCORPORATION", "description": "Certificate of incorporation", "input": "file", "uploaded": false},
  {"doc_type": "FORM_CAC_2", "description": "Statement of share capital and return of allotment", "input": "file", "uploaded": false},
  {"doc_type": "FORM_CAC_3", "description": "Notice of registered address", "input": "file", "uploaded": false},
  {"doc_type": "FORM_CAC_7", "description": "Particulars of directors", "input": "file", "uploaded": false},
  {"doc_type": "MEMORANDUM_OF_ASSOCIATION", "description": "Memorandum and articles of association", "input": "file", "uploaded": false},
  {"doc_type": "RC_NUMBER", "description": "RC number", "input": "text", "uploaded": false},
  {"doc_type": "TIN", "description": "Tax identification number", "input": "text", "uploaded": false},
  {"doc_type": "PROOF_OF_ADDRESS", "description": "Proof of business address", "input": "file", "uploaded": false}]}
```
Render one row per item: `input: "file"` gets a file picker, `input: "text"` gets a text field. Show `description` as the label. `uploaded` turns true once sent [B3-27]. Don't hard code the list: it depends on the registration type and comes from Anchor. If Anchor is down, this answers 503 `BUSINESS_UNAVAILABLE` ("We cannot load this right now. Please try again shortly.").

### Upload: `POST /api/v1/businesses/{id}/documents` (multipart/form-data)
- File documents: fields `doc_type` and `file` (PDF, PNG or JPG; 10 MB at most) [B3-19].
- Text documents (`RC_NUMBER`, `BN_NUMBER`, `TIN`): fields `doc_type` and `text_value`, letters and digits, 2 to 20 characters [B3-17, B3-18].

Responses 201:
```json
{"document": {"id": "0706df74-afa5-45d8-948f-6b6ed7d0e6f4", "doc_type": "CERTIFICATE_OF_INCORPORATION", "status": "uploaded", "text_value": null, "mime": "application/pdf", "size_bytes": 46, "uploaded_at": "2026-12-10T12:47:47.192481+00:00"}}
```
[B3-19]
```json
{"document": {"id": "dd95f119-1349-4529-bad1-c0b4ec15ad31", "doc_type": "TIN", "status": "uploaded", "text_value": "****5678", "mime": null, "size_bytes": null, "uploaded_at": "2026-12-10T12:47:47.142533+00:00"}}
```
[B3-18] The TIN comes back masked; the RC number does not [B3-17].

Uploading the same `doc_type` again replaces it: the view keeps showing one document per type [B3-26].

Errors:
| Status | Code | Message | When |
|---|---|---|---|
| 413 | `DOCUMENT_TOO_LARGE` | The file is larger than 10 MB. | [B3-25]; `request_id` is `null` on this one (refused before the app reads the body) |
| 415 | `DOCUMENT_WRONG_TYPE` | Upload a PDF, PNG or JPG file. | [B3-15]; checked from the file's bytes, not its name or `Content-Type` |
| 422 | `DOCUMENT_TYPE_NOT_ALLOWED` | This document is not needed for your business. | [B3-16]; `details.allowed` lists the needed types |
| 422 | `DOCUMENT_FILE_REQUIRED` | Upload a PDF, PNG or JPG file. | a file document sent as text, or with no file |
| 422 | `DOCUMENT_TEXT_REQUIRED` | Type the number instead of uploading a file. | a text document sent as a file |
| 422 | `DOCUMENT_TEXT_INVALID` | Check the number and try again. | not letters and digits, or wrong length |

Check the size on the device before uploading, so a 10 MB failure doesn't cost the user mobile data.

## 5. Submit: `POST /api/v1/businesses/{id}/submit` (no body)
Response 200: the business view with `status: "submitted"`, `can_edit: false`, `can_submit: false` [B3-32]. If anything is still needed, 422 [B3-28]:
```json
{"success": false, "data": null, "error": {"code": "SUBMIT_INCOMPLETE", "message": "Some details are still needed before you can submit.", "details": {"missing": [{"code": "OWNERSHIP_INCOMPLETE", "message": "List everyone who owns 5% or more of the business.", "threshold": 5, "unlisted_percent": "40.00"}]}}}
```
`details.missing` has the same items as `missing` in the view. Don't wait for a failed submit to show them: use the view's `missing` and `can_submit` to guide the user.

### Missing item codes
| Code | Message | Extra fields | Show it on |
|---|---|---|---|
| `DIRECTOR_REQUIRED` | Add at least one director. | | people step (RC companies) |
| `PROPRIETOR_REQUIRED` | Add the owner of the business name. | | people step (BN) |
| `OWNER_NOT_LISTED` | Add yourself as a director or an owner. | | people step |
| `OWNERSHIP_INCOMPLETE` | List everyone who owns 5% or more of the business. | `threshold` (number), `unlisted_percent` (string, 2 decimals) | people step; e.g. "40.00% is not listed yet" |
| `OWNERSHIP_OVER_100` | Ownership shares add up to more than 100%. | | people step |
| `DOCUMENT_MISSING` | Upload this document. | `doc_type` | that document's row |
| `OFFICER_DETAILS_MISMATCH` | Some details for this person do not match our records. | `officer_id` | that person; they need fixing or re-adding |
| `OFFICER_DETAILS_PENDING` | We are still checking some details. Please try again later. | `officer_id` | that person; nothing to fix, try later |
| `BUSINESS_DETAILS_PENDING` | We are still checking some details. Please try again later. | | the submit step (Task B6, **not captured**) |

The 5% threshold is a setting; read `threshold`, don't hard code 5.

## 6. After verification (statuses `active` and `under_review`)
Edits stay possible (`can_edit: true`). Any edit to an `active` business moves it to `under_review`, and **it keeps receiving money while there** [B3-36]:
```json
{"status": "under_review", "missing": [], "can_edit": true, "can_submit": false}
```
(fields picked from the view in [B3-36]). A change to the people that would break the director or ownership rules is refused, and nothing is saved [B3-35]:
```json
{"success": false, "data": null, "error": {"code": "CHANGE_INCOMPLETE", "message": "This change would leave your business details incomplete.", "details": {"missing": [{"code": "OWNERSHIP_INCOMPLETE", "message": "List everyone who owns 5% or more of the business.", "threshold": 5, "unlisted_percent": "40.00"}]}}}
```
To move a share from one owner to another, raise the remaining owner's share first, then remove the other person. In between, the total may be over 100%; that step is allowed here.

[B3-35] and [B3-36] were made after setting the status to `active` directly in the database: the real KYB approval (B4/B5) isn't built yet.

## 7. The business view (create, edit, submit, `GET /me`)
Full body in [B3-31]. Fields:
| Field | Notes |
|---|---|
| `id`, `status` | see the state machine |
| `legal_name` ... `expected_monthly_volume` | as sent; addresses come back with every key (`address_line2`, `postal_code` as `null`, `country` `"NG"`) |
| `officers` | officer objects as in section 3, removed people left out |
| `documents` | the current document per type, as in section 4 |
| `required_documents` | **array of strings** (`["CERTIFICATE_OF_INCORPORATION", ...]`), or **`null`** (see traps) |
| `missing` | items as in section 5; **always `[]` outside `draft` and `changes_requested`** |
| `review_reasons` | why we asked for changes or refused: `[{code, message}]`; **`[]` in every other status** (B5, see "Review reasons") |
| `can_edit`, `can_submit` | drive the buttons |
| `created_at`, `updated_at` | ISO 8601, UTC |

## Field traps
- **`required_documents` has two shapes.** In the business view it is an array of strings. From `GET /required-documents` it is an array of objects with `description`, `input` and `uploaded`. Use the endpoint for the documents screen.
- **`required_documents: null`** in a create or edit answer means the save **worked**, but the list from Anchor could not be loaded just then; `can_submit` is `false`. Treat the save as done and reload `GET /me` later. Never show this as a failure (tested, **NOT captured live**: it needs Anchor to be down).
- **Numbers are strings.** `percentage_owned` (`"60.00"`) and `unlisted_percent` (`"40.00"`) are strings with 2 decimals. Send `percentage_owned` as a string or number; it comes back as a string.
- **Masks.** `bvn`, `nin`, `id_number` and the TIN's `text_value` come back as `****` plus the last 4. They are never returned in full, even to the person who typed them. `nin` is `null` when none was given.
- **`details_status`** is `ok`, `needs_attention` (show the mismatch item) or `pending` (a check is running; nothing to fix). Never word it as a screening or security check.
- **`missing` is empty after submit**, not because everything is fine but because it is no longer the user's to fix. Use `status`.
- **Someone else's business id** answers 404 `BUSINESS_NOT_FOUND`, exactly like a missing one [B3-34].

## After review: KYB with our partner (Task B4)
When compliance approves a submitted business, we send it to our banking partner (Anchor) for KYB. The user sees the outcome on `GET /businesses/me`; there is **no new endpoint** for the FE. What changes:

**1. The partner asks for a document again: `awaiting_documents`** [B4-02]. `missing` lists the documents to upload again; the document itself shows `status: "rejected"`.
```json
{"status": "awaiting_documents", "can_edit": false, "can_submit": false,
 "missing": [{"code": "DOCUMENT_MISSING", "message": "Upload this document.", "doc_type": "PROOF_OF_ADDRESS"}]}
```
documents (trimmed to `doc_type`/`status`): `CERTIFICATE_OF_INCORPORATION sent`, `FORM_CAC_2 sent`, ... `PROOF_OF_ADDRESS rejected`, `RC_NUMBER sent`, `TIN sent`.

Upload it with the usual `POST /businesses/{id}/documents`. Only the listed types are accepted; anything else is refused [B4-03]:
```json
{"success": false, "data": null,
 "error": {"code": "DOCUMENT_TYPE_NOT_ALLOWED", "message": "This document is not needed for your business.",
           "details": {"allowed": ["PROOF_OF_ADDRESS"]}}}
```
The requested type answers 201 and goes straight on to the partner, so it comes back already `sent` [B4-04]:
```json
{"success": true, "data": {"document": {"id": "<uuid>", "doc_type": "PROOF_OF_ADDRESS", "status": "sent",
  "text_value": null, "mime": "application/pdf", "size_bytes": 46, "uploaded_at": "2026-12-10T13:12:38.294536+00:00"}}, "error": null}
```
If the partner is unreachable at that moment the upload is still kept (201) and comes back as `uploaded`; we send it within about 15 minutes. Treat both as success (tested, **NOT captured live**: it needs Anchor to be down).

**2. Approved: `verified`** [B4-05]. `{"status": "verified", "can_edit": false, "can_submit": false, "missing": []}`. With the fake partner, documents stay `sent`; the real partner marks them verified and they then show `approved` (**NOT verified against Anchor**).

**3. The partner asks for details to be entered again: `changes_requested`** [B4-51]. `{"status": "changes_requested", "can_edit": true, "can_submit": true, "missing": []}`. Same screen as when compliance asks for changes. The partner's own reason is internal and is **not** returned; `review_reasons` carries the neutral `OTHER_DETAILS` text instead (tests; the B4 capture predates it).

**4. The partner refuses.** The user never sees `kyb_rejected`: the business goes straight back to `in_review` for compliance to decide [B4-61]: `{"status": "in_review", "can_edit": false, "can_submit": false, "missing": []}`.

**5. Partner still working: `kyb_submitted` or `kyb_manual_review`.** Show "We are reviewing your business". (Both are reached in the tests; neither is a separate capture, because the fake partner answers at once.)

**Traps**
- **`missing` is non-empty but `can_edit` is false in `awaiting_documents`.** The only thing the user can do is upload the listed documents. Don't open the edit form, and don't gate the upload button on `can_edit`.
- **The upload answer's `status` can be `sent` or `uploaded`.** Both mean the upload worked.
- **Statuses change without the user doing anything** (a partner answer, or our 15 minute check). There are no pushes for these yet.

**Polling.** Refresh `GET /me` when the business screen opens and after an upload. While the status is `kyb_submitted`, `awaiting_documents` or `kyb_manual_review`, a refresh at most every few minutes while the screen is open is plenty; the backend itself checks every 15 minutes.

## Review reasons on `GET /businesses/me` (Task B5)
When compliance asks for changes, the business is `changes_requested` and `review_reasons` says why, in words safe to show as they are [B5-101]:
```json
"review_reasons": [
  {"code": "DOCUMENT_NOT_ACCEPTED", "message": "A document could not be accepted. Please upload a clear and complete copy."},
  {"code": "ADDRESS_DETAILS", "message": "We could not confirm the business address. Please check it or upload a recent proof of address."}
],
"can_edit": true, "can_submit": true
```
After a refusal the business is `rejected` and there is always exactly one reason, whatever compliance's internal reason was [B5-171]:
```json
"review_reasons": [{"code": "BUSINESS_NOT_APPROVED", "message": "We are unable to approve this business profile."}]
```
Codes the app may get: `DOCUMENT_NOT_ACCEPTED`, `DETAILS_DO_NOT_MATCH`, `REGISTRATION_DETAILS`, `OFFICER_DETAILS`, `OWNERSHIP_DETAILS`, `ADDRESS_DETAILS`, `OTHER_DETAILS` (also used when our partner asks for details again), and `BUSINESS_NOT_APPROVED`. Show `message`; use `code` only to pick an icon or jump to the right step. After the owner resubmits, `review_reasons` is `[]` again [B5-103].

## Business account (Task B7)
A verified business gets its **own account**, kept apart from the owner's personal wallet. It only **receives** money (from the merchant QR, Task B8); nothing in the app can move money out of it yet. The backend opens it on its own once our partner approves the business: the business goes `verified` and then `active` without the user doing anything, normally within 15 minutes (straight away when the partner answers at once).

### `GET /api/v1/businesses/{id}/account`
Auth, switch and eligibility exactly as the other business routes. No body.

**Not open yet** (the business is `verified`, or anything before it) [B7-02]:
```json
{"success": false, "data": null, "error": {"code": "BUSINESS_ACCOUNT_NOT_OPEN", "message": "Your business account is not open yet.", "details": null}}
```
status **404**.

**Open** [B7-04], status 200:
```json
{"success": true, "data": {"account": {"id": "3cb25687-ce2e-4056-8cd4-025faef4e231", "account_number_masked": "******3386", "currency": "NGN", "balance": "0.00", "status": "active", "opened_at": "2026-12-11T12:18:29.954880+00:00"}}, "error": null}
```
After money came in [B7-05] (the money was recorded by a script standing in for B8, see the captures README): `"balance": "2500.00"`, everything else the same.

| Field | Notes |
|---|---|
| `id` | our id for the account (not a bank account number) |
| `account_number_masked` | always `******` plus the last 4; the full number is never returned. It can be just `******` for a short time when our partner has not sent the number yet (tests; **NOT captured live**) |
| `currency` | always `"NGN"` |
| `balance` | string, 2 decimals, naira |
| `status` | `active`, `frozen` or `closed` (only `active` reached live) |
| `opened_at` | ISO 8601, UTC |

**Errors**: someone else's business id answers 404 `BUSINESS_NOT_FOUND` like a missing one [B7-21]; switched off answers 403 `FEATURE_DISABLED` [B7-31].

**Traps**
- **`GET /businesses/me` does not include the account.** Call `/account` when `status` is `active`, `under_review` or `suspended`; for `verified` expect `BUSINESS_ACCOUNT_NOT_OPEN` and show "Setting up your business account" [B7-01, B7-02, B7-03].
- **Business money is not wallet money.** Never add `balance` to the personal wallet balance, and never offer "send" or "withdraw" from it: there is no such route (B9).
- **404 has two codes here.** `BUSINESS_ACCOUNT_NOT_OPEN` means "wait"; `BUSINESS_NOT_FOUND` means the id is wrong.

**Polling.** On the business home only: if `GET /me` says `verified`, refresh it every minute or two while the screen is open; once `active`, load `/account`. Refresh `/account` when the screen opens and on pull to refresh.

## Merchant QR and paying a business (Task B8)
An `active` (or `under_review`) business gets a **merchant QR**. Anyone scanning it pays the **business account**, never the owner's personal wallet. Paying uses the same screens and the same `POST /transfers/p2p` as paying a person; only the scan answer differs. Behind the switch `business_qr_enabled` (default off) as well as `business_enabled`.

All `/transfers/*` routes need the usual auth, `X-App-Version` / `X-App-Platform`, and the Anchor rollout, as today. Paying also needs `X-Pin-Token` and `Idempotency-Key`, exactly as P2P.

### Owner: `GET /api/v1/transfers/scan/merchant-code`
No body. 200 [B8-01]:
```json
{"success": true, "data": {"kind": "merchant", "code": "AQCP5DbgaBHS9xXiEO6rLDslHqWSgxtn9llZetJHFduMslsJ", "qr_text": "https://timpbills.com/pay/AQCP5DbgaBHS9xXiEO6rLDslHqWSgxtn9llZetJHFduMslsJ", "business_id": "f43b0975-0caf-4b13-9c13-e174916f9b6c", "business_name": "Placeholder Traders Ltd", "verified_business": true}, "error": null}
```
Render `qr_text` as the QR. The code is the same every time until it is reset (it never expires on its own).

### Owner: `POST /api/v1/transfers/scan/merchant-code/reset`
No body. Same shape as above with a **new** `code` [B8-02]. The old code stops working at once: scanning it answers `QR_CODE_INACTIVE` [B8-13]. At most 5 resets a day, then 429 `QR_RESET_LIMIT` as for the personal code (code and tests; not captured).

### Owner: a request QR for a set amount
`POST /api/v1/transfers/scan/request-code` with `"merchant": true` [B8-06]:
```json
{"amount": "700.00", "merchant": true}
```
200:
```json
{"success": true, "data": {"id": "4760ea46-ad24-4f61-8457-71b985b1ca33", "kind": "request", "code": "AQw36TOiVdjENNDDWqoD6hXpPL_WUATAXvsIpku_BLt5og", "qr_text": "https://timpbills.com/pay/AQw36TOiVdjENNDDWqoD6hXpPL_WUATAXvsIpku_BLt5og", "name": "Adaeze Verified", "business_name": "Placeholder Traders Ltd", "merchant": true, "amount": "700.00", "status": "pending", "expires_at": "2026-12-11T12:58:39Z", "paid_at": null, "payer_name": null}, "error": null}
```
`GET /transfers/scan/requests/{id}` after it is paid [B8-09]: `"status": "paid"`, `"paid_at": "2026-12-11T12:43:39.581939Z"`, `"payer_name": "Bola Payer"`, the rest the same. Single use: paying it again answers 409 `QR_REQUEST_PAID` "This request has already been paid." [B8-10].

### Payer: `POST /api/v1/transfers/scan/resolve`
Same call as for a person, `{"code": "..."}`. A merchant code answers 200 [B8-03]:
```json
{"success": true, "data": {"recipient_ref": "PLACEHOLDER_RECIPIENT_REF", "business_name": "Placeholder Traders Ltd", "verified_business": true, "kind": "merchant", "amount": null, "code_expires_at": null, "request_id": null, "expires_in": 600}, "error": null}
```
A merchant request code [B8-07]: `"kind": "request"`, `"amount": "700.00"`, `"code_expires_at": "2026-12-11T12:58:39Z"`, `"request_id": "4760ea46-..."`, the same `business_name` and `verified_business: true`.

### Payer: `POST /api/v1/transfers/p2p`
Unchanged body [B8-04]:
```json
{"recipient_ref": "PLACEHOLDER_RECIPIENT_REF", "amount": "1500.00", "narration": "Two bags of rice"}
```
200:
```json
{"success": true, "data": {"reference": "202612111343TMPT2634a9DABR2Z8RYA", "status": "success", "amount": "1500.00", "recipient_name": "Placeholder Traders Ltd", "narration": "Two bags of rice", "created_at": "2026-12-11T12:43:39.380393Z"}, "error": null}
```
The business account balance goes up by the amount [B8-05]. `status` can also be `pending` [B8-11] (the bank has not confirmed yet). Replaying the **same** `Idempotency-Key` returns the current state: after it settled the same reference came back `"status": "success"` [B8-12]. Treat `pending` exactly as a pending P2P send: show "Processing", refresh the transaction, do not let the user pay again.

### Errors
| When | Status | `code` | `message` (as returned) | Capture |
|---|---|---|---|---|
| Owner has no business that can take payments (no business, not yet active, suspended, account not open or frozen) | 404 | `MERCHANT_NOT_AVAILABLE` | Your business cannot take payments yet. | B8-18 |
| `business_qr_enabled` off (owner side) | 403 | `QR_BUSINESS_UNAVAILABLE` | Business QR is not available yet. | B8-19 |
| Scan of a reset, switched off, frozen or suspended business code | 400 | `QR_CODE_INACTIVE` | This code is no longer active. | B8-13, B8-16, B8-20 |
| Business went unpayable between scan and pay | 404 | `RECIPIENT_NOT_FOUND` | We could not find a Timpbills account that can receive money with these details. | B8-17 |
| Payment would take the business over its daily receive or balance limit | 422 | `RECIPIENT_CANNOT_RECEIVE` | This business cannot receive this amount right now. Try a smaller amount or try again later. | B8-15 |
| Request QR already paid | 409 | `QR_REQUEST_PAID` | This request has already been paid. | B8-10 |
| Business payments not live with our partner yet (staging and production until B10) | 503 | `PAYMENTS_UNAVAILABLE` | as P2P | tests only |
| Payer side refusals (PIN, limits, balance, gate, busy) | as P2P today | same codes as P2P | | tests only |

### Field traps
- **The scan answer has no `name` for a business.** A person's resolve has `name`; a merchant's has `business_name` and `verified_business: true` instead. Branch on `business_name` (or `kind == "merchant"`, but a merchant **request** has `kind: "request"`, so `business_name` is the one test that works for both).
- **The owner's request view has both `name` (the owner) and `business_name`.** On a merchant request show `business_name`; `name` is there only because the shape is shared with personal requests.
- **`recipient_name` in the pay answer is the business's registered name**, not a person.
- **`merchant` is `false`** on personal requests and `true` on business ones; old app builds can ignore it.
- **A merchant `recipient_ref` only pays.** It cannot be used to make a money request or a favourite (404 `RECIPIENT_NOT_FOUND`).

### UX the FE must surface
1. **Show the verified mark and the registered name before the PIN.** That is the only thing telling the payer whom they pay. Never show the owner's personal name on the payer side.
2. **Money goes to the business, not the owner.** On the owner's side, a payment raises the business account balance (`GET /businesses/{id}/account`), never the personal wallet. Do not show business payments in the personal wallet history as money in.
3. **An owner can pay their own business.** It works (the backend flags it for review); don't block it in the app.
4. **`RECIPIENT_CANNOT_RECEIVE` is not the payer's fault.** Say the business cannot take this amount now, and offer a smaller amount; don't suggest topping up.
5. **Resetting the code breaks every printed QR at once.** Before reset, warn: "Your old QR code will stop working. Print or share the new one."
6. **No pushes yet** for a business payment received or sent; refresh the account and transaction screens on open.

**Polling.** After a `pending` payment, refresh the payer's transaction like a pending P2P send (every few seconds for a minute, then on open). The owner's business home: refresh `/account` on open and on pull to refresh.

## State machine
| `status` | Meaning for the user | App shows | `can_edit` | `can_submit` |
|---|---|---|---|---|
| `draft` | being filled in | the form and `missing` | yes | when nothing is missing |
| `submitted`, `in_review` | waiting for our review | "We are reviewing your business" | no | no |
| `changes_requested` | we asked for changes | the form and `review_reasons` [B5-101] | yes | when nothing is missing |
| `rejected` | not approved | `review_reasons` (one neutral sentence) [B5-171]; a new profile is possible after 30 days [B5-172] | no | no |
| `kyb_submitted`, `kyb_manual_review` | with our partner | "We are reviewing your business" | no | no |
| `awaiting_documents` | our partner needs a document again | the documents in `missing`, upload only [B4-02] | no | no |
| `kyb_rejected` | never shown: moves straight back to `in_review` [B4-61] | as `in_review` | no | no |
| `verified` | approved, account being opened (B7), normally within 15 minutes | "Setting up your business account"; `/account` answers `BUSINESS_ACCOUNT_NOT_OPEN` [B7-02] | no [B4-05] | no |
| `active` | approved, account open | business home with the account [B7-03, B7-04] | yes | no |
| `under_review` | approved, a change is being reviewed | business home with a "Changes under review" note; it still receives money | yes | no |
| `suspended` | paused | "Your business is paused. Contact support." | no | no |
| `closed` | closed | allow opening a new profile | no | no |

Reached live: `draft`, `submitted`, `in_review`, `awaiting_documents`, `verified`, `changes_requested` (from the partner), `rejected`, and `active` to `under_review`; `changes_requested` and `rejected` from compliance in B5. **Polling:** after submit, refresh `GET /me` when the business screen opens. Review takes hours to days, so don't poll in a loop. There are no pushes on status changes yet.

## UX the FE must surface
1. **The owner's own details are fixed.** Show their name and date of birth from their verified profile, read only. If they're wrong, the fix is identity support, not this form.
2. **Everyone owning 5% or more must be listed.** Show the unlisted share (`unlisted_percent`) on the people step, so the user knows how much is left to account for.
3. **Editing after approval sends the business back to review.** Before saving any edit on an `active` business, warn: "Your changes will be reviewed. You can keep receiving payments meanwhile."
4. **A replaced document after review is kept for our records.** The user just sees the new one. No action needed, but don't promise the old file is deleted.
5. **No screening words.** For `pending` or `needs_attention`, show the given message only. Never say screening, AML, sanctions, flagged or investigation.
6. **Our partner asked for a document again.** In `awaiting_documents`, tell the user plainly which document is needed and why the business isn't approved yet: "Our partner needs this document again to finish checking your business." Without it they'll think they're stuck in review.
7. **Approval can arrive while the app is closed.** The status moves on its own; show the new state the next time the screen opens rather than assuming nothing changed.
8. **Cooldown.** After a rejection, `BUSINESS_COOLDOWN` (409, "You can start a new business profile later.", `details.retry_after` is an ISO date) means the user can start again from that date. Show the date [B5-172].

## Admin console: business review (Task B5)
For the platform admin console (`/platform-admin`, Task B9). Captures `[B5-NN]`, real admin routes, fake Anchor.

### Auth, headers, permissions
Same as every admin route: the admin session cookie; on writes also the CSRF cookie and `X-CSRF-Token`. Approve, reject, screening decisions and document downloads need a second factor proved in the last 5 minutes; otherwise 403 `STEP_UP_REQUIRED` with `details.max_age_seconds: 300` [B5-14]. Ask for the authenticator code, call `POST /admin/2fa/step-up`, then retry.

| Permission | Roles | Use it to |
|---|---|---|
| `business.view` | super admin, compliance, support | show the queue and the profile |
| `business.review` | super admin, compliance | show claim, request changes, reject, screening decisions, document viewer, reason lists |
| `business.approve` | super admin, compliance | show approve |
| `business.approve_pep` | super admin | approve a PEP business directly |
| `business.approve_pep.request` | compliance | approve on a PEP business files a request instead |

A missing permission answers 403 `ADMIN_FORBIDDEN` with `details.permission` [B5-07]. The profile also returns `permissions` (`can_review`, `can_approve`, `can_approve_pep`, `can_request_pep_approval`) so buttons can be hidden without a second call.

### Queue: `GET /api/v1/admin/businesses` (`business.view`)
Query: `status` (any business status), `risk` (`low`, `medium`, `high`), `overdue` (`true`), `limit` (1 to 100, default 20), `offset`. Without `status`, every business except drafts. Oldest first. A bad filter is 400 `INVALID_FILTER` with `details.field` [B5-03].
```json
{"items": [{"id": "<uuid>", "legal_name": "Placeholder Traders Ltd", "registration_type": "Private_Incorporated",
  "registration_number": "RC1234567", "status": "submitted", "risk_rating": "medium", "owner_user_id": "<uuid>",
  "submitted_at": "2026-12-10T16:36:02.892078+00:00", "review_started_at": "2026-12-10T16:36:02.892078+00:00",
  "review_due_at": "2026-12-15T16:36:02.892078+00:00", "overdue": false, "claimed_by": null,
  "has_pep_officer": false}], "total": 1, "limit": 20, "offset": 0}
```
[B5-01]. Support gets the same item **without `has_pep_officer`** [B5-02].
- **Clock.** `review_due_at` is `review_started_at` plus 1 business day (high risk), 3 (medium) or 7 (low), weekends skipped. Only `submitted` and `in_review` are on the clock; others have `review_due_at: null`, `overdue: false`. Show `overdue: true` in red.
- **`review_started_at` is not always `submitted_at`.** When our partner refuses, the business comes back to `in_review` and the clock starts again from that moment [B5-31, third item].
- `claimed_by` is `{"admin_id", "email"}` only while `in_review`.

### Profile: `GET /api/v1/admin/businesses/{id}` (`business.view`, audited as `business.view`)
[B5-05] for compliance, [B5-06] for support. Top level: every profile field, `has_tin` (the TIN itself is never returned), `risk_rating`, `review`, `anchor`, `officers`, `documents`, `events` (newest first, up to 200), `account` (`null` until the account opens, B7), `permissions`; for reviewers also `risk_reasons` and `has_pep_officer`.
```json
"review": {"submitted_at": "...", "review_started_at": "...", "review_due_at": "...", "overdue": false,
  "claimed_by": null, "approved": null, "customer_reasons": []},
"anchor": {"customer_id": null, "kyb_status": null, "kyb_checked_at": null, "send_in_progress": false,
  "send_started_at": null, "create_unknown": false}
```
Officer (compliance):
```json
{"id": "<uuid>", "user_id": "<uuid>", "is_business_owner_user": true, "is_director": true, "is_owner": true,
 "first_name": "Adaeze", "middle_name": null, "last_name": "Verified", "maiden_name": null, "date_of_birth": "1988-03-04",
 "nationality": "NG", "title": null, "email": null, "phone": null, "address": null, "percentage_owned": "100.00",
 "bvn": "****3878", "id_type": "PASSPORT", "id_number": "****0077", "nin": null,
 "anchor_officer_ids": {"director": null, "owner": null},
 "identity_check": "not_run", "screening": "not_run", "is_pep": false}
```
Document:
```json
{"id": "<uuid>", "officer_id": null, "doc_type": "CERTIFICATE_OF_INCORPORATION", "status": "uploaded", "text_value": null,
 "has_file": true, "mime": "application/pdf", "size_bytes": 46, "sha256": "e37b...", "anchor_document_id": null,
 "superseded": false, "uploaded_at": "2026-12-10T16:36:02.793375+00:00"}
```
Event:
```json
{"id": "<uuid>", "from_status": "in_review", "to_status": "in_review", "actor_type": "admin",
 "actor_admin": {"admin_id": "<uuid>", "email": "capture_compliance_90a4@placeholder.example"}, "actor_user_id": null,
 "reason_code": "compliance_approved", "note": "checked documents and names", "created_at": "..."}
```
**What support does not get** [B5-06]: officer `identity_check`, `screening`, `is_pep`; `risk_reasons`, `has_pep_officer`; any event `note`; `screening_decision` events; and internal reject codes, which show as `reason_code: "rejected"` [B5-30]. Code the UI so a missing key means "not allowed", never "false".

### Document viewer: `GET /api/v1/admin/businesses/{id}/documents/{doc_id}` (`business.review`, step up, audited)
Returns the file itself, not JSON [B5-16]: `content-type` the stored type (`application/pdf`, `image/png`, `image/jpeg`), `content-disposition: attachment; filename="form_cac_2_<8 chars>.pdf"`, `cache-control: no-store`, `x-content-type-options: nosniff`. Fetch it as a blob and show it in a viewer; don't cache it. Support gets 403 [B5-17]. `has_file: false` rows (RC number, TIN) answer 409 `DOCUMENT_HAS_NO_FILE`; their value is `text_value` in the profile. Another business's document id is 404 `DOCUMENT_NOT_FOUND`.

### Actions (all `POST`, all return the profile in `data` unless stated)
| Action | Path and body | From | To | Captures |
|---|---|---|---|---|
| Claim | `/claim`, body optional `{"note": "..."}` | `submitted` | `in_review`, `claimed_by` = caller | [B5-08], again 409 `BUSINESS_NOT_SUBMITTED` with `details.current_status` [B5-09] |
| Request changes | `/request-changes` `{"reasons": ["DOCUMENT_NOT_ACCEPTED", "ADDRESS_DETAILS"], "note": "..."}` | `in_review` | `changes_requested` | [B5-11]; unknown code 422 `REASON_UNKNOWN` with `details.unknown` and `details.allowed` [B5-10] |
| Reject (step up) | `/reject` `{"reason_code": "registration_not_confirmed", "note": "..."}` | `in_review` | `rejected` | [B5-29]; unknown 422 `REASON_UNKNOWN` [B5-28] |
| Screening decision (step up) | `/officers/{officer_id}/screening` `{"decision": "false_positive" \| "pep" \| "sanctions", "note": "..."}` | an officer with `screening: "possible_match"` | `cleared_by_compliance` (and `is_pep: true` for `pep`) or `confirmed_match` | [B5-15], [B5-22] |
| Approve (step up) | `/approve` `{"note": "..."}` | `in_review` | stays `in_review`, then `kyb_submitted` and on | [B5-19], below |

- `note` is 3 to 1000 characters on every action except claim, internal only. The owner never sees it.
- Reason lists: `GET /admin/businesses/reasons` (`business.review`) returns `change_reasons` (`code` and the exact `customer_message` the owner will read) and `reject_reasons` (internal codes) [B5-04]. Build the request changes picker from `change_reasons` and **show the reviewer the customer text** before they send.
- Request changes and reject while the send to our partner is running answer 409 `BUSINESS_SEND_IN_PROGRESS` (tests).
- Any action on a business not in the right state: 409 `BUSINESS_NOT_IN_REVIEW` with `details.current_status` (tests and [B5-09] for claim).
- Screening decision on an officer with nothing open: 409 `SCREENING_NOT_OPEN`; unknown officer 404 `OFFICER_NOT_FOUND` (tests).

### Approve
**200, no PEP officer** [B5-19]:
```json
{"outcome": "kyb_send_queued", "kyb_send_queued": true, "business": {"status": "in_review",
  "review": {"approved": {"at": "...", "by": {"admin_id": "<uuid>", "email": "..."}}, ...}, ...}}
```
The status is **still `in_review`**: the send to our partner runs in the background (Celery) and moves it to `kyb_submitted`, then on as the partner answers. With the fake partner it was `verified` on the next read [B5-20]. Show "Approved, sending to partner" while `review.approved` is set and the status is `in_review`; refresh the profile after a few seconds. `kyb_send_queued: false` means the queue was unreachable: show "Approve again to retry" (approving again is safe).

**Refused** (409): `BUSINESS_SCREENING_OPEN` with `details.officer_ids` [B5-13] (decide every match first), `BUSINESS_IDENTITY_NOT_MATCHED` with `details.officer_ids`, `BUSINESS_SEND_IN_PROGRESS`, `BUSINESS_ANCHOR_CREATE_UNKNOWN` (an earlier send was never answered: ops checks the partner first), `FEATURE_DISABLED` (business customers are switched off on this environment). Support: 403 `ADMIN_FORBIDDEN` `business.approve` [B5-18].

**202, PEP officer and the caller is compliance** [B5-23]: nothing is approved yet; a request waits in the approvals inbox.
```json
{"outcome": "approval_requested", "approval": {"id": "<uuid>", "action_type": "business.approve_pep",
  "summary": {"business_id": "<uuid>"}, "status": "pending", "reason": "source of funds explained",
  "requested_by": {...}, "expires_at": "<24 hours later>", ...}}
```
A **different** admin with `business.approve_pep.approve` approves it in the inbox (`POST /admin/approvals/{id}/approve`, existing screen) [B5-25]; the requester gets 403 `APPROVAL_SELF_APPROVE` [B5-24]. The approval re-runs every check and queues the send; in the profile the `compliance_approved` event has `actor_admin` = the second admin, and the `kyb_started` event too [B5-26]. (`review.approved` is only set while the status is still `in_review`.) If the business went through changes and a new claim meanwhile, the old request answers 409 `APPROVAL_STALE` (tests): ask again. A super admin approves a PEP business directly with 200.

### Admin state machine
| `status` | Console shows | Actions |
|---|---|---|
| `submitted` | in the queue, on the clock | claim |
| `in_review` | assigned to `claimed_by`, on the clock | request changes, reject, screening decisions, approve |
| `in_review` with `review.approved` | "Approved, sending to partner" | none (refresh); approve again only if `kyb_send_queued` was false or an ops alert says so |
| `changes_requested` | waiting for the owner; `review.customer_reasons` shows what they were told | none |
| `kyb_submitted`, `awaiting_documents`, `kyb_manual_review` | with the partner (`anchor.kyb_status`) | none |
| `verified`, `active` | approved | suspend, rescreen, risk rating; complete review when `review.periodic_review_due` |
| `under_review` | changed after approval, still receiving | complete review, suspend |
| `suspended` | stopped | reactivate (only when `compliance_hold` is set; an owner suspension is lifted on the user) |
| `rejected` | final | none |

**Polling.** The queue: on open and after each action; no faster than every 30 seconds while open. The profile after approve: every few seconds until the status leaves `in_review` or `anchor.send_in_progress` is false and nothing changed for a minute.

### UX the console must surface
1. **Approve does not finish at once.** Never show "Verified" from the approve answer; the status comes later from the partner.
2. **A PEP business needs two people** (unless a super admin). Tell the compliance officer their approve made a request and who can approve it.
3. **Show the customer text before sending a change request or a rejection.** For a rejection the customer always reads "We are unable to approve this business profile.", whatever reason is picked.
4. **Never put screening words in the note expecting the customer to read it.** Notes are internal, but treat them as discoverable records.
5. **Document downloads are logged** with the admin's name. Say so next to the viewer.
6. **Identity numbers are masks** (`****` and the last 4) for every role. There is no way to reveal them; don't build one.
7. **A sanctions decision is final.** It rejects a business that is not yet verified, or suspends a verified one, and opens an AML case on the owner. Confirm before sending.

### AML actions (Task B6)
**Mostly not captured live.** Taken from the code and `tests/business/test_business_aml.py`; B10 captured rescreen, risk rating (raise, lower with a second admin, unchanged) and the two suspend and reactivate refusals on staging (see "Staging run"). The rest could not be run because the sandbox never verified a business. All are `POST` under `/api/v1/admin/businesses/{id}` with the CSRF header.

| Action | Path and body | Permission | Answer |
|---|---|---|---|
| Name screening decision (step up) | `/screening` `{"decision": "false_positive" \| "sanctions", "note": "..."}` | `business.review` | 200 profile; 409 `SCREENING_NOT_OPEN` |
| Screen again | `/rescreen`, no body | `business.review` | 200 profile; 409 `BUSINESS_FINISHED` |
| Risk rating | `/risk-rating` `{"rating": "low" \| "medium" \| "high", "reason": "10 to 1000 chars"}` | `business.review` | 200 `{"outcome": "done", "business": ...}`; **202** `{"outcome": "approval_requested", "approval": ...}` when lowering from high; 409 `RISK_RATING_UNCHANGED` |
| Suspend (step up) | `/suspend` `{"reason_code": "...", "note": "..."}` (the user suspension reason codes) | `business.suspend` | 200 profile; 409 `BUSINESS_ALREADY_SUSPENDED`, `BUSINESS_NOT_SUSPENDABLE`; 422 `REASON_UNKNOWN` |
| Reactivate (step up) | `/reactivate` `{"note": "..."}` | `business.suspend` | 200 `done`, or **202** for reasons needing a second admin; 409 `BUSINESS_NOT_SUSPENDED`, `BUSINESS_SANCTIONS_CONFIRMED` |
| Complete review (step up) | `/complete-review` `{"note": "..."}` | `business.approve` (and `business.approve_pep` with a PEP officer) | 200 profile; 409 `BUSINESS_NO_REVIEW_DUE`, `BUSINESS_SCREENING_OPEN` |

- **Nesting trap:** `rescreen` and the decisions return the profile as `data`; `risk-rating` and `reactivate` return it as `data.business` with `data.outcome`.
- New approval action types in the inbox: `business.risk_lower`, `business.reactivate`.
- New on the profile: `review.periodic_review_due`, `permissions.can_suspend`; for reviewers only `risk_history[]` (`from_rating`, `to_rating`, `reasons`, `actor_type`, `actor_id`, `approval_id`, `note`, `created_at`), `name_screening` (`not_run`, `clear`, `possible_match`, `confirmed_match`) and `compliance_hold` (`null` or `{since, reason_code}`).
- New on queue rows: `periodic_review_due`, `next_review_at`. `overdue` is also true for a due periodic review.
- Approve can now also answer 409 `BUSINESS_SCREENING_PENDING` (screen again, then approve) and `BUSINESS_OWNER_NOT_ACTIVE`; `details.officer_ids` may include the string `"name"`.
- Cash report `GET /admin/aml/reports/ctr`: new top level `business_threshold`, and each row has `account_type` (`individual` or `business`), `business_id`, `business_name`.

## Staging run (Task B10): the real Anchor sandbox

**Captures:** `docs/fe-integration-captures/business/staging/` (README lists every file). Run on `staging-api.timpbills.com`, 2026-12-14 and 15, one test owner and one placeholder business, **Anchor sandbox** (`business_anchor_mode=sandbox`, no real money). Personal fields in the captures are masked as `<field>`. Backend builds: `9612dcb` (first run), `e95d034` (last run). Numbers in brackets are capture files in that folder (`S-40` in the table means `40-...json`).

### What the sandbox taught us (all four are backend fixes, already merged)
| Anchor sandbox answer (read from the real response) | Cause | Fix |
|---|---|---|
| 400 `businessBvn must not be blank` | a business name needs the proprietor's BVN | the create sends the owner's BVN (PR 198) |
| 400 `phoneNumber size must be between 11 and 11` | Anchor wants 11 digit local numbers | phones are sent local, officer phones stored local (PR 200, PR 201) |
| 400 `percentageOwned must not be null` | a director needs a share too | a director sends 0 (PR 200) |
| officer without address, phone, email, or a title from Anchor's list | Anchor refuses them | now required to submit (PR 201) |
| documents never sent: Anchor made the document slots after our send looked | the send found no slots | documents still `uploaded` go out on the next status read (PR 202) |

**FE meaning:** none of these were visible to the owner before. They are why the officer form must ask for address, phone, email and a title, and why `OFFICER_DETAILS_INCOMPLETE` exists.

### Required documents are Anchor's list in sandbox mode [40]
With `business_anchor_mode=sandbox` the list comes from Anchor itself. For `Business_Name` it is exactly these four (descriptions are Anchor's own words, shown as returned):
```json
{"required_documents": [
 {"doc_type": "CERTIFICATE_OF_BUSINESS_NAME", "description": "This is the Certificate showing that the Business Name has been registered with the CAC", "input": "file", "uploaded": true},
 {"doc_type": "BN_NUMBER", "description": "Business Registration number for Registered Business", "input": "text", "uploaded": true},
 {"doc_type": "FORM_CAC_BN_1", "description": "This is the application for registration of Business Name", "input": "file", "uploaded": true},
 {"doc_type": "PROOF_OF_ADDRESS", "description": "A document that proves an address such as utility bills etc.", "input": "file", "uploaded": true}]}
```
- The earlier fake list (before the switch) also had `TIN`. A `TIN` upload made earlier stays stored (`status: "uploaded"`) and is **never sent**: Anchor has no slot for it. Do not show a `TIN` row when it is not in `required_documents`.
- Descriptions are Anchor's wording, not ours: show `doc_type` with your own friendly label and treat `description` as a hint.
- Other registration types (Private_Incorporated and so on) were **not** run against the sandbox.

### New officer errors and view fields (captured)
Bad title [95], 422:
```json
{"success": false, "data": null, "error": {"code": "VALIDATION_ERROR", "message": "Validation failed", "details": [{"type": "literal_error", "loc": ["body", "title"], "msg": "Input should be 'CEO', 'COO', 'CFO', 'President', 'CIO', 'VP', 'Treasurer', 'Controller', 'Manager', 'Partner' or 'Member'", "input": "Managing Director", "ctx": {"expected": "'CEO', 'COO', 'CFO', 'President', 'CIO', 'VP', 'Treasurer', 'Controller', 'Manager', 'Partner' or 'Member'"}}]}, "request_id": "<id>"}
```
Bad phone [96], 422: `details[0]` is `{"type": "value_error", "loc": ["body", "phone"], "msg": "Value error, Enter an 11 digit phone number, for example 08012345678.", "input": "0801234567", ...}`. **The 422 echoes the phone back in `input`** (BVN and ID numbers are never echoed).
`officer_titles` on the business view [84]: `["CEO", "COO", "CFO", "President", "CIO", "VP", "Treasurer", "Controller", "Manager", "Partner", "Member"]`. A completed officer [84]: `title: "CEO"`, `address` as the object with all six keys, `details_status: "ok"`.
**Not exercised live:** the `OFFICER_DETAILS_INCOMPLETE` submit refusal. It shipped after the owner had completed the officer, so it is taken from the code and `tests/business/test_businesses_api.py`: `SUBMIT_INCOMPLETE` 422 with a `missing` item `{"code": "OFFICER_DETAILS_INCOMPLETE", "message": "Add the missing details for this person.", "officer_id": "<uuid>", "fields": ["address", "phone", "email", "title"]}` (`fields` lists only what is missing). After verification the rule is not applied to an officer edit.
Editing an officer once the business is with the partner [97], 409:
```json
{"success": false, "data": null, "error": {"code": "BUSINESS_NOT_EDITABLE", "message": "This business cannot be changed right now.", "details": {"current_status": "kyb_submitted"}}, "request_id": "<id>"}
```

### The review loop, real [30 to 39, 42 to 78]
- Request changes sends the owner reasons in neutral words, e.g. `OFFICER_DETAILS`: "Some details for a director or owner are missing or incorrect." [48], `REGISTRATION_DETAILS`: "We could not confirm the registration details. Please check the registration number and date." [73]. `status` goes `in_review` to `changes_requested`, `can_edit` is `true`, and `review_reasons` carries them.
- The owner edits (officer [50], [56], [62]; business name [73]) and resubmits (`POST /submit`, 200, `status: "submitted"`) [41, 51, 57, 63, 74]; the reasons clear. Compliance claims again [42, 52, 58, 64, 75].
- Approve: 200 `{"outcome": "kyb_send_queued", "kyb_send_queued": true, "business": {...}}` with `status: "in_review"` [44, 46, 53, 59, 65, 70, 76]. **The status is still `in_review` right after approve**: the send runs in the background.
- **Anchor refusing the send is invisible to the owner and shows in the admin view only as `status: "in_review"` with `review.approved` set and `anchor.customer_id: null`** [47, 54, 60, 66, 71]. The console needs an "approved, send not done" state with a retry (approve again is safe). Each refusal above was found this way.
- A name already used at Anchor (here: a probe customer) is refused by Anchor as "Business Customer already exists with that name" and the marker `anchor.create_unknown` stays `true`; a person must check at Anchor before approving again (this is by design so a customer is never created twice).
- When the send works [77]: `status: "kyb_submitted"`, `anchor`: `{"customer_id": "<anchor id>", "kyb_status": "pending", "kyb_checked_at": "...", "send_in_progress": false, "create_unknown": false}`. Owner view [78]: `status: "kyb_submitted"`, `can_edit: false`, `missing: []`.
- After documents are sent [79, 80]: documents with `status: "sent"` are `BN_NUMBER`, `CERTIFICATE_OF_BUSINESS_NAME`, `FORM_CAC_BN_1`, `PROOF_OF_ADDRESS`; `TIN` stays `"uploaded"` (no slot).

### What the sandbox did NOT do: KYB never finished
More than two hours after KYB was started (and about half an hour after the documents were sent), the sandbox still answered `kyb_status: "pending"` and our status stayed `kyb_submitted`: **the sandbox did not approve, reject or ask for documents by itself**. We have no way to drive an outcome there (K6). So these were **NOT verified against the real partner**: `verified` and `active`, opening the business account, the real balance, the merchant code (owner), resolving it, paying a business from a user, suspend with the account freeze, and lifting it. Earlier fake-partner captures for those still stand (B7, B8) and are labelled as such. Someone with Anchor's dashboard (or Anchor support) must approve the sandbox customer before these can be proven.

### Before verification, real responses
- `GET /businesses/{id}/account` [81], 404: `{"code": "BUSINESS_ACCOUNT_NOT_OPEN", "message": "Your business account is not open yet.", "details": null}`.
- `GET /transfers/scan/merchant-code` [82] and `POST /transfers/scan/merchant-code/reset` [83], 404: `{"code": "MERCHANT_NOT_AVAILABLE", "message": "Your business cannot take payments yet.", "details": null}`.
- Show "being verified" and no QR until `status` is `verified` or `active`.

### Admin actions on a business that is not verified yet (real)
| Action | Capture | Answer |
|---|---|---|
| Suspend with an unknown reason | [86] | 422 `REASON_UNKNOWN`, `details.allowed` lists the codes (`fraud_suspected`, `aml_alert`, `mule_activity`, `account_takeover`, `sanctions_match`, `law_enforcement_request`, `anchor_request`, `kyc_failure`, `customer_request`, ...) |
| Suspend | [87] | 409 `BUSINESS_NOT_SUSPENDABLE`, "Only a verified business can be suspended. Reject it instead.", `details.current_status` |
| Reactivate | [88] | 409 `BUSINESS_NOT_SUSPENDED`, "Compliance is not holding this business." |
| Rescreen | [89] | 200, the profile in `data` |
| Risk rating to the same value | [90] | 409 `RISK_RATING_UNCHANGED`, "The rating is already set to that value." |
| Risk rating up (medium to high) | [91] | 200 `{"outcome": "done", "business": {...}}` |
| Risk rating down (high to medium) | [92] | **202** `{"outcome": "approval_requested", "approval": {"id": "<uuid>", "action_type": "business.risk_lower", "summary": {"business_id": "<uuid>", "to_rating": "medium"}, "status": "pending", ...}}` |
| The second admin approves | [93] | 200, approval `status: "executed"`; `risk_history` [94] then lists both changes with `from_rating`, `to_rating`, `actor_type: "admin"`, `actor_id`, `approval_id` (set on the lowering) |

**Not captured live:** screening decisions, suspend and reactivate when they succeed, complete review (all need a verified business or an open match). They stay as described in "AML actions (Task B6)".

## Caveats
- **Merchant captures (B8) used the fake partner** for the business book transfer, with the money side also the fake. Where the money side is the real partner but the business side is still the fake (staging and production until B10), paying a business answers **503 `PAYMENTS_UNAVAILABLE`** and nothing is written: that is the backend refusing to debit a payer for money the fake cannot move (code and tests, not captured). The pending capture was made by telling the fake to answer PENDING and running the sweep step by script; the real partner's timings and webhook path are **NOT verified against Anchor**.
- Anchor was the fake client. The real required documents, their descriptions and any Anchor side failure (503 `BUSINESS_UNAVAILABLE`) are **NOT verified against Anchor**; the staging run in B10 checks them.
- Admin captures used the fake partner and a script in place of the Celery worker, the admin sign in screens and the screening provider (B6); see the captures README.
- Account captures used the fake partner; the account was opened by the script running the sweep step, and the balance capture's money was recorded by a script (B8 not built). The real partner's account numbers and balances are **NOT verified against Anchor**.
- KYB captures used the fake partner. The real partner's document requests, timings and verified flags are **NOT verified against Anchor** (B10 staging run).

## Verification table
| Behaviour | Verified live (local, fake Anchor) | Capture |
|---|---|---|
| Feature off answers `FEATURE_DISABLED` | yes | B3-01 |
| Tier 1 user answers `BUSINESS_NOT_ELIGIBLE` reason `verification` | yes | B3-101 |
| Reason `account` | no (code and tests) | |
| Registration type not open | yes | B3-02 |
| No business yet: `business: null` | yes | B3-03 |
| Create, view with `missing` | yes | B3-04 |
| Second create: `BUSINESS_EXISTS` | yes | B3-05 |
| 30 day cooldown after rejection | yes | B5-172 |
| Required documents list | yes (fake list) | B3-06, B3-27 |
| Owner with someone else's BVN refused | yes | B3-07 |
| Owner with wrong NIN refused | no (tests) | |
| Malformed BVN 422 without echo | yes | B3-08 |
| Owner added; names and DOB from the verified record | yes | B3-09 |
| Owner cannot remove themself | yes | B3-10 |
| Add, duplicate, edit another officer | yes | B3-11, B3-12, B3-13 |
| Submit with items missing | yes | B3-14, B3-28 |
| Wrong file type 415, unneeded type 422 | yes | B3-15, B3-16 |
| Text documents (RC shown, TIN masked) | yes | B3-17, B3-18 |
| File uploads | yes | B3-19 to B3-24 |
| Over 10 MB refused with 413 | yes | B3-25 |
| Re-upload replaces | yes | B3-26 |
| Second owner fills the 5% gap | yes | B3-29 |
| Edit profile in draft | yes | B3-30 |
| Ready view (`can_submit: true`) | yes | B3-31 |
| Submit | yes | B3-32 |
| Edit after submit refused | yes | B3-33 |
| Someone else's business is 404 | yes | B3-34 |
| `CHANGE_INCOMPLETE` after verification | yes (status set in the database) | B3-35 |
| Edit after verification goes to `under_review` | yes (status set in the database) | B3-36 |
| `required_documents: null` when Anchor is down after a save | no (tests) | |
| Anchor's real document list and errors | **no** (fake client) | |
| KYB: partner asks for a document again (`awaiting_documents`, `missing`) | yes (fake partner) | B4-02 |
| KYB: upload of an unlisted type while awaiting refused | yes | B4-03 |
| KYB: requested upload sent on at once (`sent`) | yes (fake partner) | B4-04 |
| KYB: approved, `verified`, `can_edit: false` | yes (fake partner) | B4-05 |
| KYB: partner asks for details again, `changes_requested` | yes (fake partner) | B4-51 |
| KYB: partner refuses, back to `in_review` | yes (fake partner) | B4-61 |
| KYB: `kyb_submitted`, `kyb_manual_review` | no (tests) | |
| KYB: upload kept as `uploaded` when the partner is down | no (tests) | |
| KYB: documents become `approved` after verification | **no** (fake partner never marks verified) | |
| KYB: status from the real partner's webhooks | **no** (fake sends none; tests cover routing) | |
| B5: queue with clock, support view without PEP flag | yes | B5-01, B5-02, B5-31 |
| B5: bad queue filter 400 | yes | B5-03 |
| B5: reason lists | yes | B5-04 |
| B5: profile for compliance and support (support without screening, notes, risk reasons) | yes | B5-05, B5-06 |
| B5: support sees reject codes as `rejected` | yes | B5-30 |
| B5: claim, claim twice 409 | yes | B5-08, B5-09 |
| B5: request changes, unknown reason 422, owner sees `review_reasons` | yes | B5-10, B5-11, B5-101 |
| B5: owner re uploads and resubmits, reasons cleared | yes | B5-102, B5-103 |
| B5: approve blocked by an open screening match | yes (match set in the database; screening is B6) | B5-13 |
| B5: `BUSINESS_IDENTITY_NOT_MATCHED`, `BUSINESS_SEND_IN_PROGRESS`, `BUSINESS_ANCHOR_CREATE_UNKNOWN`, `FEATURE_DISABLED` on approve | no (tests) | |
| B5: step up missing | yes | B5-14 |
| B5: screening decisions `false_positive`, `pep` | yes | B5-15, B5-22 |
| B5: screening decision `sanctions` keeps approve blocked | no (tests) | |
| B5: document download (headers), support 403 | yes | B5-16, B5-17 |
| B5: approve 200, send runs, partner verifies | yes (send run by the script, fake partner) | B5-19, B5-20, B5-104 |
| B5: PEP approve as compliance 202, self approve 403, second compliance approves, send runs | yes (fake partner) | B5-23 to B5-26 |
| B5: stale PEP request 409 `APPROVAL_STALE` | no (tests) | |
| B5: reject, owner view, cooldown | yes | B5-29, B5-171, B5-172 |
| B5: send retried by Celery after a partner error, ops alert after 3 | no (tests cover the not approved and moved cases; retry timing not run) | |
| B5: the real partner's answers after approve | **no** (fake partner) | |
| B7: account not open while `verified` (404 `BUSINESS_ACCOUNT_NOT_OPEN`) | yes (fake partner) | B7-01, B7-02 |
| B7: account opened, business `active` | yes (opened by the sweep step run by the script) | B7-03, B7-04 |
| B7: balance after money in | yes (credit recorded by a script; B8 not built) | B7-05 |
| B7: someone else's business 404, switched off 403 | yes | B7-21, B7-31 |
| B7: `account_number_masked` just `******`, `status` `frozen` or `closed` | no (tests and code) | |
| B7: real partner account number and balance | **no** (fake partner) | |
| B8: owner merchant code and reset; old code inactive | yes | B8-01, B8-02, B8-13 |
| B8: resolve a merchant code: registered name, verified mark, no personal name | yes | B8-03 |
| B8: pay a business; business account balance up | yes (fake partner) | B8-04, B8-05 |
| B8: merchant request QR, paid once, second pay 409 | yes (fake partner) | B8-06 to B8-10 |
| B8: pending then settled; same key replay shows `success` | yes (fake told to hold; sweep run by the script) | B8-11, B8-12 |
| B8: over the business receive limit 422 | yes (limit set in the database) | B8-15 |
| B8: frozen account: scan inactive, pay 404 | yes (status set in the database) | B8-16, B8-17 |
| B8: no business 404, switched off 403 and inactive | yes | B8-18, B8-19, B8-20 |
| B8: payer limits and gate count business payments | no (tests) | |
| B8: 503 `PAYMENTS_UNAVAILABLE` while the business side is fake and the money side real | no (tests) | |
| B8: lost answer looked up, never sent twice; absent row failed | no (tests) | |
| B8: business payment through the real partner's webhook | **no** (fake partner; tests cover routing) | |
| **Staging run (B10), real Anchor sandbox, backend e95d034** | | |
| Required documents are Anchor's own list in sandbox mode | yes (live) | S-40 |
| Customer create accepted by the sandbox (after PR 198, 200, 201) | yes (live) | S-77 |
| Sandbox refusals read: businessBvn, phone, percentageOwned, officer details, title list | yes (live; read from the real answers, found by script) | not saved as captures: the owner sees none of them |
| Documents sent on a later read (PR 202); `TIN` has no slot | yes (live) | S-79, S-80 |
| Officer bad title 422, bad phone 422, `officer_titles` on the view | yes (live) | S-95, S-96, S-84 |
| Officer edit while with the partner: 409 | yes (live) | S-97 |
| `OFFICER_DETAILS_INCOMPLETE` on submit | **no** (tests only) | |
| Request changes (officer, registration reasons), edit, resubmit, claim, approve | yes (live) | S-42 to S-76 |
| Name already used at Anchor: send refused, `create_unknown` stays | yes (live, by a probe customer) | S-71 area, not a saved capture |
| KYB result from the sandbox (`verified`, rejected, awaiting documents) | **no: the sandbox stayed `pending`** | S-80, S-84 |
| Business account opened, balance, `active` | **no** (never verified) | |
| Merchant code before verification: 404 `MERCHANT_NOT_AVAILABLE` | yes (live) | S-82, S-83 |
| Account before verification: 404 `BUSINESS_ACCOUNT_NOT_OPEN` | yes (live) | S-81 |
| Merchant code, resolve, pay a business, suspend and freeze, lift | **no** (never verified); earlier fake-partner captures only | |
| Admin: suspend and reactivate refusals, rescreen, risk rating up, down (202) and second admin approval | yes (live) | S-86 to S-94 |
| Admin: screening decision, suspend and reactivate success, complete review | **no** | |
| Non business-name registration types against the sandbox | **no** | |

