# New VTPass services: design

Date: 2026-10-31. Status: approved by Adebayo 2026-10-31.
Repos: `timpbills-backend`, `timpbills`, `timpbills-marketing` (admin only).
UI source: `docs/UI-handoff/Timpbills 2/timpbills-services.jsx`, section "New services" of
`Timpbills Redesign.html` (workspace root `docs/`).

## 1. Why

Timpbills sells airtime, data, electricity and cable through VTPass. Adebayo wants to widen
the offer using the same supplier and the same purchase flow, with UI parity to the handoff.

## 2. Scope

**In (Adebayo's call):** All services page, international airtime, Showmax, WAEC (result
checker, registration), JAMB.

**Out (Adebayo's call, 2026-10-31):** NECO and all insurance (motor, personal accident, home
cover). Motor is available on VTPass but was cut too. No tiles, no "coming soon".

**Not in scope (my call):** Smile and Spectranet (in the doc links, not in the design);
international data and PIN/voucher products (design shows top-up only).

**Anti-goals:** a price shown that differs from the price charged; PINs readable where they
should not be; a tile for something a user cannot buy.

## 3. Where the design changes to match VTPass

Facts below come from VTPass docs and its public catalog (2026-10-31), sandbox unless stated.

| Screen | Design | Build instead | Why |
|---|---|---|---|
| All services | Education has NECO; Insurance group | WAEC and JAMB only; no Insurance group | Scope |
| Showmax | 4 monthly plans, "Monthly" label | Plans from the API, grouped by duration | 11 plans at 1, 3 and 6 months |
| Showmax | "voucher code by SMS" | Show the voucher in the app and email it | VTPass returns it in the response; SMS delivery undocumented |
| WAEC | Fixed ₦3,900 | Live price | ₦5,350 on live |
| JAMB | UTME, Mock, Direct Entry | Variations from the API | Only `utme-mock`, `utme-no-mock` |
| JAMB | Candidate plus phone on profile | Candidate name only | Verify returns `Customer_Name` only |
| Intl airtime | Network detected from number | Operator picker | No detection endpoint; operators come per country |
| Intl airtime | "POPULAR" countries | Searchable A to Z list | Rule: no "popular" without data |
| Intl airtime | Striped flags | `flag` image from VTPass | Provided by the API |

Everything else follows the handoff: layouts, copy, spacing, tints, "NEW" badges.

## 4. Decisions

Marked **(mine)** where I chose; Adebayo can overrule while reading.

1. **Prices are always server-resolved** from VTPass variations, never client-sent. Existing
   rule. Sold at face value with no markup: VTPass warns against selling JAMB above approved
   pricing, and it keeps "You pay" simple. **(mine)**
2. **Availability is server-controlled (mine).** New `GET /bills/services` returns the enabled
   service ids, driven by env flags defaulting off. Mobile shows a tile only when enabled. This
   lets us ship before VTPass confirms each live product, and switch one off without a release.
3. **Delivered items (mine).** One normalized list in `tx.meta["delivered_items"]`:
   `[{"kind": "pin"|"token"|"voucher", "value": str, "serial": str|null}]`. Extraction from
   the differing VTPass fields lives in one function: JAMB `Pin` (strip the `Pin : ` prefix),
   WAEC checker `cards` (accept `Serial`/`Pin`), WAEC registration `tokens`, Showmax `Voucher`.
4. **Persist inside `apply_provider_result` (mine).** That is the path shared by the sync
   purchase, webhook and reconcile worker, so a pending purchase still gets its PINs. Today
   electricity saves its token only after the sync path, so a token landing later through
   reconcile is not saved; this design must not copy that. Never overwrite existing
   `delivered_items`: VTPass's requery sample shows different card values from the purchase.
5. **A delivered response with no extractable item is not a silent success (mine).** The user
   has paid and holds nothing. Log at ERROR and notify ops; the tx stays success with
   `meta["delivery_issue"] = "items_missing"`, which mobile and admin render as a "contact
   support" state. Not auto-refunded, because VTPass may have charged us.
6. **PIN protection (mine).** Values are returned only to the owning user via
   `GET /transactions/{ref}`. Admin APIs mask them to the last 4 characters. They never go to
   logs or `notification_logs`. They are excluded from the shareable receipt image; the detail
   page has Copy. Encryption at rest is not added: electricity tokens are stored the same way,
   and the existing DB controls apply. Note `webhook_events` keeps raw bodies, so masking there
   is part of the build.
7. **Transaction types (mine).** New `education` and `international_airtime` enum values
   (Postgres `tx_type_enum`, `ALTER TYPE ... ADD VALUE`, an irreversible migration; downgrade is
   a no-op). Showmax stays `cable` with `service_id=showmax`, so it sits with cable in history.
   Both new types join `REFUNDABLE_ON_FAILURE`.
8. **Showmax is a separate endpoint (mine)**, not a mode of `/bills/cable`: it has phone, not
   smartcard, and no renew or validate. On mobile it remains inside the Cable TV page as a
   provider, as designed, and the All services tile opens Cable with Showmax preselected.
9. **Quantity (mine).** WAEC checker and registration: 1 to 5 PINs. JAMB: always 1.
10. **Email (mine).** "Send PINs to" shows the account email, read-only. If there is no verified
    email the row is hidden and the purchase is still allowed: PINs stay in the transaction
    detail, and the delivery push points there. A new `education_pins_delivered` event sends
    them; Showmax vouchers use an equivalent template.
11. **Purchases go through existing gates:** `require_idempotency_key`,
    `require_full_auth_gates`, `require_pin_token`, wallet-first, 30/minute per user, card
    funding through `PendingBillIntent`.

## 5. API (new, under `/api/v1/bills`)

| Method and path | Purpose |
|---|---|
| `GET /services` | Enabled service ids |
| `GET /showmax/plans` | Variations, 30 min cache |
| `POST /showmax` | `{phone, variation_code}` |
| `GET /education/products?exam=waec\|jamb` | Variations for `waec`, `waec-registration` or `jamb`, 30 min cache |
| `POST /education/validate-jamb` | `{profile_id, variation_code}`, 5 min cache keyed by user, profile and variation |
| `POST /education` | `{service_id, variation_code, quantity, profile_id?}`; JAMB requires a cached validation for that profile, else 409 |
| `GET /airtime/international/countries` | 24 h cache; Nigeria removed |
| `GET /airtime/international/operators?code=` | Top-up product type only, 24 h cache |
| `GET /airtime/international/variations?operator_id=` | Priced products, 30 min cache |
| `POST /airtime/international` | `{country_code, operator_id, variation_code, phone, amount?, expected_amount}` |

The `BillProvider` Protocol, `VTPassClient` and `FakeVTPassClient` extend to match. VTPass
needs `email` on foreign-airtime pay. JAMB, WAEC and Showmax use `phone=user.phone` or the
entered number as documented.

## 6. Mobile

- **All services:** new route, reached from the Home "More" tile (inert today). Grid groups per
  handoff, client-side search. Flights keeps its existing behaviour.
- **New shared widgets in `core/widgets`:** search field, radio card, info note. Reuse
  `BillSegmentedControl`, `BillChipGrid`, `BillProviderTile`, `ReceiptRow`, `AppText`,
  `AppButton`, `BrandTextField`, `context.semantic`. No bespoke UI.
- **Airtime page:** Local and International segmented toggle; country sheet is full width.
- **Education:** exam body, product, quantity, JAMB verify. "Your PINs are ready" follows the
  handoff. PINs are polled from `GET /transactions/{ref}` as other status pages do; if still
  pending after polling, the screen says so and the PINs appear in the transaction detail.
- **Register each new money path in all three interceptors** (`idempotency`, `pin_token`,
  `money_path_retry`). A miss produces a 401 that logs the user out. Extract the shared
  constant while there.
- **Register new types:** `tx_display`, `TxTypeVisuals`, Bills filter group, pay-again,
  `PaymentSummary`, `funding_status_page` resume switch, transaction detail rows, and
  `shareable_receipt_card` (must not treat delivered items as a token hero).
- **Old app builds** render unknown types with the generic fallback; acceptable. The client
  holds `type` as a plain string, so new values cannot break parsing or lists.

## 7. International airtime pricing (updated 2026-11-01)

Pricing comes from live `service-variations` for each operator: `fixedPrice: "No"` charges
`variation_rate` x the foreign amount, within `variation_amount_min/max`; `fixedPrice: "Yes"`
charges `charged_amount` in NGN. `currency` sits at content level. No fee and no markup
(Adebayo, 2026-10-31).

Open until one real purchase: docs say `amount` is ignored, while the sandbox requires it and
echoes it. See `docs/sop/2026-11-01-intl-airtime-purchase.md`.

## 8. Must prove against sandbox before each service ships

- **Quantity amounts (first task of step 1):** `translate_response` reads delivered amount from
  `transactions.amount`. If that is the unit price on a 2-PIN purchase, the partial-delivery
  logic would falsely refund half. Capture a real quantity 2 response. Plan for the fix: when
  the response carries `unit_price` and `quantity`, delivered is their product. Quantity stays
  1 until this is proven.
- **Showmax fee (mine):** the doc sample shows `convinience_fee: 100` and `total_amount: 8416`
  on an ₦8,400 plan, against "0 %" in the catalog. The user pays the plan price; any VTPass fee
  is ours to absorb. If the sandbox shows a real fee, tell Adebayo before enabling Showmax.
- **Sandbox test values:** phone `08011111111`, JAMB profile `0123456789`.

## 9. Admin console

Add new types to `TYPE_OPTS`, `REFUNDABLE_TYPES` and the type union in `timpbills-marketing`,
with masked delivered items on the detail page.

## 10. Build order

1. Backend foundation: enum migration, `delivered_items`, `/services`, masking.
2. All services page (with flags, shows only existing services until others are on).
3. Showmax, backend then mobile.
4. WAEC and JAMB, backend then mobile.
5. International airtime, after section 7 clears.
6. Admin console updates; release.

Steps 2 to 4 do not wait for VTPass's answers: everything is built behind flags, and a product
is enabled once confirmed on the live account. Step 5's purchase does wait.

Each shipment carries an SOP, checklist update and an FE guide from live sandbox captures.
Backend PRs target `develop`. Opus reviews money paths; Sonnet implements.

## 11. Needed from outside

From VTPass (Adebayo): which of JAMB, Showmax, WAEC registration and international airtime are
enabled on our live account; live pricing; how international airtime is priced.

## 12. Left to the builder

Screen composition detail within the handoff, cache key names, test structure, and how to
split PRs inside each step.
