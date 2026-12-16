"""PaystackClient.deactivate_dedicated_account: DELETE path, 4xx fails fast.

The verb and path are an assumption (Paystack docs were not readable), so this
pins what the code does, not what Paystack does."""
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.integrations.paystack.client import PaystackClient
from app.integrations.paystack.errors import PaystackError


def _client(monkeypatch) -> PaystackClient:
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "sk_test_x")
    monkeypatch.setattr(settings, "PAYSTACK_BASE_URL", "https://paystack.test")
    return PaystackClient()


def _resp(status: int, body: dict) -> MagicMock:
    r = MagicMock(spec=httpx.Response)
    r.status_code = status
    r.json = MagicMock(return_value=body)
    return r


def _patched(response: MagicMock):
    calls: list[str] = []

    async def fake_delete(url, headers=None, **_kw):
        calls.append(url)
        return response

    inst = MagicMock()
    inst.delete = fake_delete
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=inst)
    cm.__aexit__ = AsyncMock(return_value=False)
    return patch("app.integrations.paystack.client.httpx.AsyncClient", return_value=cm), calls


async def test_deactivate_sends_delete_to_the_account_path(monkeypatch):
    patcher, calls = _patched(_resp(200, {"status": True, "message": "ok"}))
    with patcher:
        await _client(monkeypatch).deactivate_dedicated_account(dedicated_account_id="123")
    assert calls == ["https://paystack.test/dedicated_account/123"]


async def test_deactivate_rejection_is_a_paystack_error_not_retried(monkeypatch):
    patcher, calls = _patched(_resp(404, {"status": False, "message": "Account not found"}))
    with patcher, pytest.raises(PaystackError, match="Account not found"):
        await _client(monkeypatch).deactivate_dedicated_account(dedicated_account_id="123")
    assert len(calls) == 1
