# SOP: Help centre content endpoint (UI gap 17)

## What shipped
`GET /api/v1/help`, a public endpoint that serves the Help centre's FAQ list, categories and support contacts from `app/content/help.json`. Branch `feature/help-content`, PR to `develop` (number in the checklist). No migration, no setting.

## Why
The redesigned Help centre (ledger `timp/docs/ledgers/2026-12-10-ui-redesign/backend-gaps.md`, section 17) had no content source: `HelpRepository` returned nothing, so the FAQ card, search and "Call us" were hidden. The lead asked for a server-side source so the copy changes without an app release.

## How
- **A content file in the repo, validated strictly on load.** `app/services/help_content.py` defines the schema (pydantic, `extra="forbid"`, frozen):
  - ids `^[a-z0-9][a-z0-9_-]{0,39}$`;
  - unique category and FAQ ids, and every FAQ's category must exist;
  - non-blank question and answer;
  - email validated; phone in E.164; WhatsApp only `https://wa.me/<digits>`.
  - `test_the_shipped_file_is_valid` loads the real file in CI, so a broken edit fails the PR, not users.
- **Cached for the process life** (`lru_cache`), with a strong ETag (sha256 of the canonical JSON). The endpoint answers 304 on a matching `If-None-Match` and sends `Cache-Control: public, max-age=300`.
- **Public** (`app/api/v1/endpoints/help.py`): Help must work before sign-in. Per-IP limit of 60/min. Nothing user-specific is in it.
- **Plain-text answers**, paragraphs split by a blank line, so the app never renders HTML from the server.

Content decisions:
- **FAQs ship empty.** The marketing FAQ page (`timpbills-marketing/app/(marketing)/faqs/page.tsx`) is approved copy, but parts are out of date: flights are not built, it says "iOS 14+" while the app needs iOS 15 or later, and the agent network is listed for "H2 2026". Choosing and updating the wording is Adebayo's call. The app hides the FAQ card while the list is empty.
- **Contacts are the published ones:**
  - email `support@timpbills.com` (what the app's settings page, transaction detail and `assets/legal/terms.md` use);
  - phone and WhatsApp `+234 703 867 1205` (marketing contact page, terms and privacy pages);
  - hours `null` (not published anywhere).
  - The marketing contact page shows `hello@timpbills.com` instead of support@; worth aligning.

Rejected:
- A DB table with admin CRUD. Better for non-developers but much larger; follow-up if copy changes often.
- Bundling copy in the app. Every change would need a store release.

## What's involved
| Area | Path |
|---|---|
| Content | `app/content/help.json` (ships in the image: the Dockerfile copies `./app`) |
| Loader and schema | `app/services/help_content.py` |
| Endpoint | `app/api/v1/endpoints/help.py`, mounted in `app/api/v1/api.py` |
| Tests | `tests/api/test_help_content.py` |
| Captures and FE guide | `scripts/capture_help_content.py`, `docs/captures/help-content/`, `docs/fe-integration-guide-help-content.md` |

## Verification
- 11 tests:
  - the shipped file is valid;
  - public shape and order;
  - ETag 304;
  - 7 invalid-content cases refused;
  - contacts may all be null.
- Live captures against local uvicorn (with a scratch Redis for the limiter): shipped content 200, matching ETag 304, stale ETag 200, and a run-only PLACEHOLDER file for the non-empty FAQ shape. The script refuses to swap the file if it has local edits and restores it in `finally`.

## Operate: how to change the content
1. Edit `app/content/help.json`:
   - add categories (`{id, title}`) and FAQs (`{id, category, question, answer}`) in display order;
   - answers are plain text, with `\n\n` between paragraphs;
   - no dashes in user-facing copy (house rule).
2. Bump `version` (e.g. `2026-12-20.1`).
3. Run `pytest tests/api/test_help_content.py`; it loads the real file.
4. PR to `develop` as usual. On deploy the new content and a new ETag are live; apps revalidate within 5 minutes of opening Help.

Roll back: revert the PR, or the content commit alone.

## Follow-ups
- FAQ wording from Adebayo. A starting point is the marketing FAQ page minus its stale answers.
- Support hours, if any.
- Align the marketing contact email (`hello@`) with `support@`.
- Gap 18 (terms short version) could live in this same file if approved (see the ledger proposal).
