"""DI-free Anchor client selection, same env-allowlist rule as sogo/factory.py."""

from app.core.config import settings
from app.integrations.anchor.cards import AnchorCardClient
from app.integrations.anchor.client import AnchorClient
from app.integrations.anchor.fake import FakeAnchorClient
from app.integrations.anchor.fake_cards_state import RedisCardState, card_from_db

_fake_singleton: FakeAnchorClient = FakeAnchorClient()
# The staging card fake (``ANCHOR_CARDS_FAKE``): card state in Redis, shared
# by every web worker and Celery process. Built on first use.
_shared_cards_fake: FakeAnchorClient | None = None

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
    """The card client. Under the dev rule above it is the money fake's
    singleton (in memory), so funding a fake card takes money from the fake
    deposit account. Otherwise ``ANCHOR_CARDS_FAKE`` (staging; settings refuse
    it in production at boot) selects the shared fake: card state in Redis,
    so a card made by one process exists in all of them and survives a
    restart."""
    if _is_fake_env():
        return _fake_singleton
    if settings.ANCHOR_CARDS_FAKE:
        return shared_fake_cards()
    return AnchorCardClient()


def shared_fake_cards() -> FakeAnchorClient:
    global _shared_cards_fake
    if _shared_cards_fake is None:
        _shared_cards_fake = FakeAnchorClient(
            card_state=RedisCardState.from_url(settings.REDIS_URL, rebuild=card_from_db)
        )
    return _shared_cards_fake


def get_fake_anchor() -> FakeAnchorClient:
    return _fake_singleton


def reset_fake_anchor() -> None:
    global _fake_singleton
    _fake_singleton = FakeAnchorClient()
