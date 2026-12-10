# FE integration guide: Help centre content (UI gap 17)

Backend PR: `feature/help-content` (to `develop`). Ledger: `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md` section 17.

Every body below was captured from the running app (local uvicorn) by `scripts/capture_help_content.py`. Captures: `docs/captures/help-content/`. This is not a staging capture.

## 1. What it is

The FAQ list, its categories and the support contacts for the Help centre, from one endpoint. The content lives in a file on the backend, so **copy changes ship with a backend deploy, not an app release**.

**Today the FAQ list is empty on purpose:** the wording is waiting on Adebayo. Keep the FAQ card and search hidden while `faqs` is empty, as the app does now. Contacts are filled.

## 2. Endpoint

`GET /api/v1/help`
- **No auth.** Help must work before sign-in. A token is accepted and ignored.
- Rate limit 60/min per IP.
- Response headers: `Cache-Control: public, max-age=300` and an `ETag`.

### 2.1 Today's content

Capture `01-help-shipped`, status 200:

```json
{
  "success": true,
  "data": {
    "version": "2026-12-09.1",
    "contacts": {
      "email": "support@timpbills.com",
      "phone": "+2347038671205",
      "phone_display": "+234 703 867 1205",
      "whatsapp_url": "https://wa.me/2347038671205",
      "hours": null
    },
    "categories": [],
    "faqs": []
  },
  "error": null,
  "request_id": "7bf11052dbaf4a1195c8441d32698a7b"
}
```

### 2.2 Shape with FAQs (placeholder content)

For this capture only, a file of obvious PLACEHOLDER text was swapped in to show a non-empty list (capture `04-help-with-faqs`). The real wording will differ; the shape will not:

```json
{
  "success": true,
  "data": {
    "version": "placeholder-capture-1",
    "contacts": {
      "email": "support@example.com",
      "phone": "+2340000000000",
      "phone_display": "+234 000 000 0000",
      "whatsapp_url": "https://wa.me/2340000000000",
      "hours": "PLACEHOLDER hours"
    },
    "categories": [
      {
        "id": "wallet",
        "title": "PLACEHOLDER Wallet"
      },
      {
        "id": "security",
        "title": "PLACEHOLDER Security"
      }
    ],
    "faqs": [
      {
        "id": "wallet-1",
        "category": "wallet",
        "question": "PLACEHOLDER question one?",
        "answer": "PLACEHOLDER first paragraph.\n\nPLACEHOLDER second paragraph."
      },
      {
        "id": "security-1",
        "category": "security",
        "question": "PLACEHOLDER question two?",
        "answer": "PLACEHOLDER answer."
      }
    ]
  },
  "error": null,
  "request_id": "59e752eff7764b1191f651f758876e96"
}
```

| key | meaning |
|---|---|
| `version` | changes whenever the content changes; fine to show in a debug footer, do not parse |
| `contacts.email` | `mailto:` target; `null` means hide the email row |
| `contacts.phone` | E.164, for `tel:`; `null` means hide "Call us" |
| `contacts.phone_display` | how to show the number |
| `contacts.whatsapp_url` | open as is; `null` means hide WhatsApp |
| `contacts.hours` | free text such as opening hours; `null` today, so hide the line |
| `categories[]` | `{id, title}` in display order (tabs or chips) |
| `faqs[]` | `{id, category, question, answer}` in display order; `category` is always one of `categories[].id` |

Rendering traps:
- `answer` is **plain text**. Paragraphs are separated by a blank line (`\n\n`). There is no HTML or markdown: split on `\n\n` and render text, never as HTML.
- All five contact keys are always present; each may be `null` independently.
- Search runs on the phone over `question` and `answer`; there is no search endpoint.

### 2.3 Caching and revalidation

Cache the body with its `ETag`. On the next open, send `If-None-Match: <etag>`. An unchanged file answers 304 with no body (capture `02-help-revalidate-304`, status 304):

Response headers, copied from the capture (the body is empty):

```
cache-control: public, max-age=300
etag: "a87448d993df13cf"
```

An old ETag gets the full 200 (capture `03-help-stale-etag`, status 200).

**UX instruction:** if the call fails (offline), show the cached copy. If there is no cache, show the contacts screen with the email from the last cached body or hide Help actions; do not show an error page for Help.

## 3. Errors

| When | Status | Notes |
|---|---|---|
| Too many calls | 429 `RATE_LIMITED` | **NOT LIVE** (shared limiter) |
| Content file broken | 500 | cannot happen in a deployed build: CI loads the shipped file (`test_the_shipped_file_is_valid`) |

## 4. Verification

| Behaviour | Verified |
|---|---|
| Shipped content (empty FAQs, published contacts) | live (capture 01) |
| Non-empty FAQ shape | live with placeholder content (capture 04) |
| ETag 304 and stale-ETag 200, `Cache-Control` | live (captures 02, 03) |
| No auth needed | live (all captures sent no token) |
| Schema refuses duplicate ids, unknown category, blank question, bad email, non-https WhatsApp, extra keys | automated tests only, **NOT LIVE** |
| 429 | **NOT LIVE** |
| Staging | **NOT LIVE** until merged and deployed |
