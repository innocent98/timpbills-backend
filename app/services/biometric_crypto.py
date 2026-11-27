"""Pure crypto helpers for biometric auth (spec §3.2). No I/O.

The device signs ``timpbills-bio-v1|{purpose}|{nonce}|{user_id}|{device_id}``
with a P-256 key that only the Secure Enclave / Keystore can use after a
biometric match. Every field is inside the signed bytes, so a signature
cannot be moved to another purpose, challenge, user or device.
"""
import base64
import binascii

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

MESSAGE_VERSION = "timpbills-bio-v1"
MESSAGE_VERSION_V2 = "timpbills-bio-v2"


class InvalidPublicKey(Exception):
    pass


class InvalidBiometricSignature(Exception):
    pass


def build_message(*, purpose: str, nonce: str, user_id: str, device_id: str) -> bytes:
    if any("|" in field for field in (purpose, nonce, user_id, device_id)):
        raise ValueError("message fields must not contain '|'")
    return f"{MESSAGE_VERSION}|{purpose}|{nonce}|{user_id}|{device_id}".encode()


def build_message_v2(*, nonce: str, key_id: str, device_id: str) -> bytes:
    """Login message, bound to the key (not the user). Purpose is fixed to
    ``login`` and exists only in v2, so v1 signatures can never satisfy it."""
    if any("|" in field for field in (nonce, key_id, device_id)):
        raise ValueError("message fields must not contain '|'")
    return f"{MESSAGE_VERSION_V2}|login|{nonce}|{key_id}|{device_id}".encode()


def _b64decode(value: str) -> bytes:
    return base64.b64decode(value, validate=True)


def load_public_key(public_key_b64: str) -> ec.EllipticCurvePublicKey:
    try:
        key = serialization.load_der_public_key(_b64decode(public_key_b64))
    except (binascii.Error, ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise InvalidPublicKey() from exc
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise InvalidPublicKey()
    return key


def verify_signature(*, public_key_b64: str, message: bytes, signature_b64: str) -> None:
    key = load_public_key(public_key_b64)
    try:
        signature = _b64decode(signature_b64)
        if not signature:
            raise InvalidBiometricSignature()
        key.verify(signature, message, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, binascii.Error, ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise InvalidBiometricSignature() from exc
