"""Credentials and secrets handling.

* Passwords: scrypt (stdlib, memory-hard), per-password random salt, constant-time compare.
* Session / invite / link tokens: random, only their SHA-256 is stored.
* Broker tokens: encrypted at rest with Fernet (AES-128-CBC + HMAC) using APP_ENCRYPTION_KEY,
  which lives in the environment, never in the database.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets

MIN_PASSWORD_LENGTH = 12
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}$")
# Verifying against this when the user does not exist keeps login timing uniform.
_DUMMY_SALT = b"\x00" * 16


def validate_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not _EMAIL_RE.match(email) or len(email) > 254:
        raise ValueError("enter a valid email address")
    return email


def validate_password(password: str) -> None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > 256:
        raise ValueError("password is too long")
    if password.lower() == password and password.isalpha():
        raise ValueError("password must mix more than one kind of character, or be a longer passphrase")


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=128 * 1024 * 1024, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str | None) -> bool:
    """Always does one scrypt computation, even for unknown users / bad formats."""
    try:
        scheme, n, r, p, salt_b64, digest_b64 = (stored or "").split("$")
        if scheme != "scrypt":
            raise ValueError
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(digest_b64)
        n, r, p = int(n), int(r), int(p)
    except (ValueError, TypeError):
        _scrypt(password or "", _DUMMY_SALT, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
        return False
    return hmac.compare_digest(_scrypt(password or "", salt, n, r, p), expected)


def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def new_link_code() -> str:
    """Short human-typable code for linking Telegram (no ambiguous characters)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(8))


class VaultError(Exception):
    pass


class TokenVault:
    """Encrypts broker credentials before they are stored."""

    def __init__(self, key: str) -> None:
        try:
            from cryptography.fernet import Fernet

            self._fernet = Fernet(key.encode() if isinstance(key, str) else key)
        except Exception as exc:  # noqa: BLE001
            raise VaultError("APP_ENCRYPTION_KEY is missing or invalid (generate one with: python main.py --generate-key)") from exc

    @staticmethod
    def generate_key() -> str:
        from cryptography.fernet import Fernet

        return Fernet.generate_key().decode()

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        from cryptography.fernet import InvalidToken

        try:
            return self._fernet.decrypt(ciphertext.encode()).decode()
        except InvalidToken as exc:
            raise VaultError("stored credential cannot be decrypted with the current APP_ENCRYPTION_KEY") from exc
