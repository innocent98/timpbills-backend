"""No tipping off (AML plan Task 8; CBN Guidance Note 5.2).

Everything a customer can read must never mention AML, alerts, cases, STRs,
suspicion, investigation, laundering or a report to the NFIU. This scans:

* every email template file and the rendered Python email templates;
* every sentence in ``notification_service`` (push, in-app and email copy),
  docstrings and log lines excluded;
* the customer-facing refusal codes and messages (access state, the
  transaction gate, wallet spend locks), and every ``code``/``message``
  literal in the customer (non-admin) API endpoints.
"""

import ast
import re
from pathlib import Path

import pytest

FORBIDDEN = re.compile(
    r"\b(aml|alerts?|cases?|str|strs|suspicions?|investigations?|investigat\w*|laundering|"
    r"nfiu|report to the nfiu)\b",
    re.IGNORECASE,
)
ROOT = Path(__file__).resolve().parents[2]
_LOG_CALLS = {"debug", "info", "warning", "error", "exception", "critical", "log"}


def _sentences(path: Path) -> list[tuple[int, str]]:
    """String literals with a space (copy, not keys), minus docstrings and the
    arguments of logging calls."""
    tree = ast.parse(path.read_text())
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.add(id(body[0].value))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _LOG_CALLS
        ):
            for sub in ast.walk(node):
                skip.add(id(sub))
    return [
        (n.lineno, n.value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and " " in n.value.strip()
        and id(n) not in skip
    ]


def _customer_error_literals(path: Path) -> list[tuple[int, str]]:
    """Values of ``"code"`` and ``"message"`` keys in dict literals."""
    out = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=False):
                if (
                    isinstance(k, ast.Constant)
                    and k.value in ("code", "message")
                    and isinstance(v, ast.Constant)
                    and isinstance(v.value, str)
                ):
                    out.append((v.lineno, v.value))
    return out


def _hits(texts):
    return [(where, t) for where, t in texts if FORBIDDEN.search(t.replace("_", " "))]


def test_no_tipping_off_in_email_templates():
    files = sorted((ROOT / "app/integrations/email/templates/files").glob("*"))
    assert len(files) > 30  # the scan really reads the templates
    texts = [(f.name, f.read_text()) for f in files]

    from app.integrations.email.templates.email_otp import render_email_otp
    from app.integrations.email.templates.password_reset_otp import render_password_reset_otp

    for name, render in (("email_otp", render_email_otp), ("reset", render_password_reset_otp)):
        html, text = render(code="000000")
        texts += [(name, html), (name, text)]
    assert _hits(texts) == []


def test_no_tipping_off_in_notification_copy():
    from app.services.notification_service import ACCESS_COPY

    texts = [(f"ACCESS_COPY.{e.value}", " ".join(v)) for e, v in ACCESS_COPY.items()]
    texts += [
        (f"notification_service.py:{line}", t)
        for line, t in _sentences(ROOT / "app/services/notification_service.py")
    ]
    assert len(texts) > 50
    assert _hits(texts) == []


def test_no_tipping_off_in_customer_error_codes():
    from app.services import transaction_gate, user_access_errors

    texts = []
    for mod in (transaction_gate, user_access_errors):
        for name in dir(mod):
            if name.endswith(("_CODE", "_MESSAGE")) and isinstance(getattr(mod, name), str):
                texts.append((f"{mod.__name__}.{name}", getattr(mod, name)))
    for cls in (
        transaction_gate.TransferUnderReview,
        transaction_gate.TransferNotAllowed,
        transaction_gate.GateUnavailable,
        transaction_gate.StepUpRequired,
        transaction_gate.StepUpLockedRefusal,
    ):
        texts += [(cls.__name__, cls.code), (cls.__name__, cls.message)]

    endpoints = [
        p
        for p in sorted((ROOT / "app/api/v1/endpoints").glob("*.py"))
        if not p.name.startswith("admin")
    ]
    assert len(endpoints) > 10
    for p in endpoints:
        texts += [(f"{p.name}:{line}", t) for line, t in _customer_error_literals(p)]
    assert _hits(texts) == []


@pytest.mark.parametrize(
    "text",
    [
        "Your AML alert",
        "We opened a case",
        "An STR was filed",
        "under investigation",
        "money_laundering",
        "reported to the NFIU",
        "Suspicion noted",
    ],
)
def test_the_scan_catches_forbidden_words(text):
    assert FORBIDDEN.search(text.replace("_", " "))
