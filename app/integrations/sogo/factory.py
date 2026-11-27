"""DI-free Sogo client selection, same env-allowlist rule as vtpass/factory.py."""

from app.core.config import settings
from app.integrations.sogo.client import SogoClient
from app.integrations.sogo.fake import FakeSogoClient

_fake_singleton: FakeSogoClient = FakeSogoClient()

_FAKE_ELIGIBLE_ENVS = frozenset({"dev", "development", "test", "testing", "local"})


class FakeSogoInEligibleEnvError(RuntimeError):
    """Raised when FORCE_FAKE_PROVIDERS=true is set in a non-dev env."""


def _is_fake_env() -> bool:
    env = getattr(settings, "ENVIRONMENT", "dev").lower()
    force_fake = bool(settings.FORCE_FAKE_PROVIDERS)
    if env not in _FAKE_ELIGIBLE_ENVS:
        if force_fake:
            raise FakeSogoInEligibleEnvError(
                f"FORCE_FAKE_PROVIDERS=true is not allowed in ENVIRONMENT={env!r}. "
                f"Sogo fake is only usable in {sorted(_FAKE_ELIGIBLE_ENVS)}."
            )
        return False
    if force_fake:
        return True
    return not settings.SOGO_SECRET_KEY


def select_sogo_client() -> SogoClient | FakeSogoClient:
    if _is_fake_env():
        return _fake_singleton
    return SogoClient()


def get_fake_sogo() -> FakeSogoClient:
    return _fake_singleton


def reset_fake_sogo() -> None:
    global _fake_singleton
    _fake_singleton = FakeSogoClient()
