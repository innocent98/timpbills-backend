# FE integration guide: open a business profile (business customers, Tasks B3 and B4)

Every body here is copied from a live call against the **local app** on 2026-12-10 (branch `feature/business-onboarding-api`, scratch Postgres and Redis). The captures are in `docs/fe-integration-captures/business/onboarding/`, cited as `[B3-NN]`, and their README explains the placeholders. Anchor was the **fake client** for the whole run: anything that depends on Anchor's real answers is marked **NOT verified against Anchor**. A staging pass follows after merge (Task B10). See the verification table at the end.

The KYB section (Task B4) cites `[B4-NN]` captures from `docs/fe-integration-captures/business/kyb/`, made the same day on branch `feature/business-kyb-state`. Admin review (B5) isn't built yet, so for those captures a script stood in for compliance approving the business; everything the app did after that went through the HTTP API.

Out of scope here: admin review and its reason texts (B5), the business account and receiving money (B7), and the merchant QR (B8). This guide grows as those ship.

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

**3. The partner asks for details to be entered again: `changes_requested`** [B4-51]. `{"status": "changes_requested", "can_edit": true, "can_submit": true, "missing": []}`. Same screen as when compliance asks for changes. The partner's own reason is internal and is **not** returned; the reason text comes with B5.

**4. The partner refuses.** The user never sees `kyb_rejected`: the business goes straight back to `in_review` for compliance to decide [B4-61]: `{"status": "in_review", "can_edit": false, "can_submit": false, "missing": []}`.

**5. Partner still working: `kyb_submitted` or `kyb_manual_review`.** Show "We are reviewing your business". (Both are reached in the tests; neither is a separate capture, because the fake partner answers at once.)

**Traps**
- **`missing` is non-empty but `can_edit` is false in `awaiting_documents`.** The only thing the user can do is upload the listed documents. Don't open the edit form, and don't gate the upload button on `can_edit`.
- **The upload answer's `status` can be `sent` or `uploaded`.** Both mean the upload worked.
- **Statuses change without the user doing anything** (a partner answer, or our 15 minute check). There are no pushes for these yet.

**Polling.** Refresh `GET /me` when the business screen opens and after an upload. While the status is `kyb_submitted`, `awaiting_documents` or `kyb_manual_review`, a refresh at most every few minutes while the screen is open is plenty; the backend itself checks every 15 minutes.

## State machine
| `status` | Meaning for the user | App shows | `can_edit` | `can_submit` |
|---|---|---|---|---|
| `draft` | being filled in | the form and `missing` | yes | when nothing is missing |
| `submitted`, `in_review` | waiting for our review | "We are reviewing your business" | no | no |
| `changes_requested` | we asked for changes | the form and what to change (reason text comes with B5) | yes | when nothing is missing |
| `rejected` | not approved | "Your business could not be approved"; a new profile is possible after 30 days | no | no |
| `kyb_submitted`, `kyb_manual_review` | with our partner | "We are reviewing your business" | no | no |
| `awaiting_documents` | our partner needs a document again | the documents in `missing`, upload only [B4-02] | no | no |
| `kyb_rejected` | never shown: moves straight back to `in_review` [B4-61] | as `in_review` | no | no |
| `verified` | approved, account being opened (B7) | business home | no [B4-05] | no |
| `active` | approved and live | business home | yes | no |
| `under_review` | approved, a change is being reviewed | business home with a "Changes under review" note; it still receives money | yes | no |
| `suspended` | paused | "Your business is paused. Contact support." | no | no |
| `closed` | closed | allow opening a new profile | no | no |

Reached live: `draft`, `submitted`, `in_review`, `awaiting_documents`, `verified`, `changes_requested` (from the partner), and `active` to `under_review`. The rest come with B5. **Polling:** after submit, refresh `GET /me` when the business screen opens. Review takes hours to days, so don't poll in a loop. There are no pushes on status changes yet.

## UX the FE must surface
1. **The owner's own details are fixed.** Show their name and date of birth from their verified profile, read only. If they're wrong, the fix is identity support, not this form.
2. **Everyone owning 5% or more must be listed.** Show the unlisted share (`unlisted_percent`) on the people step, so the user knows how much is left to account for.
3. **Editing after approval sends the business back to review.** Before saving any edit on an `active` business, warn: "Your changes will be reviewed. You can keep receiving payments meanwhile."
4. **A replaced document after review is kept for our records.** The user just sees the new one. No action needed, but don't promise the old file is deleted.
5. **No screening words.** For `pending` or `needs_attention`, show the given message only. Never say screening, AML, sanctions, flagged or investigation.
6. **Our partner asked for a document again.** In `awaiting_documents`, tell the user plainly which document is needed and why the business isn't approved yet: "Our partner needs this document again to finish checking your business." Without it they'll think they're stuck in review.
7. **Approval can arrive while the app is closed.** The status moves on its own; show the new state the next time the screen opens rather than assuming nothing changed.
8. **Cooldown.** After a rejection, `BUSINESS_COOLDOWN` (409, "You can start a new business profile later.", `details.retry_after` is an ISO date) means the user can start again from that date. Show the date (from the code and tests, **NOT verified live**: it needs a rejection, which comes with B5).

## Caveats
- Anchor was the fake client. The real required documents, their descriptions and any Anchor side failure (503 `BUSINESS_UNAVAILABLE`) are **NOT verified against Anchor**; the staging run in B10 checks them.
- Admin review statuses and reason texts need B5; this guide will be updated as it ships.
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
| 30 day cooldown after rejection | no (tests; needs B5) | |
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
