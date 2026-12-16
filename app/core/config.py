import ipaddress
import json
import re
from decimal import Decimal
from typing import Any

from pydantic import EmailStr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings

# Environments where fake third-party providers may be selected (via
# FORCE_FAKE_PROVIDERS=true or a missing API key). Same set every provider
# factory enforces; anything else (staging / preview / production / a typo)
# must run against the real providers.
FAKE_ELIGIBLE_ENVS = frozenset({"dev", "development", "test", "testing", "local"})
# Where a staging-only sandbox BVN alias may load: an allow-list, so a
# production deploy named "prod", "live" or anything else is refused.
SANDBOX_ALIAS_ENVS = FAKE_ELIGIBLE_ENVS | {"staging"}
DOJAH_PROD_HOST = "https://api.dojah.io"
DOJAH_SANDBOX_HOST = "https://sandbox.dojah.io"


_BVN = re.compile(r"\d{11}")


def _parse_bvn_aliases(raw: str) -> dict[str, str]:
    """Parse `typed:returned[,typed:returned]`. Errors never echo the input."""
    aliases: dict[str, str] = {}
    for n, part in enumerate((p.strip() for p in raw.split(",")), start=1):
        if not part:
            continue
        typed, sep, returned = (s.strip() for s in part.partition(":"))
        if not sep or not _BVN.fullmatch(typed) or not _BVN.fullmatch(returned):
            raise ValueError(
                f"DOJAH_SANDBOX_BVN_ALIASES pair {n} must be two 11-digit BVNs "
                f"as typed:returned."
            )
        if typed == returned:
            raise ValueError(f"DOJAH_SANDBOX_BVN_ALIASES pair {n} maps a BVN to itself.")
        if typed in aliases:
            raise ValueError(f"DOJAH_SANDBOX_BVN_ALIASES pair {n} repeats a typed BVN.")
        aliases[typed] = returned
    return aliases


class Settings(BaseSettings):
    # Project Info
    PROJECT_NAME: str = "timpbills-backend"
    VERSION: str = "0.1.0"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = "development"

    # Server
    SERVER_HOST: str = "http://localhost"
    SERVER_PORT: int = 8000

    # Debug
    DEBUG: bool = False

    # Security
    SECRET_KEY: str
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7 days
    ALGORITHM: str = "HS256"
    # Refresh-rotation reuse interval: a just-rotated refresh token may be
    # replayed for this many seconds and gets the same new pair back (a
    # mobile client whose response was lost retries with the old token).
    # 0 disables the grace and restores strict replay -> revoke_all.
    REFRESH_REUSE_GRACE_SECONDS: int = 60
    # AML Task 6a: key for the bank counterparty hash in transaction_facts. Unset
    # means a key derived from SECRET_KEY. Set it once, before facts build up,
    # and never change it (a new key breaks the account history the rules use).
    AML_COUNTERPARTY_HASH_KEY: str | None = None

    # CORS origins for frontend + public deletion page.
    # In development, localhost suffices. In staging/production, the env var
    # must include the marketing site origins (e.g. https://timpbills.com,
    # https://staging.timpbills.com) so the public /delete-account page can
    # call the API cross-origin. See .env.staging / .env.production.
    BACKEND_CORS_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://localhost:8000",
    ]

    @field_validator("BACKEND_CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: str | list[str]) -> list[str] | str:
        if isinstance(v, str) and not v.startswith("["):
            return [i.strip() for i in v.split(",")]
        elif isinstance(v, (list, str)):
            return v
        raise ValueError(v)

    # Database
    DATABASE_URL: str
    DATABASE_POOL_SIZE: int = 5
    DATABASE_MAX_OVERFLOW: int = 10

    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"
    # Rate-limit counter storage. Unset means "use REDIS_URL" so every gunicorn
    # worker shares one set of counters; tests pin it to memory:// (see
    # tests/conftest.py) so counts never leak between tests or into Redis.
    RATELIMIT_STORAGE_URI: str | None = None

    # Email (optional)
    SMTP_TLS: bool = True
    SMTP_PORT: int = 587
    SMTP_HOST: str | None = None
    SMTP_USER: str | None = None
    SMTP_PASSWORD: str | None = None
    EMAILS_FROM_EMAIL: EmailStr | None = None
    EMAILS_FROM_NAME: str | None = None

    # Termii SMS
    TERMII_API_KEY: str | None = None
    TERMII_SENDER_ID: str | None = "N-Alert"
    # Secret that signs Termii delivery-report webhooks (X-Termii-Signature).
    # Unset => POST /webhooks/termii fails closed (500).
    TERMII_WEBHOOK_SECRET: str | None = None
    TERMII_BASE_URL: str = "https://api.ng.termii.com/api"

    # Paystack
    PAYSTACK_SECRET_KEY: str | None = None
    PAYSTACK_PUBLIC_KEY: str | None = None
    PAYSTACK_BASE_URL: str = "https://api.paystack.co"
    PAYSTACK_WEBHOOK_URL: str | None = None
    # URL Paystack redirects the user's browser to after a successful payment.
    # Doesn't need to resolve — the in-app WebView intercepts the URL change
    # and navigates to the FundingStatusPage. If None, Paystack falls back to
    # its own "/close" page which requires a manual tap.
    PAYSTACK_CALLBACK_URL: str = "https://timpbills.com/paystack/callback"

    # Minimum wallet-funding amount (naira). Enforced server-side in
    # POST /wallet/fund before any Paystack call. Guards against dust
    # top-ups whose Paystack fee (which Timpbills now absorbs) would
    # dwarf the credited amount.
    WALLET_MIN_FUND_NAIRA: int = 100

    # Retained-but-unused since card-fee absorption (2026-09-15): Timpbills
    # now absorbs the Paystack card fee, so _calculate_fee and these four
    # fields are no longer referenced. Kept (not deleted) to avoid any
    # env-mismatch risk in deployed .env files; Settings uses extra="ignore"
    # so their presence is harmless. Defaults match Paystack's published
    # local-card fee structure: amount * 1.5% + (N100 if amount >= N2,500),
    # capped at N2,000 total.
    PAYSTACK_CARD_FEE_PERCENT: float = 1.5
    PAYSTACK_CARD_FEE_FIXED_NAIRA: int = 100
    PAYSTACK_CARD_FEE_FIXED_THRESHOLD_NAIRA: int = 2500
    PAYSTACK_CARD_FEE_CAP_NAIRA: int = 2000

    # Paystack Dedicated Virtual Accounts (DVA). Timpbills absorbs the DVA
    # fee: the wallet is credited GROSS (the full transferred amount). The
    # fee figures here are for accounting/reporting only and are never
    # applied to a credit. Use "test-bank" in dev/test.
    PAYSTACK_DVA_PREFERRED_BANK: str = "wema-bank"
    PAYSTACK_DVA_FEE_PERCENT: float = 1.0
    PAYSTACK_DVA_FEE_CAP_NGN: int = 300

    # Reconcile abandon sweep (S3C-P-abandon): a payment that is still PENDING
    # this long after creation is treated as an abandoned checkout the user
    # never completed. The reconciler stops polling Paystack verify for it and
    # closes it out terminally (Payment->failed, Transaction->failed) instead
    # of re-verifying it every 2 minutes forever. Paystack itself expires a
    # checkout session well within a day, so 24h is a safe terminal horizon.
    PAYMENT_ABANDON_AFTER_HOURS: int = 24

    # Server-controlled availability for the newer VTPass services. Off by
    # default; the app reads GET /bills/services and the purchase and catalog
    # routes return 503 SERVICE_UNAVAILABLE while a flag is off.
    BILL_SHOWMAX_ENABLED: bool = False
    BILL_WAEC_ENABLED: bool = False
    BILL_JAMB_ENABLED: bool = False
    # Keep BILL_INTL_AIRTIME_ENABLED off until international airtime
    # purchase (plan Task 9) ships: only the catalog exists today, and
    # turning it on would advertise a service nobody can buy.
    BILL_INTL_AIRTIME_ENABLED: bool = False
    # Shown to the user and added to the Showmax plan price; VTPass charges
    # us a flat fee on these plans, so the plan price alone sells at a loss.
    BILL_SHOWMAX_SERVICE_FEE: Decimal = Decimal("100.00")

    # ── Gift cards (Sogo) ────────────────────────────────────────────────
    BILL_GIFT_CARDS_ENABLED: bool = False
    SOGO_BASE_URL: str = "https://sandbox.sogo.africa/v1"
    SOGO_SECRET_KEY: str | None = None
    # Optional separate key for bills (betting, ePIN); falls back to SOGO_SECRET_KEY.
    SOGO_BILLS_SECRET_KEY: str | None = None
    SOGO_WEBHOOK_SECRET: str | None = None
    # Percent added on top of Sogo's NGN price (0 = sell at cost).
    GIFT_CARD_MARKUP_PERCENT: Decimal = Decimal("0")
    # Comma-separated allow-lists; empty means no restriction.
    GIFT_CARD_ALLOWED_COUNTRIES: str = ""
    GIFT_CARD_ALLOWED_PRODUCT_IDS: str = ""
    GIFT_CARD_MAX_PER_TX_NGN: Decimal = Decimal("200000")
    GIFT_CARD_DAILY_LIMIT_NGN: Decimal = Decimal("300000")
    GIFT_CARD_DAILY_MAX_COUNT: int = 5
    GIFT_CARD_MIN_ACCOUNT_AGE_HOURS: int = 24
    GIFT_CARD_MAX_QUANTITY: int = 5

    # ── Betting funding (Sogo bills) ─────────────────────────────────────
    BILL_BETTING_ENABLED: bool = False
    # What the user pays on top of the amount. 0 keeps parity with the app
    # screen ("free"); Sogo pays us about 0% on betting.
    BETTING_FEE_NGN: Decimal = Decimal("0")
    BETTING_MIN_NGN: Decimal = Decimal("100")
    BETTING_MAX_PER_TX_NGN: Decimal = Decimal("50000")
    BETTING_DAILY_LIMIT_NGN: Decimal = Decimal("100000")
    BETTING_DAILY_MAX_COUNT: int = 10
    BETTING_MIN_ACCOUNT_AGE_HOURS: int = 24
    BETTING_MIN_AGE_YEARS: int = 18
    # Comma-separated operator slugs; empty means all that Sogo lists.
    BETTING_ALLOWED_PROVIDERS: str = ""
    # Order of the tiles on the screen (first six are the ones the app shows).
    BETTING_FEATURED_PROVIDERS: str = "bet9ja,sportybet,betking,1xbet,nairabet,betway"
    # Verified account marker lifetime and per-user verify rate.
    BETTING_VERIFY_TTL_SECONDS: int = 900

    # ── Recharge cards / ePIN (Sogo bills): airtime packs of 10 cards ────
    BILL_EPIN_ENABLED: bool = False
    EPIN_MAX_PER_TX_NGN: Decimal = Decimal("20000")
    EPIN_DAILY_LIMIT_NGN: Decimal = Decimal("50000")
    EPIN_DAILY_MAX_COUNT: int = 5
    EPIN_MIN_ACCOUNT_AGE_HOURS: int = 24
    EPIN_STOCK_TTL_SECONDS: int = 60

    # ── Earn: cashback, referral and task rewards (plan section 8) ───────
    # Kill switches. Off by default; turn on per environment through the env.
    # Off means nothing new accrues: earnings already in a pot stay there.
    CASHBACK_ENABLED: bool = False
    TASKS_ENABLED: bool = False
    # Monthly alarms (C3): cashback given above this share of the commission
    # earned, and referral plus milestone plus task money above the budget.
    EARN_CASHBACK_ALARM_SHARE: Decimal = Decimal("0.50")
    EARN_MARKETING_BUDGET_MONTHLY_NGN: Decimal = Decimal("500000")

    # ── Savings pockets (plan 2026-12-10): earmarks inside the Anchor wallet ──
    # Off until staging proves it. While off, the pocket routes answer 403
    # FEATURE_DISABLED. Limits (count, smallest deposit, smallest target) are
    # app settings, see ``app_setting_admin_service.EDITABLE_SETTINGS``.
    POCKETS_ENABLED: bool = False

    # ── Anchor BaaS + PII encryption ─────────────────────────────────────
    ANCHOR_BASE_URL: str = "https://api.sandbox.getanchor.co"
    ANCHOR_API_KEY: str | None = None
    ANCHOR_WEBHOOK_SECRET: str | None = None
    ANCHOR_ENABLED: bool = False
    # Business customers framework (plan 2026-12-10-business-customers, 4.8).
    # Hard stops above the app settings: on production the framework stays off
    # whatever ``business_enabled`` says until this is true, and the Anchor
    # business client is ``fake`` unless its mode is listed here (Adebayo's go
    # per environment).
    BUSINESS_PRODUCTION_ALLOWED: bool = False
    BUSINESS_ANCHOR_MODES_ALLOWED: str = "fake"
    # Shown on the account intro screen before the account exists (the row's own
    # bank_name replaces it once Anchor returns one). Set per environment: the
    # sandbox issues Providus accounts, live Anchor issues 9PSB. Unset means
    # null before the account exists (the app hides it).
    ANCHOR_PARTNER_BANK_NAME: str | None = None

    # NIP code of the bank that issues OUR Anchor accounts. A typed account at
    # this bank may be a Timpbills account: it routes free (P2P) and is never
    # sent over NIP. Differs per environment (sandbox issues Providus, live
    # Anchor issues 9PSB), so there is no code default: required wherever the
    # real Anchor client runs (see _require_own_bank_code), six digits if set.
    ANCHOR_OWN_BANK_CODE: str | None = None
    # Comma-separated source IPs allowed to POST /webhooks/anchor (checked
    # against the proxy-resolved client address, before the signature).
    # Default is Anchor's published webhook egress IP.
    ANCHOR_WEBHOOK_ALLOWED_IPS: str = "18.133.55.102"
    # Virtual cards (plan 2026-12-10-virtual-cards). The host the app fetches
    # card details from with a reveal token (decision C7; the docs show a
    # second host, ``apiv2``). Unset falls back to ANCHOR_BASE_URL.
    ANCHOR_CARDS_BASE_URL: str | None = None
    # Use the in-memory fake card client even where the real Anchor client
    # runs (staging proof before Anchor opens a card sandbox, question A2).
    # Refused in production at startup.
    ANCHOR_CARDS_FAKE: bool = False
    # This API's public origin, e.g. https://staging-api.timpbills.com (no
    # /api/v1). The fake card client points the app's card details call at
    # our own fake details route here; unset falls back to SERVER_HOST.
    API_PUBLIC_BASE_URL: str | None = None
    # Anchor's card product for this environment (``productName`` on create).
    # Given by Anchor when cards are enabled for us; unset means cards cannot
    # be created here (the service refuses, nothing is charged).
    ANCHOR_CARD_PRODUCT_NAME: str | None = None
    # GET /card-transfers/by-reference is not documented (Task C11 confirms
    # it). Until then a card transfer whose answer was lost and that the
    # lookup cannot find is NEVER failed as "absent": the money stays set
    # aside and ops is alerted (a broken lookup must not tell the user nothing
    # moved while Anchor moved it). Turn on only after the sandbox proof.
    ANCHOR_CARD_TRANSFER_LOOKUP_CONFIRMED: bool = False
    # Key ring for BVN/NIN encryption: "k1:<base64 32 bytes>,k2:<...>".
    PII_ENCRYPTION_KEYS: str | None = None
    PII_ACTIVE_KEY_ID: str = "k1"
    PII_BLIND_INDEX_KEY: str | None = None
    # Key ring for delivered items (PINs, vouchers, gift-card codes) at rest:
    # "k1:<base64 32 bytes>,k2:<...>". Separate from the PII ring on purpose.
    ITEM_ENCRYPTION_KEYS: str | None = None
    ITEM_ACTIVE_KEY_ID: str = "k1"
    # Timpbills QR (scan to pay) sealing key: 64 random bytes, base64url. Own
    # key so rotating SECRET_KEY never voids a printed code. Unset in dev/test
    # falls back to a key derived from SECRET_KEY; unset anywhere else makes
    # the QR routes answer 503 QR_UNAVAILABLE. Malformed refuses to boot.
    QR_SIGNING_KEY: str | None = None

    # Resend Email
    RESEND_API_KEY: str | None = None
    EMAIL_FROM_ADDRESS: str = "noreply@timpbills.com"
    EMAIL_FROM_NAME: str = "Timpbills"
    # Mailbox for ops alerts that need a human (transfer reports today). Unset
    # means no ops email: the ERROR log line that Sentry picks up remains.
    OPS_ALERT_EMAIL: str | None = None
    # Compliance mailbox for new transfer reports; OPS_ALERT_EMAIL when unset.
    COMPLIANCE_ALERT_EMAIL: str | None = None

    # Force fake providers (useful for local dev without real keys)
    FORCE_FAKE_PROVIDERS: bool = False

    # ── VTPass (bill payments: airtime, data, electricity, cable) ────────
    # Sandbox: https://sandbox-api.vtpass.com — Prod: https://api.vtpass.com
    # The three keys are obtained from the VTPass dashboard; the webhook
    # secret is a shared secret we choose and configure on both sides
    # (VTPass does not HMAC-sign webhook bodies).
    VTPASS_API_KEY: str | None = None
    VTPASS_PUBLIC_KEY: str | None = None
    VTPASS_SECRET_KEY: str | None = None
    # VTPass docs (verified 2026-04-24):
    #   sandbox → https://sandbox.vtpass.com  (POST /api/pay, /api/requery)
    #   live    → https://vtpass.com
    # The `sandbox-api.vtpass.com` hostname a prior draft used does not
    # resolve — every VTPass call hung or silently failed, parking bills
    # in `processing` with no operator signal. Override this per-env in
    # .env if you need staging to point elsewhere.
    VTPASS_BASE_URL: str = "https://sandbox.vtpass.com"
    VTPASS_WEBHOOK_SECRET: str | None = None

    # ── Dojah (KYC: BVN/NIN verification, widget + webhook) ──────────────
    # Sandbox and production both live at api.dojah.io — DOJAH_ENVIRONMENT
    # selects the mode server-side, it is not a hostname switch like VTPass.
    # DOJAH_API_KEY is the secret used for server-side verification-status
    # calls; DOJAH_APP_ID + DOJAH_PUBLIC_KEY are handed to the mobile client
    # (via GET /kyc/config) to initialize the Dojah widget. The two widget
    # IDs select the published BVN/NIN + selfie + liveness flows. The
    # webhook secret validates the x-dojah-signature HMAC-SHA256 header.
    # Real Dojah is the working path; FakeKycProvider (approves everything)
    # is dev/test-only. Outside FAKE_ELIGIBLE_ENVS, DOJAH_API_KEY is required
    # and settings load fails without it — see _refuse_fake_kyc_outside_dev.
    DOJAH_API_KEY: str | None = None
    DOJAH_APP_ID: str | None = None
    DOJAH_PUBLIC_KEY: str | None = None
    DOJAH_BVN_WIDGET_ID: str | None = None
    DOJAH_NIN_WIDGET_ID: str | None = None
    # N18 customer step-up (Night Shield, Large amount check): a separate Dojah
    # widget doing liveness + a selfie match to the user's BVN photo. Optional:
    # unset means every step-up fails closed (the payment does not go).
    DOJAH_STEP_UP_WIDGET_ID: str | None = None
    DOJAH_WEBHOOK_SECRET: str | None = None
    DOJAH_BASE_URL: str = "https://api.dojah.io"
    DOJAH_ENVIRONMENT: str = "sandbox"
    DOJAH_FACE_MATCH_THRESHOLD: int = 70
    # STAGING ONLY. Dojah's sandbox answers its test BVN with a fixed identity
    # whose own BVN is a different number, so the L1 BVN cross-check always
    # fails there. Comma-separated `typed:returned` pairs of 11-digit BVNs let
    # L1 accept that one pairing. Settings refuse to load it in production or
    # against a non-sandbox Dojah (_refuse_sandbox_bvn_alias_outside_sandbox),
    # and KycService re-checks both at use. A SecretStr so the digits never
    # appear in the settings repr, errors or logs.
    DOJAH_SANDBOX_BVN_ALIASES: SecretStr | None = None

    # ── Firebase Cloud Messaging (push notifications) ────────────────────
    # Either FCM_CREDENTIALS_PATH (service-account JSON file) OR
    # FCM_CREDENTIALS_JSON (inline base64/raw JSON) — one of them. When
    # both are unset the FakePushClient is used (tests + dev).
    FCM_CREDENTIALS_PATH: str | None = None
    FCM_CREDENTIALS_JSON: str | None = None
    FCM_PROJECT_ID: str = "timpbills"

    @field_validator("GIFT_CARD_MARKUP_PERCENT")
    @classmethod
    def _markup_percent_in_range(cls, v: Decimal) -> Decimal:
        # Negative would sell below cost on every card; >100 is a typo.
        if not (Decimal("0") <= v <= Decimal("100")):
            raise ValueError("GIFT_CARD_MARKUP_PERCENT must be between 0 and 100")
        return v

    @field_validator("FCM_CREDENTIALS_JSON", mode="before")
    @classmethod
    def validate_fcm_credentials_json(cls, v: Any) -> str | None:
        """Sprint 4 B25: fail fast on malformed FCM_CREDENTIALS_JSON.

        The FCM client lazy-loads `json.loads(self._credentials_json)`
        inside `_get_access_token()`, so a malformed value would
        surface only at first push send — caught by the outer try/except
        in NotificationService._maybe_push and silently swallowed, with
        every push failing indefinitely and no startup signal to ops.

        Parse + validate at settings-load time instead: empty/None
        stays untouched (fake-push fallback path), non-empty must be
        valid JSON and must at minimum carry a `client_email` and
        `private_key` — the two fields google-auth actually needs.
        We don't validate private-key shape (Google's library owns
        that), just the structural envelope.
        """
        if v is None or v == "":
            return None
        if not isinstance(v, str):
            raise ValueError(
                f"FCM_CREDENTIALS_JSON must be a string, got {type(v).__name__}"
            )
        try:
            parsed = json.loads(v)
        except json.JSONDecodeError as e:
            raise ValueError(
                f"FCM_CREDENTIALS_JSON must be valid JSON: {e}"
            )
        if not isinstance(parsed, dict):
            raise ValueError(
                "FCM_CREDENTIALS_JSON must decode to a JSON object "
                "(service-account key), not an array or scalar"
            )
        missing = [k for k in ("client_email", "private_key") if not parsed.get(k)]
        if missing:
            raise ValueError(
                f"FCM_CREDENTIALS_JSON missing required service-account "
                f"fields: {missing}"
            )
        return v

    # ── Electricity purchase caps (Sprint 4) ─────────────────────────────
    # Max single-transaction amount (naira) for electricity purchases.
    # Applied per-DisCo via ELECTRICITY_DISCO_CAPS overrides; falls back to
    # ELECTRICITY_DEFAULT_CAP when a DisCo has no explicit entry.
    ELECTRICITY_DEFAULT_CAP: Decimal = Decimal("200000")
    # Per-DisCo overrides as a JSON dict parsed from env, e.g.
    #   ELECTRICITY_DISCO_CAPS='{"jos-electric": 50000}'
    # Values are in naira. Empty dict means "no overrides".
    ELECTRICITY_DISCO_CAPS: dict[str, Decimal] = {}

    @field_validator("ELECTRICITY_DISCO_CAPS", mode="before")
    @classmethod
    def parse_electricity_disco_caps(cls, v: Any) -> dict[str, Decimal]:
        if v is None or v == "":
            return {}
        if isinstance(v, dict):
            return {k: Decimal(str(val)) for k, val in v.items()}
        if isinstance(v, str):
            try:
                parsed = json.loads(v)
            except json.JSONDecodeError as e:
                raise ValueError(f"ELECTRICITY_DISCO_CAPS must be valid JSON: {e}")
            if not isinstance(parsed, dict):
                raise ValueError("ELECTRICITY_DISCO_CAPS must decode to a JSON object")
            return {k: Decimal(str(val)) for k, val in parsed.items()}
        raise ValueError(f"ELECTRICITY_DISCO_CAPS must be a JSON object, got {type(v).__name__}")

    # ── Cloudinary (avatar uploads — Sprint 5c · Task 3.1) ───────────────
    # All three required for live uploads; if any is missing the
    # AvatarService skips configuration and any upload attempt raises
    # AvatarUploadError up to the route, which returns 502. Tests patch
    # cloudinary.uploader.upload directly so real creds are never needed.
    CLOUDINARY_CLOUD_NAME: str | None = None
    CLOUDINARY_API_KEY: str | None = None
    CLOUDINARY_API_SECRET: str | None = None

    # ── Phase A+B auth migration ─────────────────────────────────────────
    # Flags + tunables for the phone-only-auth + PIN-login rollout. See
    # docs/plans/phone-only-auth.md for the staged migration timeline.
    AUTH_STRICT_GATES: bool = False
    """When True, protected endpoints refuse for users missing any of the
    three auth gates (email_verified, is_phone_verified, pin_hash). Flip
    to True after ~80% mobile-version adoption of the migration build."""

    AUTH_PIN_LOGIN_ENABLED: bool = True
    """Master switch for /auth/pin-login. Disable to temporarily force
    all users back to phone+password login."""

    # Kill switch for /auth/biometric/* (Face ID / fingerprint unlock + pay).
    AUTH_BIOMETRIC_ENABLED: bool = True
    # Kill switch for passwordless biometric sign in. Needs AUTH_BIOMETRIC_ENABLED too.
    AUTH_BIOMETRIC_LOGIN_ENABLED: bool = False
    BIOMETRIC_LOGIN_INACTIVITY_DAYS: int = 30
    MARKETING_BASE_URL: str = "https://timpbills.com"

    TERMII_OTP_CHANNEL: str = "dnd"
    """Termii SMS channel for OTP delivery. ``dnd`` bypasses the NCC DND
    registry (essential for production OTP delivery on Nigerian carriers);
    ``generic`` is cheaper but blocked for DND-registered numbers."""

    OTP_RESEND_COOLDOWN_SECONDS: int = 60
    """Minimum seconds between successive OTP sends for the same
    (user, purpose) pair."""

    OTP_RESEND_DAILY_CAP: int = 10
    """Maximum OTPs per phone per day (covers all purposes combined).
    Defense against SMS-bombing of a single number."""

    OTP_EXPIRE_MINUTES: int = 30
    """How long an OTP stays valid. Coupled to the Termii-approved N-Alert
    SMS template text ("It expires in 30 minutes") — the DND route validates
    sends against the approved wording, so the real TTL and the message must
    agree. Changing this requires re-approving the template with Termii."""

    # Observability — Sentry (optional; no-op when DSN unset)
    SENTRY_DSN: str | None = None
    SENTRY_ENVIRONMENT: str | None = None  # defaults to ENVIRONMENT if unset
    SENTRY_TRACES_SAMPLE_RATE: float = 0.05
    SENTRY_PROFILES_SAMPLE_RATE: float = 0.0

    # --- Admin dashboard auth (opaque session cookie) ---
    # NOTE: there is intentionally no FIRST_SUPERUSER_* setting. Admin users
    # are created out-of-band via `scripts/create_admin.py` (writes the
    # admin_users table directly). The old cookiecutter-template superuser
    # seeding was removed; keeping a required EmailStr here only ever broke
    # startup in contexts that don't need an admin (e.g. the live-API E2E
    # suite). Any leftover FIRST_SUPERUSER_* in a .env is ignored (extra="ignore").
    ADMIN_SESSION_TTL_SECONDS: int = 8 * 3600
    ADMIN_SESSION_COOKIE_NAME: str = "admin_session"
    ADMIN_CSRF_COOKIE_NAME: str = "admin_csrf"
    ADMIN_COOKIE_SECURE: bool = True
    ADMIN_COOKIE_DOMAIN: str | None = None  # set to ".timpbills.com" in staging/prod
    # Session limits (AML plan 4.8): idle, absolute lifetime, concurrent sessions.
    ADMIN_SESSION_IDLE_SECONDS: int = 30 * 60
    ADMIN_SESSION_ABSOLUTE_SECONDS: int = 12 * 3600
    ADMIN_MAX_SESSIONS: int = 3
    # Two-factor sign-in. Always enforced outside dev/test: see
    # ``admin_mfa_enforced`` in app/services/admin_totp_service.py. This flag can
    # only RELAX it when ENVIRONMENT is test/testing (the unit-test suite).
    ADMIN_MFA_REQUIRED: bool = True
    ADMIN_MFA_LOCKOUT_ATTEMPTS: int = 5
    ADMIN_MFA_LOCKOUT_SECONDS: int = 15 * 60
    ADMIN_MFA_CHALLENGE_SECONDS: int = 5 * 60
    ADMIN_MFA_ENROL_SECONDS: int = 15 * 60
    ADMIN_PASSWORD_LOCKOUT_ATTEMPTS: int = 5
    ADMIN_PASSWORD_LOCKOUT_SECONDS: int = 15 * 60
    ADMIN_MFA_ISSUER: str = "Timpbills Admin"

    @model_validator(mode="after")
    def _require_item_keys_outside_dev(self) -> "Settings":
        """Delivered items (PINs, vouchers, gift-card codes) are encrypted at
        rest. Outside dev/test a missing or malformed key ring refuses to boot,
        so a purchase is never taken and its code then stored in the clear.
        Names only: never echoes key material."""
        if self.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS:
            return self
        from app.core.item_keyring import ItemCryptoNotConfigured, parse_ring  # noqa: PLC0415

        raw = (self.ITEM_ENCRYPTION_KEYS or "").strip()
        if not raw:
            raise ValueError(
                f"ITEM_ENCRYPTION_KEYS required outside ENVIRONMENT in "
                f"{sorted(FAKE_ELIGIBLE_ENVS)}. Refusing to start: delivered "
                f"codes could not be encrypted at rest."
            )
        try:
            ring = parse_ring(raw)
        except ItemCryptoNotConfigured as exc:
            raise ValueError(f"ITEM_ENCRYPTION_KEYS invalid: {exc}") from None
        if self.ITEM_ACTIVE_KEY_ID not in ring:
            raise ValueError("ITEM_ACTIVE_KEY_ID is not in ITEM_ENCRYPTION_KEYS")
        return self

    @model_validator(mode="after")
    def _check_qr_signing_key(self) -> "Settings":
        """A set QR_SIGNING_KEY must be 64 bytes of base64url. Never echoes it."""
        raw = (self.QR_SIGNING_KEY or "").strip()
        if not raw:
            self.QR_SIGNING_KEY = None
            return self
        import base64  # noqa: PLC0415
        import binascii  # noqa: PLC0415

        try:
            key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        except (binascii.Error, ValueError):
            key = b""
        if len(key) != 64:
            raise ValueError("QR_SIGNING_KEY must be 64 random bytes, base64url encoded.")
        self.QR_SIGNING_KEY = raw
        return self

    @model_validator(mode="after")
    def _require_own_bank_code(self) -> "Settings":
        """Money routing depends on knowing which bank our own accounts live
        at (free P2P route, and the guard that stops a NIP send to one of our
        own accounts). Wherever the real Anchor client would run a missing
        code refuses to boot; a malformed one refuses everywhere."""
        raw = (self.ANCHOR_OWN_BANK_CODE or "").strip()
        if raw and not re.fullmatch(r"[0-9]{6}", raw):
            raise ValueError("ANCHOR_OWN_BANK_CODE must be a six digit NIP bank code.")
        fake_anchor = self.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS and (
            self.FORCE_FAKE_PROVIDERS or not self.ANCHOR_API_KEY
        )
        if not raw and not fake_anchor:
            raise ValueError(
                "ANCHOR_OWN_BANK_CODE required wherever the real Anchor client "
                "runs (any ENVIRONMENT outside dev/test, or a dev env with "
                "ANCHOR_API_KEY set). Refusing to start: transfers to Timpbills "
                "accounts could leave over NIP."
            )
        self.ANCHOR_OWN_BANK_CODE = raw or None
        return self

    @model_validator(mode="after")
    def _refuse_fake_cards_outside_staging(self) -> "Settings":
        """The fake card client moves no real money. Allow-listed like the
        sandbox BVN alias: dev, test and staging only, so a production deploy
        under any name refuses to start with it on."""
        env = self.ENVIRONMENT.strip().lower()
        if self.ANCHOR_CARDS_FAKE and env not in SANDBOX_ALIAS_ENVS:
            raise ValueError(
                f"ANCHOR_CARDS_FAKE=true is not allowed in ENVIRONMENT={env!r}; "
                f"the fake card client is only usable in {sorted(SANDBOX_ALIAS_ENVS)}."
            )
        return self

    @model_validator(mode="after")
    def _refuse_fake_kyc_outside_dev(self) -> "Settings":
        """Fail fast at boot if the approve-everything KYC fake could be
        selected outside dev/test. Mirrors the runtime gate in
        app/integrations/dojah/factory.py so a bad deploy never serves
        traffic (or runs a Celery task) with KYC silently bypassed."""
        env = self.ENVIRONMENT.strip().lower()
        if env in FAKE_ELIGIBLE_ENVS:
            return self
        if self.FORCE_FAKE_PROVIDERS:
            raise ValueError(
                f"FORCE_FAKE_PROVIDERS=true is not allowed in ENVIRONMENT={env!r}; "
                f"fake providers are only usable in {sorted(FAKE_ELIGIBLE_ENVS)}."
            )
        if not self.DOJAH_API_KEY:
            raise ValueError(
                f"DOJAH_API_KEY is required in ENVIRONMENT={env!r}. Refusing to "
                f"start: without it KYC would fall back to a fake that approves "
                f"every BVN/NIN verification."
            )
        return self

    @model_validator(mode="after")
    def _require_sms_and_email_keys_outside_dev(self) -> "Settings":
        """Outside dev/test the OTP and notification channels must be real. The
        SMS and email factories already refuse the fake at call time; this
        refuses at boot so a deploy without the keys never serves traffic with
        sign-up and password-reset codes silently undeliverable. Names only:
        never echoes a configured value."""
        if self.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS:
            return self
        missing = [
            name
            for name in ("TERMII_API_KEY", "RESEND_API_KEY")
            if not (getattr(self, name) or "").strip()
        ]
        if missing:
            raise ValueError(
                f"{' and '.join(missing)} required outside "
                f"ENVIRONMENT in {sorted(FAKE_ELIGIBLE_ENVS)}. Refusing to start: "
                f"OTP and reset codes could not be delivered."
            )
        return self

    @model_validator(mode="after")
    def _refuse_sandbox_bvn_alias_outside_sandbox(self) -> "Settings":
        """Refuse to start with a sandbox BVN alias anywhere it could weaken a
        real identity check. Messages never include the configured value."""
        raw = self.DOJAH_SANDBOX_BVN_ALIASES
        if raw is None or not raw.get_secret_value().strip():
            return self
        if self.ENVIRONMENT.strip().lower() not in SANDBOX_ALIAS_ENVS:
            raise ValueError(
                "DOJAH_SANDBOX_BVN_ALIASES is only allowed in ENVIRONMENT "
                f"{sorted(SANDBOX_ALIAS_ENVS)}."
            )
        if self.dojah_base_url() != DOJAH_SANDBOX_HOST:
            raise ValueError(
                "DOJAH_SANDBOX_BVN_ALIASES is only allowed when Dojah calls go to "
                "the sandbox host (DOJAH_ENVIRONMENT='sandbox', default DOJAH_BASE_URL)."
            )
        _parse_bvn_aliases(raw.get_secret_value())
        return self

    @model_validator(mode="after")
    def _refuse_empty_anchor_webhook_allow_list_in_production(self) -> "Settings":
        """An empty allow-list rejects every Anchor delivery (fail closed), so
        outside dev/test it is a misconfiguration: refuse to start."""
        if self.ENVIRONMENT.strip().lower() in FAKE_ELIGIBLE_ENVS:
            return self
        if not self.anchor_webhook_allowed_ips():
            raise ValueError(
                "ANCHOR_WEBHOOK_ALLOWED_IPS must list at least one IP outside "
                f"ENVIRONMENT in {sorted(FAKE_ELIGIBLE_ENVS)}."
            )
        return self

    def anchor_webhook_allowed_ips(self) -> frozenset[str]:
        """Normalised allowed source IPs; entries that are not IPs are dropped."""
        out: set[str] = set()
        for part in self.ANCHOR_WEBHOOK_ALLOWED_IPS.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                out.add(str(ipaddress.ip_address(part)))
            except ValueError:
                continue
        return frozenset(out)

    def dojah_base_url(self) -> str:
        """The Dojah host every server-side call goes to. Sandbox keys
        (``test_sk_...``) only work on the sandbox host and production keys on
        the production host, so DOJAH_ENVIRONMENT picks it; a DOJAH_BASE_URL
        other than the production default (a proxy, a pinned test host) still
        overrides. Shared by the Dojah client and the sandbox alias gate."""
        configured = (self.DOJAH_BASE_URL or "").rstrip("/")
        if configured and configured != DOJAH_PROD_HOST:
            return configured
        env = (self.DOJAH_ENVIRONMENT or "sandbox").lower()
        return DOJAH_SANDBOX_HOST if env == "sandbox" else DOJAH_PROD_HOST

    def dojah_sandbox_bvn_aliases(self) -> dict[str, str]:
        """typed BVN -> BVN Dojah's sandbox returns for it. Empty unless the
        alias is set AND this is a non-production, sandbox-Dojah deployment
        (re-checked here as defence in depth against a mutated settings)."""
        raw = self.DOJAH_SANDBOX_BVN_ALIASES
        if (
            raw is None
            or self.ENVIRONMENT.strip().lower() not in SANDBOX_ALIAS_ENVS
            or self.dojah_base_url() != DOJAH_SANDBOX_HOST
        ):
            return {}
        return _parse_bvn_aliases(raw.get_secret_value())

    def betting_allowed_providers(self) -> set[str]:
        return {p.strip().lower() for p in self.BETTING_ALLOWED_PROVIDERS.split(",") if p.strip()}

    def betting_featured_providers(self) -> list[str]:
        return [p.strip().lower() for p in self.BETTING_FEATURED_PROVIDERS.split(",") if p.strip()]

    def gift_card_allowed_countries(self) -> set[str]:
        return {
            p.strip().upper()
            for p in self.GIFT_CARD_ALLOWED_COUNTRIES.split(",")
            if p.strip()
        }

    def gift_card_allowed_product_ids(self) -> set[int]:
        return {
            int(p.strip())
            for p in self.GIFT_CARD_ALLOWED_PRODUCT_IDS.split(",")
            if p.strip()
        }

    @property
    def docs_enabled(self) -> bool:
        """Whether the interactive API docs (Swagger UI, ReDoc) and the
        OpenAPI schema are served. Disabled on the deployed staging and
        production servers so the API surface is not exposed publicly;
        enabled everywhere else (local development, tests)."""
        return self.ENVIRONMENT.strip().lower() not in {"staging", "production"}

    class Config:
        case_sensitive = True
        env_file = ".env"
        extra = "ignore"  # tolerate extra env vars so .env can document unused ones
        # A settings error must never print env values (secrets, the sandbox
        # BVN aliases): show field names and messages only.
        hide_input_in_errors = True


settings = Settings()
