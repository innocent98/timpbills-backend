"""Real VTPassClient — async HTTPX + tenacity retry.

VTPass quirks this client hides from the rest of the codebase:

 * Auth is a header pair: `api-key` always, plus `secret-key` for POSTs
   (purchases / queries) and `public-key` for GETs (catalog reads).
 * Response envelope is `{code, content, response_description, requestId,
   amount, transaction_date}`. Success is `code == "000"`; anything else
   is a failure. The delivery state lives in
   `content.transactions.status` — but sometimes `content.transactions`
   is missing on hard failures.
 * Amount in responses is sometimes a string, sometimes a number. We
   coerce to Decimal.
 * A 200 OK with a non-000 `code` is a permanent failure (invalid amount,
   unknown serviceID, etc.) — we translate to ProviderPermanentFailure.
   5xx / timeout / network is a ProviderTemporaryFailure so the reconcile
   worker can requery.
"""
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.core.config import settings
from app.core.logger import log
from app.integrations.vtpass.base import (
    BillProvider,
    ProviderConnectFailure,
    ProviderPermanentFailure,
    ProviderTemporaryFailure,
)
from app.integrations.vtpass.schemas import (
    BillDeliveryStatus,
    BillPurchaseResponse,
    CablePlanList,
    CablePlanVariation,
    DataPlanList,
    DataPlanVariation,
    IntlCountry,
    IntlOperator,
    IntlVariation,
    IntlVariationList,
    JambValidation,
    MeterValidation,
    ServiceCatalog,
    ServiceCatalogEntry,
    SmartcardValidation,
)
from app.services.delivered_items import normalize_meter_token

# VTPass response code buckets. Source:
# https://vtpass.com/documentation/response-codes/
#
# `_SUCCESS_CODES`  — terminal-success codes:
#   * 000 → "TRANSACTION PROCESSED" (then check nested `content.transactions.status`)
#   * 044 → "TRANSACTION RESOLVED" — only seen on requery responses
#
# `_PENDING_CODES`  — non-terminal: leave tx in processing, reconcile worker
#   will requery.
#   * 099 → "TRANSACTION IS PROCESSING"
#   * 089 → "REQUEST IS PROCESSING, PLEASE WAIT"
#
# `_REQUERY_RESULT_CODE` — code 001 ("TRANSACTION QUERY") is returned by the
#   /api/requery endpoint when the query itself succeeded. In this case the
#   *real* status lives in content.transactions.status: we route through the
#   existing delivered/failed/pending classification based on that nested field.
#   Treating it as unconditionally pending (the old behaviour) caused a
#   delivered requery to remain in processing indefinitely.
#
# `_REVERSAL_CODE` — VTPass already credited our merchant wallet back; we
# treat it as a failed delivery so BillService refunds the user. Logged
# distinctly so ops can tell "we failed at delivery" from "VTPass reversed
# upstream."
#
# Failing a purchase refunds the user, so a code only fails one when VTPass
# documents it as final. Everything else is pending and gets requeried, as the
# docs instruct: "Take any response that differs from the guidelines provided
# here as pending". That covers 083 SYSTEM ERROR, 014 REQUEST ID ALREADY EXIST,
# 019 LIKELY DUPLICATE TRANSACTION, unknown codes and a missing code.
# Sandbox bodies: docs/captures/vtpass-ambiguous-codes.
#
# `_FAILED_CODES` — final wherever they appear: the transaction itself failed
# (016), was reversed (040) or was not processed and not charged (091).
#
# `_PAY_REJECTION_CODES` — /api/pay refused this request, nothing was bought.
# Final on a pay response only. The same code from /api/requery is about the
# query (087, 027 and friends), says nothing about the bill, and must not
# refund every purchase in flight during a credentials or whitelist fault.
#
# `REQUERY_NOT_FOUND_CODE` — 015 INVALID REQUEST ID: VTPass has no record of
# this request_id. Also the answer while a request is still on its way, so it
# stays pending here and the reconcile worker decides how long to believe it.
_SUCCESS_CODES = {"000", "044"}
_PENDING_CODES = {"099", "089"}
_REQUERY_RESULT_CODE = "001"   # Requery success — read content.transactions.status
_REVERSAL_CODE = "040"
_FAILED_CODES = {"016", _REVERSAL_CODE, "091"}
_PAY_REJECTION_CODES = {
    "010", "011", "012", "013", "017", "018", "021", "022", "023", "024",
    "027", "028", "030", "031", "032", "034", "035", "085", "087",
}
REQUERY_NOT_FOUND_CODE = "015"
# Codes that mean VTPass knows the transaction and is working on it. Any other
# pending result is an answer we could not read.
IN_PROGRESS_CODES = _SUCCESS_CODES | _PENDING_CODES | {_REQUERY_RESULT_CODE}

# Back-compat aliases for tests / external readers that pre-date the
# multi-code refactor. Kept since they still describe the dominant case.
_SUCCESS_CODE = "000"
_PENDING_CODE = "099"


# Shared module-level httpx client. Reusing the connection pool keeps TLS
# sessions warm across calls — saves ~200–500ms per VTPass hit otherwise
# burned on the handshake. Safe across async tasks.
_HTTP_LIMITS = httpx.Limits(max_keepalive_connections=10, max_connections=20)
_shared_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _shared_client
    if _shared_client is None:
        _shared_client = httpx.AsyncClient(limits=_HTTP_LIMITS)
    return _shared_client


async def shutdown_http() -> None:
    """Drain the shared httpx client. Call from app lifespan shutdown."""
    global _shared_client
    if _shared_client is not None:
        await _shared_client.aclose()
        _shared_client = None


def _commission_from(tx: dict[str, Any]) -> tuple[Decimal | None, str | None]:
    """``(rate, rate_type)`` from ``commission_details``; ``(None, None)`` when
    absent or unreadable. Never raises: commission is bookkeeping, it must not
    be able to change the outcome of a purchase."""
    details = tx.get("commission_details")
    if not isinstance(details, dict):
        return None, None
    rate_type = str(details.get("rate_type") or "").lower()
    if rate_type not in {"percent", "flat"}:
        return None, None
    try:
        rate = Decimal(str(details.get("rate")))
    except (InvalidOperation, ValueError):
        return None, None
    if not rate.is_finite() or rate < 0:
        return None, None
    return rate, rate_type


def translate_response(
    body: dict[str, Any], *, request_id: str, requested: Decimal,
    pay_response: bool = False,
) -> BillPurchaseResponse:
    """Map a VTPass envelope (purchase response, requery response, or
    webhook body — all share the same shape) to our normalized
    BillPurchaseResponse. Used by both VTPassClient and the
    /webhooks/vtpass endpoint.

    Handles the four branches:
      code in {000,044,001} → read content.transactions.status:
                           delivered/failed/reversed/pending (000/044 with no
                           status stays delivered; delivered may be partial)
      code in {099,089}  → pending (reconcile worker will requery)
      code in _FAILED_CODES, or in _PAY_REJECTION_CODES when `pay_response`
                         → failed (BillService refunds)
      otherwise          → pending (reconcile worker will requery)

    Pass `pay_response=True` only for the body of an /api/pay call.
    """
    code = str(body.get("code", ""))
    description = str(body.get("response_description", ""))
    content = body.get("content") or {}
    tx = (content.get("transactions") or {}) if isinstance(content, dict) else {}
    tx_id = str(tx.get("transactionId") or tx.get("transaction_id") or "")

    # 000/044 and the 001 requery envelope all carry the real outcome in
    # content.transactions.status. The sandbox answers 000 with status
    # "pending" for simulated-pending numbers (docs/captures/vtpass-education
    # showmax_pending_*, waec_pending_*), so the outer code alone must never
    # mark a purchase delivered. For 000/044 an absent status stays delivered
    # (older responses omit it); for 001 an absent status is pending.
    if code in _SUCCESS_CODES or code == _REQUERY_RESULT_CODE:
        nested_status = str(tx.get("status") or "").lower()
        if code in _SUCCESS_CODES and not nested_status:
            nested_status = "delivered"
        if nested_status == "delivered":
            delivered_amt = _safe_decimal(
                tx.get("amount")
                or body.get("amount")
                or requested
            )
            rate, rate_type = _commission_from(tx)
            return BillPurchaseResponse(
                request_id=request_id, transaction_id=tx_id,
                status=BillDeliveryStatus.delivered, code=code,
                requested_amount_ngn=requested,
                delivered_amount_ngn=delivered_amt,
                description=description or "Requery: delivered",
                commission_rate=rate,
                commission_rate_type=rate_type,
                raw=body,
            )
        if nested_status in {"failed", "reversed"}:
            log.warning(
                "vtpass: code %s nested status=%s request_id=%s",
                code, nested_status, request_id,
            )
            return BillPurchaseResponse(
                request_id=request_id, transaction_id=tx_id,
                status=BillDeliveryStatus.failed, code=code,
                requested_amount_ngn=requested,
                delivered_amount_ngn=Decimal("0.00"),
                description=description or "Requery: failed",
                raw=body,
            )
        # Any other nested status (pending, initiated, processing) stays
        # pending; the reconcile worker will requery again.
        if nested_status not in {"", "pending", "initiated", "processing"}:
            log.warning(
                "vtpass: code %s unknown nested status=%s treated as pending request_id=%s",
                code, nested_status, request_id,
            )
        return BillPurchaseResponse(
            request_id=request_id, transaction_id=tx_id,
            status=BillDeliveryStatus.pending, code=code,
            requested_amount_ngn=requested,
            delivered_amount_ngn=Decimal("0.00"),
            description=description or "Requery: pending upstream confirmation",
            raw=body,
        )

    is_failure = code in _FAILED_CODES or (
        pay_response and code in _PAY_REJECTION_CODES
    )
    if not is_failure:
        if code not in _PENDING_CODES:
            log.warning(
                "vtpass: unconfirmed outcome treated as pending request_id=%s "
                "code=%s description=%s",
                request_id, code, description,
            )
        return BillPurchaseResponse(
            request_id=request_id, transaction_id=tx_id,
            status=BillDeliveryStatus.pending, code=code,
            requested_amount_ngn=requested,
            delivered_amount_ngn=Decimal("0.00"),
            description=description or "Pending upstream confirmation",
            raw=body,
        )
    # Reversal: VTPass already credited our merchant wallet — we still
    # bucket this as `failed` (so BillService refunds the user wallet),
    # but the log says REVERSAL not GENERIC FAIL so ops can triage.
    if code == _REVERSAL_CODE:
        log.warning(
            "vtpass: REVERSAL (upstream bounced) request_id=%s description=%s",
            request_id, description,
        )
    else:
        log.warning(
            "vtpass: purchase failed request_id=%s code=%s description=%s",
            request_id, code, description,
        )
    return BillPurchaseResponse(
        request_id=request_id, transaction_id=tx_id,
        status=BillDeliveryStatus.failed, code=code,
        requested_amount_ngn=requested,
        delivered_amount_ngn=Decimal("0.00"),
        description=description or "Transaction failed",
        raw=body,
    )


class VTPassClient(BillProvider):
    """Production client. Constructed only when VTPass credentials are set
    AND the env is not in the fake allowlist (factory.py enforces that)."""

    def __init__(self) -> None:
        if not settings.VTPASS_SECRET_KEY or not settings.VTPASS_API_KEY:
            raise RuntimeError(
                "VTPASS_SECRET_KEY + VTPASS_API_KEY must be set for real client"
            )
        self._api_key = settings.VTPASS_API_KEY
        self._secret = settings.VTPASS_SECRET_KEY
        self._public = settings.VTPASS_PUBLIC_KEY or ""
        self._base = settings.VTPASS_BASE_URL.rstrip("/")

    # ── Public API ──────────────────────────────────────────────────────

    async def purchase_airtime(
        self, *, request_id: str, service_id: str, phone: str, amount_ngn: Decimal
    ) -> BillPurchaseResponse:
        body = await self._post_pay({
            "request_id":  request_id,
            "serviceID":   service_id,
            "billersCode": phone,
            "amount":      int(amount_ngn),  # VTPass spec: numeric, not string
            # VTPass docs type phone as Number but examples preserve leading zeros
            # ("08011111111"); int() drops the leading zero. Keep as string.
            "phone":       phone,
        })
        return translate_response(
            body, request_id=request_id, requested=amount_ngn, pay_response=True,
        )

    async def purchase_data(
        self,
        *,
        request_id: str,
        service_id: str,
        phone: str,
        variation_code: str,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse:
        # Price is sourced + validated server-side in BillService.purchase_data
        # before this call. VTPass returns a permanent-failure code (011/012)
        # if variation_code is unknown, so no second catalog round-trip is
        # needed here.
        body = await self._post_pay({
            "request_id":    request_id,
            "serviceID":     service_id,
            "billersCode":   phone,
            "variation_code": variation_code,
            "phone":         phone,
        })
        return translate_response(
            body, request_id=request_id, requested=amount_ngn, pay_response=True,
        )

    async def list_data_plans(self, *, service_id: str) -> DataPlanList:
        body = await self._get("/api/service-variations", {"serviceID": service_id})
        content = body.get("content") or {}
        raw_vars = content.get("variations") or []
        variations: list[DataPlanVariation] = []
        for v in raw_vars:
            price = _safe_decimal(v.get("variation_amount", "0"))
            variations.append(DataPlanVariation(
                variation_code=str(v.get("variation_code", "")),
                name=str(v.get("name", "")),
                price_ngn=price,
                validity=v.get("validity") or None,
            ))
        return DataPlanList(service_id=service_id, variations=variations)

    # ── Electricity ────────────────────────────────────────────────────

    async def validate_meter(
        self,
        *,
        request_id: str,
        service_id: str,
        meter_number: str,
        meter_type: str,
    ) -> MeterValidation:
        """Look up a meter's registered customer name + address on the
        DisCo before letting the user top up. VTPass `merchant-verify`
        is an authenticated POST (secret-key header). A non-000 `code`
        means the meter is invalid on this DisCo — that's deterministic
        (the number either exists or doesn't), so we raise
        `ProviderPermanentFailure` rather than a temporary failure."""
        body = await self._post(
            "/api/merchant-verify",
            {
                "billersCode": meter_number,
                "serviceID":   service_id,
                "type":        meter_type,  # "prepaid" or "postpaid"
            },
            use_secret_key=True,
        )
        code = str(body.get("code", ""))
        if code != _SUCCESS_CODE:
            desc = str(body.get("response_description", "")) or "invalid meter"
            raise ProviderPermanentFailure(
                f"vtpass validate_meter {service_id}/{meter_number}: "
                f"code={code} {desc}"
            )
        content = body.get("content") or {}
        # VTPass echoes back the meter number under `Meter_Number` — but
        # we trust the user's input over the provider's echo so the
        # response round-trips cleanly even if VTPass normalizes (strips
        # leading zeros etc.).
        return MeterValidation(
            service_id=service_id,
            meter_number=meter_number,
            customer_name=str(content.get("Customer_Name", "")),
            address=str(content.get("Address", "")),
            meter_type=meter_type,
        )

    async def purchase_electricity(
        self,
        *,
        request_id: str,
        service_id: str,
        meter_number: str,
        meter_type: str,
        amount_ngn: Decimal,
        phone: str | None = None,
    ) -> BillPurchaseResponse:
        """Top up a prepaid meter or settle a postpaid bill.

        VTPass uses `variation_code` on /api/pay to carry the
        prepaid/postpaid classification for electricity (not a separate
        endpoint). `phone` is a REQUIRED field on VTPass's side — it
        drives their SMS notification which we disable but the field
        must still be present. BillService (B5) passes the authenticated
        user's phone; we fall back to an empty string here if it's None
        so the wire payload is always well-formed.
        """
        body = await self._post_pay({
            "request_id":     request_id,
            "serviceID":      service_id,
            "billersCode":    meter_number,
            "variation_code": meter_type,  # "prepaid" | "postpaid"
            "amount":         int(amount_ngn),  # VTPass spec: numeric, not string
            # VTPass docs type phone as Number but examples preserve leading zeros
            # ("08011111111"); int() drops the leading zero. Keep as string.
            "phone":          phone or "",
        })
        response = translate_response(
            body, request_id=request_id, requested=amount_ngn, pay_response=True,
        )
        # Surface token + kWh units to the caller's `raw` on success.
        # VTPass lands them under content.transactions.{token, units} on
        # prepaid purchases; absent on postpaid. BillService persists the
        # raw dict so the UI (and a later receipt regeneration) can pull
        # them back out without us growing the typed schema.
        if response.status == BillDeliveryStatus.delivered:
            content = body.get("content") or {}
            tx = content.get("transactions") or {}
            token = tx.get("token")
            units = tx.get("units")
            if token is not None or units is not None:
                merged_raw = dict(response.raw)
                if token is not None:
                    # VTPass sends "Token : <digits>"; keep the bare token.
                    merged_raw["token"] = normalize_meter_token(token)
                if units is not None:
                    merged_raw["units"] = units
                response = response.model_copy(update={"raw": merged_raw})
        return response

    # ── Cable TV ───────────────────────────────────────────────────────

    async def validate_smartcard(
        self,
        *,
        request_id: str,
        service_id: str,
        smartcard_number: str,
    ) -> SmartcardValidation:
        """Look up a cable smartcard's subscriber + current bouquet
        before charging. Unlike meter validation there's no prepaid/
        postpaid distinction for cable, so no `type` field on the wire.
        Non-000 code → permanent failure (the smartcard number is
        deterministically invalid on this provider)."""
        body = await self._post(
            "/api/merchant-verify",
            {
                "billersCode": smartcard_number,
                "serviceID":   service_id,
            },
            use_secret_key=True,
        )
        code = str(body.get("code", ""))
        if code != _SUCCESS_CODE:
            desc = str(body.get("response_description", "")) or "invalid smartcard"
            raise ProviderPermanentFailure(
                f"vtpass validate_smartcard {service_id}/{smartcard_number}: "
                f"code={code} {desc}"
            )
        content = body.get("content") or {}
        # Status is surfaced as a string — "active" / "Inactive" /
        # "suspended" etc. — we preserve it verbatim so BillService can
        # expose the raw label to the UI without us having to maintain
        # a normalization map. Lowercase for internal consumers.
        return SmartcardValidation(
            service_id=service_id,
            smartcard_number=smartcard_number,
            customer_name=str(content.get("Customer_Name", "")),
            current_plan_name=str(content.get("Current_Bouquet", "")),
            current_plan_code=str(content.get("Current_Bouquet_Code", "")),
            status=str(content.get("Status", "")).lower() or "unknown",
            renewal_amount_ngn=_safe_decimal(content.get("Renewal_Amount", "0")),
        )

    async def list_cable_plans(self, *, service_id: str) -> CablePlanList:
        """Fetch the bouquet catalogue for a cable provider. VTPass
        lists all variations under the base service_id — the `-change`
        suffix is only used at purchase time (switch vs renew), never
        at listing time."""
        body = await self._get(
            "/api/service-variations", {"serviceID": service_id}
        )
        content = body.get("content") or {}
        raw_vars = content.get("variations") or []
        variations: list[CablePlanVariation] = []
        for v in raw_vars:
            price = _safe_decimal(v.get("variation_amount", "0"))
            variations.append(CablePlanVariation(
                variation_code=str(v.get("variation_code", "")),
                name=str(v.get("name", "")),
                price_ngn=price,
                validity=v.get("validity") or None,
            ))
        return CablePlanList(service_id=service_id, variations=variations)

    async def purchase_cable(
        self,
        *,
        request_id: str,
        service_id: str,
        smartcard_number: str,
        variation_code: str,
        amount_ngn: Decimal,
        subscription_type: str,
        phone: str,
        quantity: int = 1,
    ) -> BillPurchaseResponse:
        """Renew or switch a cable subscription.

        Wire shape is provider-specific; per VTPass docs:

        * DSTV / GOtv (M-Net family — same docs shape):
          - https://vtpass.com/documentation/dstv-subscription-api/
          - https://vtpass.com/documentation/gotv-subscription-api/

          Renew: send ``subscription_type=renew`` + ``amount`` (mandatory);
          ``variation_code`` is **omitted** — VTPass derives the bouquet
          from the smartcard's current subscription.

          Change: send ``subscription_type=change`` + ``variation_code``
          (mandatory); ``amount`` is **omitted** — VTPass uses the price
          set for the bouquet, eliminating a stale-price drift window
          between catalog GET and pay POST.

          ``quantity`` (months viewing) is optional on both paths; we
          default to 1.

        * StarTimes (https://vtpass.com/documentation/startimes-subscription-api/)
          docs the call differently: there's **no** ``subscription_type``
          and **no** ``quantity`` field. Every purchase is a flat
          variation_code charge — the caller represents "renew" by
          re-paying the current variation_code. We omit both fields on
          the wire to stay strict to the documented contract; sending
          unknown fields risks a permanent failure or silent reject
          depending on VTPass's mood.

        Showmax (also MultiChoice) follows the DSTV/GOtv shape — it's
        not separately documented but the production behaviour matches.

        ``serviceID`` always stays as the bare provider slug (e.g.
        ``"dstv"``); the prior ``-change`` suffix convention was non-
        canonical and VTPass silently mishandled it.
        """
        # Phone must round-trip as a string preserving leading zeros
        # ("08011111111"); VTPass docs type it as Number but examples
        # keep the leading zero, so int() would corrupt it.
        if service_id == "startimes":
            payload: dict[str, Any] = {
                "request_id":     request_id,
                "serviceID":      service_id,
                "billersCode":    smartcard_number,
                "variation_code": variation_code,
                "amount":         int(amount_ngn),  # numeric per spec
                "phone":          phone,
            }
        else:
            payload = {
                "request_id":        request_id,
                "serviceID":         service_id,
                "billersCode":       smartcard_number,
                "phone":             phone,
                "subscription_type": subscription_type,
                "quantity":          quantity,
            }
            if subscription_type == "change":
                # Change carries variation_code; amount is omitted so
                # VTPass uses its own price for the bouquet (avoids
                # stale-price rejection if the catalog drifted between
                # our GET and POST).
                payload["variation_code"] = variation_code
            else:  # "renew" — and any future value falls through to renew shape
                # Renew carries amount (mandatory per DSTV/GOtv docs);
                # variation_code is omitted — VTPass renews the
                # smartcard's currently-active bouquet.
                payload["amount"] = int(amount_ngn)
        body = await self._post_pay(payload)
        return translate_response(
            body, request_id=request_id, requested=amount_ngn, pay_response=True,
        )

    # ── Showmax ────────────────────────────────────────────────────────

    async def list_service_plans(self, *, service_id: str) -> CablePlanList:
        """Plan catalogue for Showmax. VTPass can repeat a variation, so
        keep the first occurrence of each ``variation_code``."""
        body = await self._get(
            "/api/service-variations", {"serviceID": service_id}
        )
        content = body.get("content") or {}
        raw_vars = content.get("variations") or []
        seen: set[str] = set()
        variations: list[CablePlanVariation] = []
        for v in raw_vars:
            code = str(v.get("variation_code", ""))
            if not code or code in seen:
                continue
            seen.add(code)
            variations.append(CablePlanVariation(
                variation_code=code,
                name=str(v.get("name", "")),
                price_ngn=_safe_decimal(v.get("variation_amount", "0")),
                validity=v.get("validity") or None,
            ))
        return CablePlanList(service_id=service_id, variations=variations)

    async def purchase_showmax(
        self,
        *,
        request_id: str,
        phone: str,
        variation_code: str,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse:
        # No `amount`: VTPass prices the plan from variation_code, and the
        # price was checked against the user's expected_amount upstream.
        # Phone stays a string to keep its leading zero.
        body = await self._post_pay({
            "request_id":     request_id,
            "serviceID":      "showmax",
            "billersCode":    phone,
            "variation_code": variation_code,
            "phone":          phone,
        })
        return translate_response(
            body, request_id=request_id, requested=amount_ngn, pay_response=True,
        )

    # ── Education ──────────────────────────────────────────────────────

    async def validate_jamb_profile(
        self,
        *,
        request_id: str,
        profile_id: str,
        variation_code: str,
    ) -> JambValidation:
        """JAMB profile lookup. Like meter validation but ``type`` carries
        the variation code. VTPass can answer 000 with no name for a bad
        profile, so an empty ``Customer_Name`` is a permanent failure."""
        body = await self._post(
            "/api/merchant-verify",
            {
                "billersCode": profile_id,
                "serviceID":   "jamb",
                "type":        variation_code,
            },
            use_secret_key=True,
        )
        code = str(body.get("code", ""))
        content = body.get("content") or {}
        name = str(content.get("Customer_Name") or "").strip() if isinstance(content, dict) else ""
        if code != _SUCCESS_CODE or not name:
            desc = str(body.get("response_description", "")) or "invalid profile"
            raise ProviderPermanentFailure(
                f"vtpass validate_jamb_profile: code={code} {desc}"
            )
        return JambValidation(
            profile_id=profile_id,
            variation_code=variation_code,
            customer_name=name,
        )

    async def purchase_education(
        self,
        *,
        request_id: str,
        service_id: str,
        variation_code: str,
        quantity: int,
        phone: str,
        amount_ngn: Decimal,
        profile_id: str | None = None,
    ) -> BillPurchaseResponse:
        payload: dict[str, Any] = {
            "request_id":     request_id,
            "serviceID":      service_id,
            "variation_code": variation_code,
            "phone":          phone,
        }
        if service_id == "jamb":
            # Documented JAMB shape: profile as billersCode, amount sent.
            payload["billersCode"] = profile_id
            payload["amount"] = int(amount_ngn)
        else:
            # WAEC: the shape the sandbox capture was made with. VTPass
            # prices from variation_code x quantity.
            payload["quantity"] = quantity
        body = await self._post_pay(payload)
        return translate_response(
            body, request_id=request_id, requested=amount_ngn, pay_response=True,
        )

    async def list_services(self, *, identifier: str) -> ServiceCatalog:
        """Fetch the canonical service catalog for a category. VTPass
        owns the source-of-truth list; we proxy + cache it on top so
        we don't end up with drift like our prior `phed` / `yedc`
        hardcoded slugs (live API uses `portharcourt-electric` /
        `yola-electric`).

        `identifier` values per VTPass docs:
          * `airtime`           → MTN/Airtel/Glo/9mobile + foreign-airtime
          * `data`              → MTN/Airtel/Glo/9mobile data + Smile/Spectranet
          * `tv-subscription`   → DSTV/GOtv/Startimes (+ ShowMax)
          * `electricity-bill`  → all 12 NG DisCos
        """
        body = await self._get("/api/services", {"identifier": identifier})
        content = body.get("content") or []
        services = [
            ServiceCatalogEntry.model_validate(row) for row in content
        ]
        return ServiceCatalog(identifier=identifier, services=services)

    # ── International airtime catalog ───────────────────────────────────

    async def list_intl_countries(self) -> list[IntlCountry]:
        body = await self._get("/api/get-international-airtime-countries", {})
        content = body.get("content") or {}
        out: list[IntlCountry] = []
        for row in content.get("countries") or []:
            code = str(row.get("code") or "").strip()
            if not code:
                continue
            out.append(IntlCountry(
                code=code,
                name=str(row.get("name") or ""),
                currency=str(row.get("currency") or ""),
                dial_prefix=str(row.get("prefix") or ""),
                flag_url=str(row.get("flag") or ""),
            ))
        return out

    async def list_intl_operators(self, *, country_code: str) -> list[IntlOperator]:
        # Top-up is product type 1. Some countries only offer data bundles,
        # and asking for their operators would return the wrong thing.
        types = await self._get(
            "/api/get-international-airtime-product-types", {"code": country_code}
        )
        has_topup = any(
            str(t.get("product_type_id")) == "1" for t in types.get("content") or []
        )
        if not has_topup:
            return []
        body = await self._get(
            "/api/get-international-airtime-operators",
            {"code": country_code, "product_type_id": 1},
        )
        return [
            IntlOperator(
                operator_id=str(row["operator_id"]),
                name=str(row.get("name") or ""),
                image_url=str(row.get("operator_image") or ""),
            )
            for row in body.get("content") or []
            if row.get("operator_id") is not None
        ]

    async def list_intl_variations(self, *, operator_id: str) -> IntlVariationList:
        body = await self._get(
            "/api/service-variations",
            {"serviceID": "foreign-airtime", "operator_id": operator_id, "product_type_id": 1},
        )
        content = body.get("content") or {}
        seen: set[str] = set()
        variations: list[IntlVariation] = []
        for v in content.get("variations") or []:
            row = _intl_variation(v)
            if row is None or row.variation_code in seen:
                continue
            seen.add(row.variation_code)
            variations.append(row)
        currency = str(content.get("currency") or "")
        # A price with no denomination cannot be shown or quoted.
        return IntlVariationList(
            operator_id=operator_id,
            currency=currency,
            variations=variations if currency else [],
        )

    async def purchase_intl_airtime(
        self,
        *,
        request_id: str,
        recipient: str,
        customer_phone: str,
        email: str,
        country_code: str,
        operator_id: str,
        variation_code: str,
        foreign_amount: Decimal,
        amount_ngn: Decimal,
    ) -> BillPurchaseResponse:
        # `amount` is the foreign amount. The docs call it optional, but the
        # sandbox rejects a pay without it ("amount is empty"), fixed rows
        # included (docs/captures/vtpass-intl-airtime).
        body = await self._post_pay({
            "request_id":      request_id,
            "serviceID":       "foreign-airtime",
            "billersCode":     recipient,
            "variation_code":  variation_code,
            "operator_id":     operator_id,
            "country_code":    country_code,
            "product_type_id": 1,
            "phone":           customer_phone,
            "email":           email,
            "amount":          float(foreign_amount),
        })
        return translate_response(
            body, request_id=request_id, requested=amount_ngn, pay_response=True,
        )

    async def requery(self, *, request_id: str) -> BillPurchaseResponse:
        body = await self._post(
            "/api/requery",
            {"request_id": request_id},
            use_secret_key=True,
        )
        # Requery doesn't know the originally-requested amount — we surface
        # whatever VTPass reports. BillService knows the expected amount
        # from its own Transaction row.
        requested = _safe_decimal(body.get("amount", "0"))
        return translate_response(body, request_id=request_id, requested=requested)

    # ── Internals ──────────────────────────────────────────────────────

    # Resend only when the connection never opened. After a read timeout or a
    # 5xx the first attempt may have landed, and the same request_id then
    # answers 014 (or any rejection) while that attempt delivers.
    @retry(
        reraise=True,
        retry=retry_if_exception_type(ProviderConnectFailure),
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=1, min=1, max=4),
    )
    async def _post_pay(self, payload: dict[str, Any]) -> dict[str, Any]:
        r = await self._send("/api/pay", payload, use_secret_key=True, timeout=30.0)
        if 400 <= r.status_code < 500:
            # VTPass puts its codes on non-200s (083 on HTTP 500), and a 403 or
            # 429 from an edge in front of it says nothing about the purchase.
            # Refund only when the body is a code that proves it failed.
            try:
                body = r.json()
            except ValueError:
                body = None
            code = str(body.get("code", "")) if isinstance(body, dict) else ""
            if code in _FAILED_CODES | _PAY_REJECTION_CODES:
                return body
            raise ProviderTemporaryFailure(f"vtpass {r.status_code}")
        return self._handle_response(r)

    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        use_secret_key: bool,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        return self._handle_response(
            await self._send(path, payload, use_secret_key=use_secret_key, timeout=timeout)
        )

    async def _send(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        use_secret_key: bool,
        timeout: float,
    ) -> httpx.Response:
        headers = {
            "api-key": self._api_key,
            "secret-key" if use_secret_key else "public-key": (
                self._secret if use_secret_key else self._public
            ),
            "Content-Type": "application/json",
        }
        try:
            return await _http().post(
                f"{self._base}{path}",
                json=payload,
                headers=headers,
                timeout=timeout,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ProviderConnectFailure(f"vtpass connect error: {exc}") from exc
        except httpx.TransportError as exc:
            raise ProviderTemporaryFailure(f"vtpass network error: {exc}") from exc

    async def _get(
        self,
        path: str,
        params: dict[str, Any],
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        headers = {
            "api-key": self._api_key,
            "public-key": self._public,
        }
        try:
            r = await _http().get(
                f"{self._base}{path}",
                params=params,
                headers=headers,
                timeout=timeout,
            )
        except httpx.TransportError as exc:
            raise ProviderTemporaryFailure(f"vtpass network error: {exc}") from exc
        return self._handle_response(r)

    @staticmethod
    def _handle_response(r: httpx.Response) -> dict[str, Any]:
        if r.status_code >= 500:
            raise ProviderTemporaryFailure(
                f"vtpass {r.status_code}"
            )
        if r.status_code >= 400:
            raise ProviderPermanentFailure(
                f"vtpass {r.status_code}"
            )
        # A 200 we can't read proves nothing (the sandbox's "no response"
        # number answers with an empty body), so it must not refund.
        try:
            body = r.json()
        except ValueError as exc:
            raise ProviderTemporaryFailure(
                "vtpass returned a non-JSON body"
            ) from exc
        if not isinstance(body, dict):
            raise ProviderTemporaryFailure("vtpass returned a non-object body")
        return body

def _intl_variation(v: dict[str, Any]) -> IntlVariation | None:
    """Map a foreign-airtime variation, or None when it cannot be priced.
    The sandbox sends every row as fixed at 0.00 with no rate or charge, and
    selling a row at no price would give airtime away."""
    code = str(v.get("variation_code") or "")
    if not code:
        return None
    name = str(v.get("name") or "")
    if str(v.get("fixedPrice")) == "No":
        try:
            rate = Decimal(str(v.get("variation_rate") or 0))
        except InvalidOperation:
            return None
        low = _safe_decimal(v.get("variation_amount_min"))
        high = _safe_decimal(v.get("variation_amount_max"))
        if rate <= 0 or low <= 0 or high < low:
            return None
        return IntlVariation(
            variation_code=code, name=name, fixed=False,
            min_amount=low, max_amount=high, rate=rate,
        )
    foreign = _safe_decimal(v.get("variation_amount"))
    charged = _safe_decimal(v.get("charged_amount"))
    if foreign <= 0 or charged <= 0:
        return None
    return IntlVariation(
        variation_code=code, name=name, fixed=True,
        foreign_amount=foreign, charged_amount_ngn=charged,
    )


def _safe_decimal(v: Any) -> Decimal:
    """Coerce VTPass amount values (sometimes str, sometimes int/float) to
    a Decimal. On failure returns 0 rather than raising — the caller
    treats zero-delivery as a failed transaction, which is the safe
    interpretation of unparseable amounts."""
    if v is None:
        return Decimal("0.00")
    try:
        return Decimal(str(v)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return Decimal("0.00")
