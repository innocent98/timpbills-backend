from app.integrations.email.templates.password_reset_otp import render_password_reset_otp


def test_reset_template_carries_code_and_reset_wording():
    html, text = render_password_reset_otp(code="482913")
    for body in (html, text):
        assert "482913" in body
        assert "reset your password" in body.lower()
        assert "didn't request" in body
        # No em/en dashes in user-facing copy.
        assert "—" not in body and "–" not in body
    assert "Verify your email" not in html
