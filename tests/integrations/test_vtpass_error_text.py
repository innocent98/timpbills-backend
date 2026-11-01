"""VTPass error bodies must never reach exception text (it is persisted in
transaction_events.context and shown in the admin API)."""

import httpx
import pytest

from app.integrations.vtpass.base import ProviderPermanentFailure, ProviderTemporaryFailure
from app.integrations.vtpass.client import VTPassClient


@pytest.mark.parametrize(
    "status,body,exc",
    [
        (400, '{"Pin": "SECRET-PIN-123"}', ProviderPermanentFailure),
        (502, "SECRET-PIN-123", ProviderTemporaryFailure),
        (200, "SECRET-PIN-123 not json", ProviderTemporaryFailure),
    ],
)
def test_error_text_has_no_body(status, body, exc):
    with pytest.raises(exc) as ei:
        VTPassClient._handle_response(httpx.Response(status, text=body))
    assert "SECRET-PIN-123" not in str(ei.value)
    if status != 200:
        assert str(status) in str(ei.value)
