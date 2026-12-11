import pytest

from tests.business._factories import install_pii_keys


@pytest.fixture(autouse=True)
def _pii_keys(monkeypatch):
    install_pii_keys(monkeypatch)
