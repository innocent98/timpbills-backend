import base64

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from app.services.biometric_crypto import (
    InvalidBiometricSignature, InvalidPublicKey, build_message, load_public_key, verify_signature,
)
from tests.biometric_helpers import FakeDeviceKey

UID = "5b1f7c2e-0000-4000-8000-000000000001"


def _msg(**kw):
    base = {"purpose": "unlock", "nonce": "n1", "user_id": UID, "device_id": "dev_aaaaaaaaaaaaaaaa"}
    base.update(kw)
    return build_message(**base)


def test_message_format_is_exact():
    assert _msg() == f"timpbills-bio-v1|unlock|n1|{UID}|dev_aaaaaaaaaaaaaaaa".encode()


def test_valid_signature_passes():
    k = FakeDeviceKey()
    verify_signature(public_key_b64=k.public_b64, message=_msg(), signature_b64=k.sign(_msg()))


@pytest.mark.parametrize("field,value", [
    ("purpose", "pay"), ("nonce", "n2"), ("user_id", "5b1f7c2e-0000-4000-8000-000000000002"),
    ("device_id", "dev_bbbbbbbbbbbbbbbb"),
])
def test_signature_bound_to_every_field(field, value):
    k = FakeDeviceKey()
    sig = k.sign(_msg())
    with pytest.raises(InvalidBiometricSignature):
        verify_signature(public_key_b64=k.public_b64, message=_msg(**{field: value}), signature_b64=sig)


def test_wrong_key_fails():
    a, b = FakeDeviceKey(), FakeDeviceKey()
    with pytest.raises(InvalidBiometricSignature):
        verify_signature(public_key_b64=b.public_b64, message=_msg(), signature_b64=a.sign(_msg()))


@pytest.mark.parametrize("sig", ["", "!!!notbase64", base64.b64encode(b"\x30\x02\x00").decode()])
def test_malformed_signature_is_clean_error(sig):
    k = FakeDeviceKey()
    with pytest.raises(InvalidBiometricSignature):
        verify_signature(public_key_b64=k.public_b64, message=_msg(), signature_b64=sig)


def test_p384_key_rejected():
    with pytest.raises(InvalidPublicKey):
        load_public_key(FakeDeviceKey(ec.SECP384R1()).public_b64)


def test_rsa_key_rejected():
    der = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    with pytest.raises(InvalidPublicKey):
        load_public_key(base64.b64encode(der).decode())


@pytest.mark.parametrize("pk", ["", "@@@", base64.b64encode(b"truncated").decode()])
def test_garbage_key_rejected(pk):
    with pytest.raises(InvalidPublicKey):
        load_public_key(pk)


@pytest.mark.parametrize("field", ["purpose", "nonce", "user_id", "device_id"])
def test_build_message_rejects_delimiter_in_any_field(field):
    with pytest.raises(ValueError):
        _msg(**{field: "a|b"})


def test_build_message_v2_format():
    from app.services.biometric_crypto import build_message_v2

    assert build_message_v2(nonce="n", key_id="k", device_id="d") == b"timpbills-bio-v2|login|n|k|d"


@pytest.mark.parametrize("field", ["nonce", "key_id", "device_id"])
def test_build_message_v2_rejects_pipe(field):
    from app.services.biometric_crypto import build_message_v2

    kw = {"nonce": "n", "key_id": "k", "device_id": "d", field: "a|b"}
    with pytest.raises(ValueError):
        build_message_v2(**kw)
