import pytest

from tests.api.conftest import admin_ctx, login_admin  # noqa: F401 (admin fixtures for B5)
from tests.business._factories import install_pii_keys


@pytest.fixture(autouse=True)
def _pii_keys(monkeypatch):
    install_pii_keys(monkeypatch)
