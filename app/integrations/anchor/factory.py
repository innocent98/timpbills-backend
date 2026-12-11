"""DI-free Anchor client selection, same env-allowlist rule as sogo/factory.py."""

from app.core.config import settings
from app.integrations.anchor.cards import AnchorCardClient
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.fake import FakeAnchorClient

_fake_singleton: FakeAnchorClient = FakeAnchorClient()

_FAKE_ELIGIBLE_ENVS = frozenset({"dev", "development", "test", "testing", "local"})


class FakeAnchorInEligibleEnvError(RuntimeError):
    """Raised when FORCE_FAKE_PROVIDERS=true is set in a non-dev env."""


def _is_fake_env() -> bool:
    env = getattr(settings, "ENVIRONMENT", "dev").lower()
    force_fake = bool(settings.FORCE_FAKE_PROVIDERS)
    if env not in _FAKE_ELIGIBLE_ENVS:
        if force_fake:
            raise FakeAnchorInEligibleEnvError(
                f"FORCE_FAKE_PROVIDERS=true is not allowed in ENVIRONMENT={env!r}. "
                f"Anchor fake is only usable in {sorted(_FAKE_ELIGIBLE_ENVS)}."
            )
        return False
    if force_fake:
        return True
    return not settings.ANCHOR_API_KEY


def select_anchor_client() -> AnchorClient | FakeAnchorClient:
    if _is_fake_env():
        return _fake_singleton
    return AnchorClient()


def select_anchor_card_client() -> AnchorCardClient | FakeAnchorClient:
    """The card client. The fake is the same singleton as the money fake, so
    funding a fake card takes money from the fake deposit account. Besides
    the dev rule above, ``ANCHOR_CARDS_FAKE`` selects it on staging (settings
    refuse that flag in production at boot)."""
    if _is_fake_env() or settings.ANCHOR_CARDS_FAKE:
        return _fake_singleton
    return AnchorCardClient()


def get_fake_anchor() -> FakeAnchorClient:
    return _fake_singleton


def reset_fake_anchor() -> None:
    global _fake_singleton
    _fake_singleton = FakeAnchorClient()
