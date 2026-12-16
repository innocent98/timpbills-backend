"""Customer-facing refusals for a user's access state (AML plan 4.1, Task 5a).

Wording rule (tipping off, CBN Guidance Note 5.2): never say why. No AML,
alert, case, review, suspicion or investigation words, and no dashes.
"""
from app.db.models._enums import UserAccessState

ACCOUNT_SUSPENDED_CODE = "ACCOUNT_SUSPENDED"
ACCOUNT_SUSPENDED_MESSAGE = "Your account is on hold. Please contact support."
ACCOUNT_RESTRICTED_CODE = "ACCOUNT_RESTRICTED"
ACCOUNT_RESTRICTED_MESSAGE = (
    "Some actions on your account are limited. You can still receive money. "
    "Please contact support."
)

# States that may not sign in or use a token. ``restricted`` signs in.
NO_SIGN_IN_STATES = frozenset({UserAccessState.suspended, UserAccessState.closed})
# States that may not move money out.
NO_MONEY_OUT_STATES = frozenset(
    {UserAccessState.restricted, UserAccessState.suspended, UserAccessState.closed}
)


class AccountSuspended(Exception):
    """A suspended or closed user tried to sign in or use a token. Mapped to
    403 ``ACCOUNT_SUSPENDED`` by the global error handler."""


def ensure_can_sign_in(user) -> None:
    """Raise ``AccountSuspended`` for a user who may not sign in. Call it only
    AFTER the credential check, so the state is never revealed to a guesser."""
    if getattr(user, "access_state", None) in NO_SIGN_IN_STATES:
        raise AccountSuspended()
