# SOP: Anchor card client and fake (virtual cards plan Task C1, 2026-12-10)

> Status: **PR open to `develop`, not merged** (branch `feature/cards-anchor-client`). No migration, no endpoint, no behaviour change for users: nothing calls the card client yet. Nothing in production was touched.

## What shipped
The integration layer for virtual cards: an `AnchorCardApi` interface, the real `AnchorCardClient` (Anchor's documented card endpoints), a fake card product inside `FakeAnchorClient` with scripted outcomes, a factory selector and two settings. Tasks C3 to C8 build the card services on top of it.

## Why
Adebayo approved the virtual cards plan (PR #137, decisions C1 to C16) on 2026-12-10 with C1 = "build our side against a fake now, go live only with a naira card". Anchor has no card sandbox we can use yet (question A2), so the services must be built and tested against a fake that behaves like Anchor's documented model: a prefunded card with its own balance, filled and emptied by card transfers.

## How
- **Real client** `AnchorCardClient` (`app/integrations/anchor/cards.py`) subclasses `AnchorClient`: same host, key, transport, retry and logging rules. POSTs (create, freeze, transfer, reveal) are never retried; GETs retry on 502/503/504 and timeouts.
- **Defensive against the docs' inconsistencies** (plan section 2):
  - create answers 200 or 201, both accepted;
  - state read from `cardStatus` or `status`, upper cased;
  - cancel sends `DELETE` (the docs write `DEL`); a 204 with no body or a 404 counts as done;
  - freeze and unfreeze answers may omit the id, so the id we asked for is merged in;
  - unfund sends `reference` and `customerReference` (the docs show `customerReference` for unfund) and the parser reads either.
- **Amount units (question A6)** are converted in one place, `card_amount_to_wire` and `card_amount_from_wire`, constant `CARD_TRANSFER_AMOUNT_UNIT = "minor"`. `test_amount_units_pinned` fails if anyone changes one side only.
- **Card numbers never stored (decision C7).** `AnchorCard` has `last4` and `masked_pan` only. A `maskedPan` with more than 10 digits (that is, a whole number) is dropped. `GET /cards/details` is never called by us: the client only builds `card_details_url()` for the app, from `ANCHOR_CARDS_BASE_URL` (falls back to `ANCHOR_BASE_URL`).
- **Reveal token** is a `SecretStr`: `repr`, `str` and JSON dumps show `**********`. Nothing logs it.
- **Unknown is never "no".** `find_card_by_description` uses an undocumented list path; a 404 or 405 there raises `AnchorUnavailable("card_list_unsupported")` so the create sweeper (C3) never reads "cannot list" as "no card" and creates a second card. `get_card_transfer_by_reference` follows the book transfer `by-reference` path; Task C11 confirms both.
- **Fake** (`app/integrations/anchor/fake_cards.py`, mixed into `FakeAnchorClient`): shares the fake deposit account balances, so funding takes money from the fake account and unfunding returns it. Hooks: `card_create_outcome` (ACTIVE or PENDING), `activate_card`, `card_fail_next(status, after_record)` (refused, or made at Anchor but we saw a timeout), `card_transfer_outcome` (COMPLETED, PENDING, FAILED), `card_transfer_fail_next(status, after_record)`, `settle_card_transfer`, `card_refuse_unfreeze`, `add_card_payment`, `update_card_payment`, `set_card_balance`. Refusals Anchor would give (insufficient balance, frozen account, inactive card, reused reference) happen naturally.
- **Selection.** `select_anchor_card_client()` returns the fake under the existing dev rule, or when `ANCHOR_CARDS_FAKE=true`. That flag exists so staging can prove the card journey before Anchor opens a card sandbox. Settings refuse to boot with it outside dev, test and staging (`_refuse_fake_cards_outside_staging`, an allow list like the sandbox BVN alias).
- **Rejected:** a separate fake class with its own balances (fund and unfund would not move fake deposit money, so the C4 mirror tests could not prove Anchor and the mirror agree).

## What's involved
| File | Change |
|---|---|
| `app/integrations/anchor/cards.py` | new: `AnchorCardApi` protocol, parsers, `AnchorCardClient` |
| `app/integrations/anchor/fake_cards.py` | new: `FakeCardsMixin` |
| `app/integrations/anchor/fake.py` | `FakeAnchorClient(FakeCardsMixin)`, `_init_cards()` in `__init__` |
| `app/integrations/anchor/schemas.py` | `AnchorCard`, `CardTransferResult`, `CardPayment`, `RevealToken` |
| `app/integrations/anchor/factory.py` | `select_anchor_card_client()` |
| `app/core/config.py` | `ANCHOR_CARDS_BASE_URL`, `ANCHOR_CARDS_FAKE`, boot validator |
| `tests/integrations/test_anchor_cards_client.py`, `test_anchor_fake_cards.py` | 49 new tests |

## Verification
- `pytest tests/integrations/test_anchor_cards_client.py tests/integrations/test_anchor_fake_cards.py tests/integrations/test_anchor_fake.py tests/integrations/test_anchor_fake_transfers.py`: 63 passed (Postgres and Redis scratch containers, CI env values).
- Plan test names covered: `test_create_accepts_200_and_201`, `test_status_and_cardStatus_both_parsed`, `test_cancel_sends_delete`, `test_pending_transfer_not_completed`, `test_amount_units_pinned`, `test_reveal_token_never_logged` (caplog at DEBUG), `test_fake_scripts_fail_and_timeout`.
- `ruff check` and `ruff format --check` (0.8.6) clean on the touched files. CI runs the full suite.
- **Not verified live:** every Anchor body shape here comes from the docs, not a capture (no card sandbox, question A2). Task C11 runs `scripts/probe_anchor_cards.py` on the sandbox and replaces these assumptions.

## Operate / roll back
Nothing to operate: no caller yet. `ANCHOR_CARDS_FAKE` defaults to false. Revert the PR to roll back.

## Follow-ups
- C11: confirm with a sandbox capture the list path, the by-reference path, transfer amount units, the status after cancel, and the reveal token body field name (`token` is assumed; `revealToken` and `accessToken` are also read).
- The fake keeps state in process memory. Staging with several workers would see different fake cards per process; staging proof with `ANCHOR_CARDS_FAKE` needs one API worker and the Celery worker pointed at the same fake, or a Redis backed fake (decide in Task C10).
