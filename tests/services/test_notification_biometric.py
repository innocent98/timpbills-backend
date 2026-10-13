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
    assert EVENT_CATEGORY[evt] == NotificationCategory.transaction_alerts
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
