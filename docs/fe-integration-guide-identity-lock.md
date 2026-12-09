# FE integration guide: BVN-locked profile fields (UI gap 19)

Backend PR: `feature/identity-lock` (to `develop`). Decision: Adebayo, 2026-12-09, "Lock it (A)": after BVN verification the profile name **is** the BVN legal name, with no separate preferred name.

Every body below was captured from the running app: local uvicorn, a scratch Postgres and Redis, and the fake Anchor client, by `scripts/capture_identity_lock.py`. Captures: `docs/captures/identity-lock/`. The BVN names are PLACEHOLDERS (`TEST SAMPLE USER`) set straight in the scratch DB with the columns a BVN pass writes; the Dojah round trip itself was not run (see section 5). This is not a staging capture.

Re-captured 2026-12-09 after AML #128 merged, on a database built by `alembic upgrade head`: `/auth/me` bodies now also carry `access_state` (`"active"` or `"restricted"`). That field belongs to the AML work and is documented in its own guide; it is unrelated to the identity lock.

## 1. The rule

| Field | Locked when |
|---|---|
| `full_name` | the user is BVN-verified (`kyc_level` 2 or above) |
| `gender` | BVN-verified **and** the BVN record gave a gender |
| `date_of_birth` | from tier 1 once set (unchanged; betting's 18+ check reads it) |
| `address` | never |
| `email`, `phone` | not editable here anyway (own flows) |

When the BVN passes, the backend copies the BVN legal name and gender into `full_name` and `gender`. From then on they stay in step.

**Do not hard-code this table in the app.** Read `identity.locked_fields`.

## 2. `identity` on `GET /api/v1/auth/me` and `PATCH /api/v1/auth/me`

A new top-level object; all other `/auth/me` fields are unchanged.

| key | meaning |
|---|---|
| `verified` | BVN-verified (tier 2 or above) |
| `source` | `"bvn"` when verified, else `null` |
| `legal_name` | the BVN name, title case. `null` before verification, **and also `null` for a verified user whose BVN identity was never stored** (verified outside the Anchor rollout); `full_name` is still locked then |
| `locked_fields` | field names to show read-only, in this order: `full_name`, `date_of_birth`, `gender` (each only when locked) |

Before BVN, tier 1, no date of birth (capture `01-me-before-bvn`, status 200):

```json
{
  "success": true,
  "data": {
    "user_id": "578b3068-1690-4d56-9a46-c514798cc871",
    "email": "user@example.com",
    "phone": "+2340000000000",
    "full_name": "Test User",
    "email_verified": true,
    "phone_verified": true,
    "pin_set": true,
    "kyc_level": 1,
    "date_of_birth": null,
    "gender": null,
    "address": null,
    "avatar_url": null,
    "biometric_available": true,
    "biometric_enabled": false,
    "biometric_device_id": null,
    "biometric_login_available": false,
    "access_state": "active",
    "identity": {
      "verified": false,
      "source": null,
      "legal_name": null,
      "locked_fields": []
    }
  },
  "error": null,
  "request_id": "305e9205c61640f1870d6491bb819315"
}
```

BVN-verified (capture `03-me-verified`, status 200):

```json
{
  "success": true,
  "data": {
    "user_id": "578b3068-1690-4d56-9a46-c514798cc871",
    "email": "user@example.com",
    "phone": "+2340000000000",
    "full_name": "Test Sample User",
    "email_verified": true,
    "phone_verified": true,
    "pin_set": true,
    "kyc_level": 2,
    "date_of_birth": "1990-01-01",
    "gender": "female",
    "address": null,
    "avatar_url": null,
    "biometric_available": true,
    "biometric_enabled": false,
    "biometric_device_id": null,
    "biometric_login_available": false,
    "access_state": "active",
    "identity": {
      "verified": true,
      "source": "bvn",
      "legal_name": "Test Sample User",
      "locked_fields": [
        "full_name",
        "date_of_birth",
        "gender"
      ]
    }
  },
  "error": null,
  "request_id": "1b5278f07a4b4ef4bc697be205a744a4"
}
```

Verified with no BVN identity stored (capture `10-me-verified-no-bvn-name`):

```json
{
  "success": true,
  "data": {
    "user_id": "578b3068-1690-4d56-9a46-c514798cc871",
    "email": "user@example.com",
    "phone": "+2340000000000",
    "full_name": "Test Sample User",
    "email_verified": true,
    "phone_verified": true,
    "pin_set": true,
    "kyc_level": 2,
    "date_of_birth": null,
    "gender": "female",
    "address": "12 Placeholder Street, Lagos",
    "avatar_url": null,
    "biometric_available": true,
    "biometric_enabled": false,
    "biometric_device_id": null,
    "biometric_login_available": false,
    "access_state": "active",
    "identity": {
      "verified": true,
      "source": "bvn",
      "legal_name": null,
      "locked_fields": [
        "full_name"
      ]
    }
  },
  "error": null,
  "request_id": "6d8ef4f1a47e4b87ace295ebc22af042"
}
```

**UX instructions:**
- Grey out every field in `locked_fields`, with a "Verified with BVN" note and a "Contact support to change" link. Show the BVN card when `verified` is true.
- Show `full_name` as the name. Use `legal_name` only for the BVN card, and hide that line when it is `null`.
- Do not send locked fields in the PATCH body. If the form sends everything, sending a locked field **with its current value** is accepted (capture `08-patch-same-name-ok`).

## 3. Edits to locked fields: 409, one code per field

The whole request is refused: nothing in it is saved, including unlocked fields sent alongside.

| Field | Status | `error.code` | `error.message` | Capture |
|---|---|---|---|---|
| `full_name` | 409 | `FULL_NAME_LOCKED` | `Your name comes from your BVN and cannot be changed. Contact support.` | `04-patch-name-locked` |
| `gender` | 409 | `GENDER_LOCKED` | `Your gender comes from your BVN and cannot be changed. Contact support.` | `05-patch-gender-locked` |
| `date_of_birth` | 409 | `DATE_OF_BIRTH_LOCKED` | `Your date of birth cannot be changed after verification. Contact support.` (unchanged) | `06-patch-dob-locked` |

When several locked fields change at once, the code is the first in the order `full_name`, `date_of_birth`, `gender`.

Name (capture `04-patch-name-locked`):

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "FULL_NAME_LOCKED",
    "message": "Your name comes from your BVN and cannot be changed. Contact support.",
    "details": null
  },
  "request_id": "3f858dc30947465b9446ab8b187938f2"
}
```

Gender (capture `05-patch-gender-locked`):

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "GENDER_LOCKED",
    "message": "Your gender comes from your BVN and cannot be changed. Contact support.",
    "details": null
  },
  "request_id": "42b96e02bd9642a185faf9a69b84acd4"
}
```

Address plus a locked name in one request: 409, and the address is **not** saved (capture `07-patch-mixed-refused`):

```json
{
  "success": false,
  "data": null,
  "error": {
    "code": "FULL_NAME_LOCKED",
    "message": "Your name comes from your BVN and cannot be changed. Contact support.",
    "details": null
  },
  "request_id": "efe76144c5604d5ba68dae4521100311"
}
```

Address alone stays editable; the PATCH response carries `identity` too (capture `09-patch-address-ok`, status 200):

```json
{
  "success": true,
  "data": {
    "user_id": "578b3068-1690-4d56-9a46-c514798cc871",
    "email": "user@example.com",
    "phone": "+2340000000000",
    "full_name": "Test Sample User",
    "email_verified": true,
    "phone_verified": true,
    "pin_set": true,
    "kyc_level": 2,
    "date_of_birth": "1990-01-01",
    "gender": "female",
    "address": "12 Placeholder Street, Lagos",
    "avatar_url": null,
    "biometric_available": true,
    "biometric_enabled": false,
    "biometric_device_id": null,
    "biometric_login_available": false,
    "access_state": "active",
    "identity": {
      "verified": true,
      "source": "bvn",
      "legal_name": "Test Sample User",
      "locked_fields": [
        "full_name",
        "date_of_birth",
        "gender"
      ]
    }
  },
  "error": null,
  "request_id": "3d1f0259771e4945a9ed06dd569c9969"
}
```

## 4. Existing users

Users verified before this change may have a typed `full_name` that differs from their BVN name. Nothing is migrated yet: their name is locked as it is today, and `legal_name` shows the BVN name. A clean-up is proposed to the lead; this guide will be updated if names change.

## 5. Verification

| Behaviour | Verified |
|---|---|
| `identity` before BVN, verified, verified without a stored BVN name | live (captures 01, 03, 10) |
| 409 per field: name, gender, DOB | live (captures 04, 05, 06) |
| Mixed request refused whole; same-value send accepted; address editable | live (07, 08, 09) |
| Name editable before BVN | live (capture 02) |
| A BVN pass copies the BVN name and gender into the profile | automated test `test_bvn_pass_sets_full_name_and_gender_from_the_bvn_record`, **NOT LIVE** (needs a real Dojah round trip; the captures set the same columns directly) |
| Gender editable when the BVN gave none | automated test `test_gender_locked_only_when_the_bvn_gave_one`, **NOT LIVE** |
| Staging | **NOT LIVE** until merged and deployed |
