"""biometric_enabled security alert: event registration, push copy, email."""
from app.integrations.email.renderer import render_email
from app.services.notification_service import (
    _EMAIL_TEMPLATES,
    EVENT_CATEGORY,
    NotificationCategory,
    NotificationEvent,
    _email_subject,
    _push_copy,
    build_biometric_enabled_context,
)


def test_event_registered_and_categorised():
    evt = NotificationEvent.BIOMETRIC_ENABLED
    assert evt.value == "biometric_enabled"
    assert EVENT_CATEGORY[evt] == NotificationCategory.security
    assert _EMAIL_TEMPLATES[evt] == "biometric_enabled"


def test_push_copy_exact():
    ctx = {"method": "Face ID", "device": "an iPhone"}
    copy = _push_copy(NotificationEvent.BIOMETRIC_ENABLED, ctx)
    assert copy is not None
    assert copy.title == "Biometric sign in turned on"
    assert copy.body == (
        "Face ID was turned on for your Timpbills account on an iPhone. "
        "If this wasn't you, change your PIN now."
    )


def test_context_mapping():
    cases = {
        ("face_id", "ios"): ("Face ID", "an iPhone"),
        ("touch_id", "ios"): ("Touch ID", "an iPhone"),
        ("fingerprint", "android"): ("Fingerprint", "an Android phone"),
        ("face", "android"): ("Face unlock", "an Android phone"),
    }
    for (bt, plat), (method, device) in cases.items():
        assert build_biometric_enabled_context(
            biometric_type=bt, platform=plat
        ) == {"method": method, "device": device}


def test_email_renders_and_subject_no_dashes():
    ctx = {"method": "Touch ID", "device": "an iPhone"}
    html, text = render_email("biometric_enabled", ctx)
    for content in (html, text):
        assert "Touch ID" in content and "an iPhone" in content
        assert "—" not in content and "–" not in content
    subject = _email_subject(NotificationEvent.BIOMETRIC_ENABLED, ctx)
    assert subject == "Biometric sign in was turned on"


# ─── Security category is never preference-gated (real dispatch path) ───────

import asyncio  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.db.base import Base  # noqa: E402
from app.db.models.notification_preference import NotificationPreference  # noqa: E402
from app.db.models.user import KycLevel, User  # noqa: E402
from app.integrations.email.fake import FakeEmailClient  # noqa: E402
from app.integrations.push.fake import FakePushClient  # noqa: E402
from app.services.notification_service import NotificationService  # noqa: E402


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False},
        poolclass=StaticPool, future=True,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _user(db) -> User:
    u = User(email="sec@t.co", phone="+2348011119999", full_name="Sec",
             password_hash="x", kyc_level=KycLevel.tier_0)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_biometric_event_is_security_category_not_a_preference():
    assert EVENT_CATEGORY[NotificationEvent.BIOMETRIC_ENABLED] is NotificationCategory.security
    assert not hasattr(NotificationPreference, NotificationCategory.security.value)


def test_alert_sent_even_with_every_preference_off(db_session):
    user = _user(db_session)
    db_session.add(NotificationPreference(
        user_id=user.id, transaction_alerts=False, referral_updates=False,
        promotions=False, email_notifications=False,
    ))
    db_session.commit()
    push, email = FakePushClient(), FakeEmailClient()
    svc = NotificationService(email_client=email, push_client=push, db=db_session)
    asyncio.run(svc.dispatch(
        user_id=str(user.id), user_email=user.email,
        event=NotificationEvent.BIOMETRIC_ENABLED,
        context={"method": "Face ID", "device": "an iPhone"},
    ))
    assert len(push.sent) == 1
    assert len(email.sent) == 1


def test_alert_no_email_when_address_blank_but_push_still_sent(db_session):
    user = _user(db_session)
    db_session.add(NotificationPreference(
        user_id=user.id, transaction_alerts=False, referral_updates=False,
        promotions=False, email_notifications=False,
    ))
    db_session.commit()
    push, email = FakePushClient(), FakeEmailClient()
    svc = NotificationService(email_client=email, push_client=push, db=db_session)
    asyncio.run(svc.dispatch(
        user_id=str(user.id), user_email="",
        event=NotificationEvent.BIOMETRIC_ENABLED,
        context={"method": "Face ID", "device": "an iPhone"},
    ))
    assert len(push.sent) == 1
    assert email.sent == []
