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


# ─── BIOMETRIC_SIGN_IN alert ─────────────────────────────────────────────

from datetime import UTC, datetime  # noqa: E402

from app.services.notification_service import (  # noqa: E402
    build_biometric_sign_in_context,
)

_NOT_ME = "https://timpbills.com/not-me#t=abc.def.ghi"


def _sign_in_ctx(**kw):
    base = {
        "biometric_type": "face_id",
        "platform": "ios",
        "signed_in_at": datetime(2026, 11, 27, 16, 30, tzinfo=UTC),
        "not_me_url": _NOT_ME,
    }
    base.update(kw)
    return build_biometric_sign_in_context(**base)


def test_sign_in_event_registered_security():
    evt = NotificationEvent.BIOMETRIC_SIGN_IN
    assert evt.value == "biometric_sign_in"
    assert EVENT_CATEGORY[evt] == NotificationCategory.security
    assert _EMAIL_TEMPLATES[evt] == "biometric_sign_in"


def test_sign_in_context_formats_wat():
    ctx = _sign_in_ctx()
    assert ctx["time"] == "27 Nov 2026, 5:30 PM WAT"
    assert ctx["method"] == "Face ID"
    assert ctx["device"] == "an iPhone"
    assert ctx["not_me_url"] == _NOT_ME
    # 23:05 UTC is 12:05 AM WAT next day, hour has no leading zero.
    late = _sign_in_ctx(signed_in_at=datetime(2026, 11, 27, 23, 5, tzinfo=UTC))
    assert late["time"] == "28 Nov 2026, 12:05 AM WAT"
    early = _sign_in_ctx(signed_in_at=datetime(2026, 11, 27, 7, 5, tzinfo=UTC))
    assert early["time"] == "27 Nov 2026, 8:05 AM WAT"


def test_sign_in_context_method_and_device_labels():
    cases = {
        ("face_id", "ios"): ("Face ID", "an iPhone"),
        ("touch_id", "ios"): ("Touch ID", "an iPhone"),
        ("fingerprint", "android"): ("fingerprint", "an Android phone"),
        ("face", "android"): ("face unlock", "an Android phone"),
    }
    for (bt, plat), (method, device) in cases.items():
        ctx = _sign_in_ctx(biometric_type=bt, platform=plat)
        assert (ctx["method"], ctx["device"]) == (method, device)


def test_sign_in_push_copy_exact_and_no_link_no_dashes():
    ctx = _sign_in_ctx()
    copy = _push_copy(NotificationEvent.BIOMETRIC_SIGN_IN, ctx)
    assert copy is not None
    assert copy.title == "New sign in"
    assert copy.body == (
        "You signed in with Face ID on an iPhone at 27 Nov 2026, 5:30 PM WAT. "
        "If this was not you, use the link in our email to lock your account."
    )
    assert "not-me" not in copy.body and "http" not in copy.body
    assert "—" not in copy.body and "–" not in copy.body


def test_sign_in_email_has_button_href_and_no_dashes():
    ctx = _sign_in_ctx()
    html, text = render_email("biometric_sign_in", ctx)
    assert f'href="{_NOT_ME}"' in html
    assert "This was not me" in html
    assert _NOT_ME in text
    for content in (html, text):
        assert "Face ID" in content and "an iPhone" in content
        assert "5:30 PM WAT" in content
        assert "—" not in content and "–" not in content
    assert _email_subject(NotificationEvent.BIOMETRIC_SIGN_IN, ctx) == (
        "New sign in to your Timpbills account"
    )
    assert "—" not in html and "–" not in html
