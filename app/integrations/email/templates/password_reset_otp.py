SUBJECT = "Your Timpbills password reset code"


def render_password_reset_otp(*, code: str) -> tuple[str, str]:
    """Return (html, text) for the password-reset OTP email.

    Separate from ``render_email_otp`` (signup "Verify your email"): a reset
    code must say it is for a password reset, so a user who did not ask for
    one recognises the email as suspicious.
    """
    html = f"""<!DOCTYPE html>
<html>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: #F0F1FB; padding: 40px 20px; margin: 0;">
  <table role="presentation" cellpadding="0" cellspacing="0" style="max-width: 520px; margin: 0 auto; background: #FFFFFF; border-radius: 16px; overflow: hidden;">
    <tr>
      <td style="background: #4F46E5; padding: 28px 32px;">
        <h1 style="color: #FFFFFF; margin: 0; font-size: 22px; font-weight: 700;">Timpbills</h1>
      </td>
    </tr>
    <tr>
      <td style="padding: 40px 32px;">
        <h2 style="color: #0F172A; font-size: 24px; font-weight: 700; margin: 0 0 12px;">Reset your password</h2>
        <p style="color: #475569; font-size: 15px; line-height: 1.6; margin: 0 0 28px;">
          Use the 6-digit code below in the Timpbills app to reset your password.
        </p>
        <div style="background: #F0F1FB; border-radius: 12px; padding: 24px; text-align: center; margin-bottom: 28px;">
          <div style="color: #4F46E5; font-size: 36px; font-weight: 700; letter-spacing: 8px; font-family: ui-monospace, SFMono-Regular, monospace;">{code}</div>
        </div>
        <p style="color: #64748B; font-size: 13px; line-height: 1.6; margin: 0;">
          This code expires in 30 minutes. Never share it with anyone, including Timpbills staff.
          If you didn't request a password reset, ignore this email. Your password stays the same.
        </p>
      </td>
    </tr>
    <tr>
      <td style="background: #F8FAFC; padding: 20px 32px; border-top: 1px solid #E2E8F0;">
        <p style="color: #94A3B8; font-size: 12px; margin: 0;">
          Timpbills &middot; Nigeria's fast, reliable bills &amp; travel app
        </p>
      </td>
    </tr>
  </table>
</body>
</html>"""

    text = f"""Timpbills: reset your password

Use this 6-digit code in the Timpbills app to reset your password:

    {code}

The code expires in 30 minutes. Never share it with anyone, including Timpbills staff.
If you didn't request a password reset, ignore this email. Your password stays the same.

Timpbills
"""
    return html, text
