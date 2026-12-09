# FE integration guide: Anchor migration and cut-over (phase 7)

All bodies below are copied from real responses captured against STAGING on 2026-12-09 (image `dbd9a5a`). `[P7-NN]` points to `docs/fe-integration-captures/anchor-phase7-staging/NN-*.json`, and that folder's README explains the run and the placeholders. Where something could not be exercised live, this guide says **NOT verified live** inline, and it says where the shape came from instead.

Mobile R1 (`timpbills` `main` `64b295b`, 1.2.8+11) already implements this. This guide is the contract for it and for any later client.

## 1. What this is, in the user's terms

Timpbills is moving every wallet from Paystack to an Anchor (Providus) bank account.

- **New users** get an Anchor account through the normal BVN step (phases 2 to 6, unchanged).
- **Existing users who already verified their BVN with us** (tier 2 or 3) get a one-screen "Get your new Timpbills account" flow. They retype their BVN, and we may ask for gender and address. Their account opens and their balance moves over automatically. That is **L5 activation**.
- **Once the public switch is on** (`anchor_rollout = public`, as on staging), a wallet still on Paystack is **frozen**. The user can see the balance but cannot spend it until their new account opens and the balance moves. Card top-up is retired for everyone.
- **Old app builds** can be forced to update with 426 on money routes (off while the minimum build is 0).

## 2. Headers every request must send

```
X-App-Version: 1.2.8+11
X-App-Platform: ios        (or android)
```

These are the R1 headers. A call without them passes while `min_app_build_<platform>` is `0` [P7-07], [P7-08], and gets 426 on money routes once the minimum is above the app's build [P7-71], [P7-73]. See section 8.

## 3. Endpoints

### 3.1 `GET /api/v1/wallet`

Auth: Bearer. Before activation, a Paystack wallet in public mode [P7-01]:

```json
{
  "success": true,
  "data": {
    "balance": "1000.00",
    "balance_cap": "300000.00",
    "currency": "NGN",
    "provider": "paystack",
    "card_funding_enabled": false,
    "frozen_until_bvn": true,
    "bank_transfers_enabled": false,
    "spend_locked": false,
    "spend_locked_reason": null
  },
  "error": null,
  "request_id": "7aaec1c68cd44f328f4aed99da80ef1f"
}
```

After the move [P7-31]:

```json
{
  "success": true,
  "data": {
    "balance": "1000.00",
    "balance_cap": "300000.00",
    "currency": "NGN",
    "provider": "anchor",
    "card_funding_enabled": false,
    "frozen_until_bvn": false,
    "bank_transfers_enabled": true,
    "spend_locked": false,
    "spend_locked_reason": null
  },
  "error": null,
  "request_id": "ba9bab5be97441e58ea5d0c7aec2f93b"
}
```

After a ₦100 bill [P7-34]:

```json
{
  "success": true,
  "data": {
    "balance": "900.00",
    "balance_cap": "500000.00",
    "currency": "NGN",
    "provider": "anchor",
    "card_funding_enabled": false,
    "frozen_until_bvn": false,
    "bank_transfers_enabled": true,
    "spend_locked": false,
    "spend_locked_reason": null
  },
  "error": null,
  "request_id": "75307cdbb1254c21af72f78a2daeea39"
}
```

| Field | Meaning for the FE |
|---|---|
| `provider` | `"paystack"` until the balance has moved, then `"anchor"`. Do not build UI on it; use the flags below. |
| `frozen_until_bvn` | `true` means show the frozen notice and send the user to activation (or to the BVN step for tier 1). Hide or disable every spend entry point. |
| `card_funding_enabled` | `false` means hide card top-up. Add money is by bank transfer to the account number. |
| `bank_transfers_enabled` | shows "Send to bank" (phase 6). |
| `spend_locked` / `spend_locked_reason` | a separate lock, see trap 4.2. Always `false` / `null` in this run. |
| `balance_cap` | **can change** after activation: `300000.00` in [P7-31], `500000.00` in [P7-34], same user, minutes apart. Always render it from the latest read. (Captured before 2026-12-09, when tier 1 capped at 300000.00; today tiers 0 and 1 cap at 200000.00, see `fe-integration-guide-ui-account-limits.md`.) |

### 3.2 `GET /api/v1/account/bank`

Before activation (no Anchor account exists yet) [P7-02]:

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "awaiting_bvn",
    "account_number": null,
    "account_name": null,
    "bank_name": null,
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": false,
    "activation_available": true,
    "receiving_enabled": false
  },
  "error": null,
  "request_id": "87afa1a64c704304b9f7edc24389501a"
}
```

Active, tier 2, BVN stored [P7-09]:

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "active",
    "account_number": "PLACEHOLDER_10_DIGITS",
    "account_name": "PLACEHOLDER_NAME",
    "bank_name": "PROVIDUS BANK",
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": false,
    "activation_available": false,
    "receiving_enabled": true
  },
  "error": null,
  "request_id": "15666b155e6640978bd4c957d6c0dc8a"
}
```

Active, tier 1 [P7-10]:

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "active",
    "account_number": "PLACEHOLDER_10_DIGITS",
    "account_name": "PLACEHOLDER_NAME",
    "bank_name": "PROVIDUS BANK",
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": true,
    "activation_available": false,
    "receiving_enabled": true
  },
  "error": null,
  "request_id": "9666807e0a8842598e9d301627a5e3a0"
}
```

Rejected by the bank, retry allowed [P7-19]:

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "kyc_rejected",
    "account_number": null,
    "account_name": null,
    "bank_name": null,
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": "We could not confirm your BVN details. Our team will review and contact you.",
    "bvn_step_available": false,
    "activation_available": true,
    "receiving_enabled": false
  },
  "error": null,
  "request_id": "86d7b83eb4c14efba1bd022f34ba10f9"
}
```

Rejected, retries spent (terminal) [P7-24]:

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "kyc_rejected",
    "account_number": null,
    "account_name": null,
    "bank_name": null,
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": "We could not confirm your BVN details. Our team will review and contact you.",
    "bvn_step_available": false,
    "activation_available": false,
    "receiving_enabled": false
  },
  "error": null,
  "request_id": "560cea5241d346f1a1f4f8b71db44d8d"
}
```

Active after activation and the move [P7-30]:

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "active",
    "account_number": "PLACEHOLDER_10_DIGITS",
    "account_name": "PLACEHOLDER_NAME",
    "bank_name": "PROVIDUS BANK",
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": false,
    "activation_available": false,
    "receiving_enabled": true
  },
  "error": null,
  "request_id": "599b1e05ea1c43328d3d8f71d3d706dd"
}
```

Statuses seen live: `awaiting_bvn`, `kyc_rejected`, `active`. The app's "Opening your account" state comes from the earlier phase 2 statuses (not captured in this run, because the sandbox answered within 2 s).

### 3.3 `POST /api/v1/account/bank/activate` (L5)

Auth: Bearer. No PIN token. Body: `{bvn, gender?, address?{line1, city, state, postal_code?}}`.

Request with the profile fields [P7-16] (the same body the app sent):

```json
{
  "bvn": "PLACEHOLDER_BVN",
  "gender": "male",
  "address": {
    "line1": "PLACEHOLDER_LINE1",
    "city": "Ikeja",
    "state": "Abia"
  }
}
```

Success is **200 with the account body**, the same shape as `GET /account/bank`. Note that `status` was still `"awaiting_bvn"` in the response [P7-16]:

```json
{
  "success": true,
  "data": {
    "enabled": true,
    "status": "awaiting_bvn",
    "account_number": null,
    "account_name": null,
    "bank_name": null,
    "bvn_phone_masked": null,
    "needs_phone_input": false,
    "message": null,
    "bvn_step_available": false,
    "activation_available": false,
    "receiving_enabled": false
  },
  "error": null,
  "request_id": "693d2637929d4d42a0c29287aada8bed"
}
```

**After a 200, poll `GET /account/bank`** (suggested: every 3 s for the first 30 s, then every 10 s up to 2 minutes, then on pull to refresh). On staging the account was `active` 2 s after the 200.

Errors, all captured live:

| Status | `code` | `message` | When | FE action |
|---|---|---|---|---|
| 422 | `VALIDATION_ERROR` | `Validation failed` | BVN not 11 digits [P7-11]; the value is not echoed | inline field error |
| 422 | `BVN_MISMATCH` | `This BVN does not match the one you verified with.` | not the BVN on file [P7-12]; counts toward a daily cap | show the message under the field |
| 422 | `PROFILE_INCOMPLETE` | `Some details are missing before we can open your account` | `details.fields` lists what to ask for [P7-13] | show exactly those fields, then resend everything |
| 409 | `ALREADY_ACTIVATED` | `Your account is already active.` | [P7-14] | refresh `GET /account/bank` |
| 409 | `BVN_STEP_REQUIRED` | `Verify your BVN first to open your account.` | tier 1 user [P7-15] | send to the normal BVN step |
| 409 | `ACTIVATION_NEEDS_SUPPORT` | `We could not open your account. Please contact support.` | bank rejections spent [P7-25] | show the message and a support entry; no retry button |

[P7-13] in full:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "PROFILE_INCOMPLETE",
    "message": "Some details are missing before we can open your account",
    "details": {
      "fields": [
        "gender",
        "address"
      ]
    }
  },
  "request_id": "23b090cddd1741a79a04cd5053f9902f"
}
```

Errors **NOT verified live**. The shapes below come from the code (`app/api/v1/endpoints/anchor_account.py`):

- 409 `BVN_IN_USE` "This BVN is already linked to another Timpbills account." This one comes from our own BVN index. The sandbox's own "BVN in use" took a different path: it released the BVN and returned `kyc_rejected` (section 5).
- 429 `ACTIVATION_ATTEMPTS_EXCEEDED` "Too many wrong attempts. Try again tomorrow." The daily wrong-BVN cap was not reached in this run.

## 4. Field traps

### 4.1 `activation_available` vs `bvn_step_available`

They are **different entry points**, and at most one is true:

| User | `activation_available` | `bvn_step_available` | Show |
|---|---|---|---|
| tier 2/3, BVN verified with us, no stored BVN [P7-02] | `true` | `false` | "Get my account" (L5 page) |
| tier 1 [P7-10] | `false` | `true` | the normal BVN step |
| active, BVN stored [P7-09] | `false` | `false` | nothing |
| `kyc_rejected`, retry allowed [P7-19] | `true` | `false` | the L5 page again (see 4.3) |
| `kyc_rejected`, terminal [P7-24] | `false` | `false` | the support message only |

### 4.2 `frozen_until_bvn` vs `spend_locked` / `spend_locked_reason`

- `frozen_until_bvn: true` means the Paystack wallet is waiting for its account. Spend returns 403 `BVN_REQUIRED` [P7-05].
- `spend_locked: true` with `spend_locked_reason: "migrating"` means the move is in progress. Spend returns 409 `BALANCE_MOVING`. **NOT verified live:** both flags were `false` / `null` in every capture, because the move finished in 2 s and the bank's rejections released the BVN at once (section 5). The message comes from code: "We are moving your balance to your new account. This usually takes a few minutes."
- `spend_locked_reason: "over_cap"` returns 423 `WALLET_SPEND_LOCKED` (phase 3 behaviour). **NOT verified live** in this run.
- **Rule:** check `frozen_until_bvn` first, then `spend_locked`. Never show both notices.

### 4.3 `kyc_rejected` with `activation_available: true` carries a "team will review" message

[P7-19] says "Our team will review and contact you." in `message`, while `activation_available` is still `true`. Show one of them, not both. The recommended choice: when `activation_available` is true, show the retry banner and hide `message`; when it is false, show `message` only. R1 currently shows both (follow-up b).

### 4.4 The activate 200 is not "active"

The 200 body can still read `awaiting_bvn` [P7-16]. Do not show success from the 200. Poll (section 3.3) until `active` or `kyc_rejected`. **R1 does not poll** after a rejection (follow-up a).

### 4.5 The migration row is hidden

The balance arrives through a `migration` transaction that `GET /transactions` does **not** return [P7-32], [P7-35]. The balance simply stays the same; history does not show a "credit". Bill rows paid after the move carry `meta.paid_from: "anchor"` [P7-35].

## 5. State machine (L5 activation and the move)

```
awaiting_bvn (activation_available true)
   | POST /activate 200
   v
opening  -- bank says BVN in use / cannot verify -->  kyc_rejected (activation_available true)
   |                                                      | each time: BVN released, wallet stays frozen,
   |                                                      | one re-entry counted
   |                                                      v after 3 re-entries
   |                                                  kyc_rejected (activation_available false)
   |                                                  -> 409 ACTIVATION_NEEDS_SUPPORT on activate
   v
active (receiving_enabled true)
   | auto-migration: wallet spend_locked "migrating" (409 BALANCE_MOVING), then
   v
wallet provider "anchor", frozen_until_bvn false, balance unchanged
```

Live timings on staging: activate 200 at 07:32:18Z, account `active` at 07:32:20Z, balance moved at 07:32:22Z. Emails `anchor_account_opened` and `anchor_account_moved` were sent.

## 6. Spend and fund errors in public mode

Card top-up, for every user [P7-04]:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "CARD_FUNDING_RETIRED",
    "message": "Card top up is no longer available. Add money by bank transfer.",
    "details": null
  },
  "request_id": "86438760b20447a4acab4496f297c880"
}
```

Spend from a frozen Paystack wallet (bills, gift cards, P2P lookup, send) [P7-05], [P7-06]:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "BVN_REQUIRED",
    "message": "Verify your BVN to use your balance. Your money is safe.",
    "details": null
  },
  "request_id": "40a39dd64b9c4b758372ed9dbe42263c"
}
```

`BALANCE_MOVING` (409) and `WALLET_SPEND_LOCKED` (423): see 4.2 (NOT verified live).

## 7. Late credits to the old Paystack DVA

A transfer into a user's old Paystack account number after the move is forwarded to their Anchor account through the Master account. In history the credit shows `processing` first, then `success`. **Treat `processing` as "on its way", not as a failure, and do not add it to the balance yet.**

**NOT verified live:** the DVA replay on staging was not approved in session, so this comes from the phase 7 plan (L11) and the code. Also not verified: the effect on senders of the real Paystack DVA deactivation (`deactivate_paystack_dvas.py`; dry run only [P7-62]).

## 8. 426 `APP_UPDATE_REQUIRED`

It can come from **any** money or account route (bills, gift cards, P2P, bank send, fund, activate), never from auth, profile, catalog, history or admin. It appears when `X-App-Version` is missing or below `min_app_build_<platform>`. Show the full-screen update page on any 426, wherever it comes from.

Verified live with `min_app_build_ios = 11` and no version headers, `POST /bills/airtime` [P7-71]:

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "APP_UPDATE_REQUIRED",
    "message": "Please update Timpbills to continue.",
    "details": null
  },
  "request_id": "af827bab67e74e77a60395ef6232fa20"
}
```

- Same body on `GET /account/bank` [P7-73], and with `X-App-Version: 1.2.7+10` [P7-72], [P7-77]. The R1 header `1.2.8+11` passes [P7-76].
- Not gated, verified live: `GET /wallet`, `/transactions`, `/auth/me` stay 200 [P7-70], [P7-74], [P7-75].
- The minimum is cached for up to 60 s on the server, so a change takes up to a minute to apply.
- **The 426 comes before the purchase:** no transaction row, no debit. **Never show it as a payment in doubt.** The store build 1.2.7+10 does exactly that ("We are confirming your payment ... do not pay again") and then blocks retries, because it predates this code (sim pass finding h). R1 and later must route every 426 to the update page.
- Old-build rendering on Android: NOT verified.

### Staff mode (`anchor_rollout = staff`)

Verified live for 43 s on staging [P7-80] to [P7-93]:

- Staff user: unchanged (account card, `bank_transfers_enabled: true`) [P7-86], [P7-87].
- Non-staff user who already has an active Anchor account: `GET /account/bank` returns `{"enabled": false}` [P7-81]; the wallet still says `provider: "anchor"` with `bank_transfers_enabled: false` [P7-80]; P2P lookup and `/transfers/banks` return 503 `PAYMENTS_UNAVAILABLE` "Payments are paused for a moment. No money left your account. Please try again shortly." [P7-90], [P7-91].
- A staff user looking up a non-staff user gets 404 `RECIPIENT_NOT_FOUND` [P7-89].
- FE: treat `{"enabled": false}` as "no account card", without a frozen notice, and show the 503 message as is. It is a temporary state.

## 9. UX the FE must surface

- **Frozen wallet:**
  - Show the balance with "Verify your BVN to use your balance. Your money is safe."
  - Remove "+ Fund" by card (R1 still shows it, follow-up c) and every spend entry point.
- **After submit:** show "Opening your account" and poll. Never a success screen from the 200.
- **Rejection with retry:** the retry banner only. **Terminal:** "We could not open your account. Please contact support." plus a support entry, and no retry.
- **The move:**
  - Balance unchanged, new account card with the Providus number and "Share account details".
  - No history row; do not show "money received".
- **`balance_cap` changes after activation:** do not cache it.
- **Payment method sheet after the move:** wallet only (no card), as R1 does.

## 10. Verification table

| Behaviour | Status |
|---|---|
| Wallet flags before and after the move (`provider`, `frozen_until_bvn`, `card_funding_enabled`, `bank_transfers_enabled`) | verified live [P7-01], [P7-31] |
| `activation_available` / `bvn_step_available` for each user type | verified live [P7-02], [P7-09], [P7-10], [P7-19], [P7-24] |
| Activate errors: VALIDATION_ERROR, BVN_MISMATCH, PROFILE_INCOMPLETE, ALREADY_ACTIVATED, BVN_STEP_REQUIRED, ACTIVATION_NEEDS_SUPPORT | verified live [P7-11] to [P7-15], [P7-25] |
| Activate 200 shape; `active` within 2 s; auto-migration; emails | verified live [P7-16], [P7-30], sim pass |
| Re-entry counting and the terminal state after 3 | verified live (sandbox "BVN in use") [P7-19] to [P7-25] |
| Hidden migration row; `paid_from: "anchor"` | verified live [P7-32], [P7-35] |
| Bill from the moved balance; failure refund through Anchor | verified live [P7-33], sim pass step 4 |
| 410 CARD_FUNDING_RETIRED; 403 BVN_REQUIRED on spend and P2P | verified live [P7-04] to [P7-06] |
| Migrate script idempotent after auto-migration | verified live [P7-63] |
| `balance_cap` changes after activation | verified live [P7-31], [P7-34] |
| 409 BALANCE_MOVING / `spend_locked_reason: "migrating"` | **NOT verified live** (window not observed) |
| 423 WALLET_SPEND_LOCKED | **NOT verified live** in this run |
| 409 BVN_IN_USE (our index), 429 ACTIVATION_ATTEMPTS_EXCEEDED | **NOT verified live** (from code) |
| 426 APP_UPDATE_REQUIRED body and gated/ungated routes | Verified live [P7-70] to [P7-78] |
| Old build 1.2.7+10 rendering of 426 on iOS | Seen on the simulator: shows "confirming your payment", not an update screen (finding h) |
| Old-build rendering on Android | **NOT verified** |
| Staff mode (`anchor_rollout = staff`), API | Verified live [P7-80] to [P7-93] |
| Staff mode in the R1 app | **NOT verified** (not rebuilt, to keep staff mode short) |
| Late DVA credit forwarded, `processing` then `success` | **NOT verified live** (replay not approved in session) |
| Real Paystack DVA deactivation and its effect on senders | **NOT verified live** (dry run only [P7-62]) |
| Notices script sends | **NOT verified live** (dry run only [P7-61]; no user filter) |
| Real Anchor Master funding by NIP; live migration volume | **NOT verified live** (production only) |
