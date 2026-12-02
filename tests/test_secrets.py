import pytest
from cryptography.fernet import Fernet

from healcode.secrets import SecretBox, SecretError


def test_secretbox_roundtrip():
    box = SecretBox(Fernet.generate_key().decode())
    token = box.encrypt("hunter2-plaintext")
    assert isinstance(token, bytes)
    assert b"hunter2" not in token
    assert box.decrypt(token) == "hunter2-plaintext"


def test_secretbox_wrong_key_raises_without_leaking():
    token = SecretBox(Fernet.generate_key().decode()).encrypt("hunter2-plaintext")
    other = SecretBox(Fernet.generate_key().decode())
    with pytest.raises(SecretError) as exc:
        other.decrypt(token)
    assert "hunter2" not in str(exc.value)
    assert token.decode() not in str(exc.value)
    assert exc.value.__cause__ is None
