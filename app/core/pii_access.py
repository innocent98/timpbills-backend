"""Audited access to decrypted PII.

Every decrypt of a stored BVN goes through here so there is one log line per
read saying who and why, never the value.
"""

from app.core.logger import log
from app.core.pii_crypto import decrypt_pii
from app.db.models.user import User


class PiiMissing(Exception):
    """The user has no stored ciphertext for the requested field."""


def read_bvn(user: User, *, purpose: str) -> str:
    token = user.bvn_ciphertext
    if not token:
        raise PiiMissing("bvn")
    value = decrypt_pii(token)
    log.info("pii_access field=bvn user_id=%s purpose=%s", user.id, purpose)
    return value
