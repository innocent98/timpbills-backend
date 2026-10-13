import base64

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec


class FakeDeviceKey:
    """Stands in for the Secure Enclave / Keystore key in tests."""

    def __init__(self, curve: ec.EllipticCurve | None = None) -> None:
        self._priv = ec.generate_private_key(curve or ec.SECP256R1())

    @property
    def public_b64(self) -> str:
        der = self._priv.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        return base64.b64encode(der).decode()

    def sign(self, message: bytes) -> str:
        return base64.b64encode(self._priv.sign(message, ec.ECDSA(hashes.SHA256()))).decode()
