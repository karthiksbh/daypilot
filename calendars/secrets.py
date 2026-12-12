"""Encrypts OAuth tokens at rest with Fernet (AES-128-CBC + HMAC-SHA256)."""

from functools import cache

from cryptography.fernet import Fernet
from django.conf import settings


@cache
def _fernet() -> Fernet:
    return Fernet(settings.TOKEN_ENCRYPTION_KEY)


def seal(plaintext: str) -> str:
    """Returns `plaintext` encrypted and authenticated, as text safe to store."""
    return _fernet().encrypt(plaintext.encode()).decode()


def unseal(token: str) -> str:
    """Decrypts a value from `seal`.

    Raises:
        cryptography.fernet.InvalidToken: The value was tampered with or the
            key changed.
    """
    return _fernet().decrypt(token.encode()).decode()
