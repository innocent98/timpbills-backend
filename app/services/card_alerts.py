"""Ops alerts for virtual cards: an ERROR log (Sentry) plus a best effort ops
email. Ids, enums and kobo only; never a body, a token or a card number."""

from __future__ import annotations

from app.core.logger import log


def card_alert(kind: str, detail: str, hint: str = "") -> None:
    log.error("ops_alert kind=%s detail=%s", kind, detail)
    try:
        from app.workers.tasks.ops_tasks import send_ops_email  # noqa: PLC0415

        send_ops_email.delay(
            subject=f"[Timpbills ops] Cards: {kind}",
            body=(
                "A virtual card needs attention.\n\n"
                f"kind: {kind}\n{detail}\n\n"
                f"{hint or 'Check the card in the admin console.'}"
            ),
        )
    except Exception as exc:  # noqa: BLE001 - an alert must never fail the caller
        log.warning("card ops email not queued: %s", type(exc).__name__)
