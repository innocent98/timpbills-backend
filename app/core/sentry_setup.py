"""Sentry SDK wiring.

No-op when SENTRY_DSN is unset — dev and tests pay no runtime cost and we
don't need to mock anything. When the DSN is present (staging / prod):

 * FastAPI + Celery integrations capture unhandled exceptions and task
   failures automatically.
 * before_send redacts PII fields (pin, password, bvn, nin, card, cvv,
   secret, authorization) from event data so they never reach Sentry.
 * trace sampling is opt-in; default 5% for cheap request telemetry.

Call `setup_sentry()` once at process start (web + worker).
"""
from __future__ import annotations

import json
import re
from typing import Any

from app.core.config import settings

# Field names (case-insensitive substrings) that must never reach Sentry.
# Matches both top-level keys and nested values inside request/response
# payloads, as well as header names.
_REDACT_SUBSTRINGS = (
    "password",
    "pin",            # matches `pin`, `pin_token`, `new_pin`
    "bvn",
    "nin",
    "card",           # matches `card_number`, `card_cvv`, `card_pan`
    "cvv",
    "secret",
    "token",          # matches auth bearer, refresh, etc.
    "authorization",
    "otp",
    "delivered_items",  # PINs / vouchers; a bare `value` key is too common to match
    "voucher",
    "purchased_code",
    "extras",
)

# Webhook bodies carry delivered secrets and VTPass-echoed contact details;
# their request data never goes to Sentry.
_NO_BODY_PATH_FRAGMENT = "/webhooks/"

_SENSITIVE_ALT = "|".join(re.escape(s) for s in _REDACT_SUBSTRINGS)
_SENSITIVE_KV = re.compile(
    r"""(["']?[\w-]*(?:""" + _SENSITIVE_ALT + r""")[\w-]*["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,;&}]+)""",
    re.IGNORECASE,
)


def _redact_text(text: str) -> str:
    return _SENSITIVE_KV.sub(r"\1[REDACTED]", text)



def _redact_mapping(obj: Any, text: bool = False) -> Any:
    """Redact by key name. ``text=True`` also scrubs ``key=value`` pairs
    inside free-text strings (log messages, breadcrumbs)."""
    if isinstance(obj, dict):
        return {
            k: ("[REDACTED]" if _is_sensitive(k) else _redact_mapping(v, text))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_mapping(v, text) for v in obj]
    if text and isinstance(obj, str):
        return _redact_text(obj)
    return obj


def _is_sensitive(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    return any(s in lowered for s in _REDACT_SUBSTRINGS)


def _redact_body(body: Any) -> Any:
    """Request bodies may arrive as a dict or as a raw JSON/form string."""
    if isinstance(body, str):
        try:
            return _redact_mapping(json.loads(body))
        except ValueError:
            return _redact_text(body)
    return _redact_mapping(body)


def _scrub_event(event: dict, _hint: dict) -> dict | None:
    """Shared by errors (before_send) and transactions
    (before_send_transaction, which before_send never sees)."""
    req = event.get("request")
    if isinstance(req, dict):
        url = str(req.get("url") or "")
        if _NO_BODY_PATH_FRAGMENT in url:
            req.pop("data", None)
            req.pop("json", None)
        for slot in ("headers", "cookies", "data", "json", "query_string"):
            if slot in req:
                req[slot] = (
                    _redact_body(req[slot])
                    if slot in ("data", "json", "query_string")
                    else _redact_mapping(req[slot])
                )
    # Extra / contexts can also carry payloads.
    for top in ("extra", "contexts", "tags"):
        v = event.get(top)
        if isinstance(v, dict):
            event[top] = _redact_mapping(v)
    # Breadcrumbs, log records and messages are free text plus data dicts.
    crumbs = event.get("breadcrumbs")
    if isinstance(crumbs, dict):
        crumbs = crumbs.get("values")
        holder = event["breadcrumbs"]
        if isinstance(crumbs, list):
            holder["values"] = [_redact_mapping(c, True) for c in crumbs]
    elif isinstance(crumbs, list):
        event["breadcrumbs"] = [_redact_mapping(c, True) for c in crumbs]
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        event["logentry"] = _redact_mapping(logentry, True)
    if isinstance(event.get("message"), str):
        event["message"] = _redact_text(event["message"])
    # Frame locals (also disabled at init; belt and braces).
    exc = event.get("exception")
    for value in (exc.get("values") or []) if isinstance(exc, dict) else []:
        if isinstance(value, dict):
            for frame in (value.get("stacktrace") or {}).get("frames") or []:
                if isinstance(frame, dict) and "vars" in frame:
                    frame["vars"] = "[REDACTED]"
    for span in event.get("spans") or []:
        if isinstance(span, dict) and isinstance(span.get("data"), dict):
            span["data"] = _redact_mapping(span["data"])
    return event


_before_send = _scrub_event
_before_send_transaction = _scrub_event


def sentry_options() -> dict:
    """Scrubbing-related init options, shared with the tests."""
    return {
        "send_default_pii": False,
        "include_local_variables": False,
        "before_send": _before_send,
        "before_send_transaction": _before_send_transaction,
    }


def setup_sentry() -> None:
    """Initialize the Sentry SDK if SENTRY_DSN is set. Idempotent."""
    dsn = settings.SENTRY_DSN
    if not dsn:
        return
    # Lazy-import so dev environments without sentry-sdk installed don't
    # crash on boot. (sentry-sdk IS in pyproject; this just keeps import
    # order tidy and makes the tests-without-DSN path fast.)
    import sentry_sdk
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.starlette import StarletteIntegration

    sentry_sdk.init(
        dsn=dsn,
        environment=settings.SENTRY_ENVIRONMENT or settings.ENVIRONMENT,
        release=f"{settings.PROJECT_NAME}@{settings.VERSION}",
        integrations=[
            StarletteIntegration(transaction_style="endpoint"),
            FastApiIntegration(transaction_style="endpoint"),
            CeleryIntegration(),
        ],
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        profiles_sample_rate=settings.SENTRY_PROFILES_SAMPLE_RATE,
        **sentry_options(),
    )
