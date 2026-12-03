from cryptography.fernet import Fernet, InvalidToken


class SecretError(Exception):
    """Raised when a secret cannot be decrypted. Never carries token or plaintext."""


class SecretBox:
    def __init__(self, key: str) -> None:
        self._fernet = Fernet(key.encode())

    def encrypt(self, plain: str) -> bytes:
        return self._fernet.encrypt(plain.encode())

    def decrypt(self, token: bytes) -> str:
        try:
            return self._fernet.decrypt(token).decode()
        except (InvalidToken, TypeError, ValueError):
            raise SecretError("cannot decrypt secret") from None
