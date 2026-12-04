from __future__ import annotations

import re
from collections.abc import Iterable

from cryptography.fernet import Fernet, InvalidToken

_PREFIX_RE = re.compile(r"^((?:(?:sk|pk|rk)_)?[a-z]{2,6}_)(.+)$")


class CryptoError(RuntimeError):
    """Base exception for application-level secret encryption errors."""


class MissingEncryptionKeyError(CryptoError):
    """Raised when ENCRYPTION_KEY is required to save/read a secret but is not configured."""


class InvalidEncryptionKeyError(CryptoError):
    """Raised when ENCRYPTION_KEY is not a valid 32-byte URL-safe base64 Fernet key."""


class SecretDecryptionError(CryptoError):
    """Raised when an encrypted token cannot be decrypted with the configured key."""


def _build_fernet(key: str | None) -> Fernet:
    if key is None or not isinstance(key, str) or not key.strip():
        raise MissingEncryptionKeyError(
            "ENCRYPTION_KEY не задан в переменных окружения (.env). "
            "Невозможно зашифровать или расшифровать платёжный ключ. "
            "Сгенерируйте 32-байтный URL-safe base64 ключ командой: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )

    cleaned_key = key.strip()
    try:
        key_bytes = cleaned_key.encode("ascii")
    except UnicodeEncodeError as exc:
        raise InvalidEncryptionKeyError(
            "ENCRYPTION_KEY содержит недопустимые символы: "
            "ожидается 32-байтный URL-safe base64 ключ Fernet."
        ) from exc

    try:
        return Fernet(key_bytes)
    except (ValueError, TypeError) as exc:
        raise InvalidEncryptionKeyError(
            "ENCRYPTION_KEY имеет некорректный формат: "
            "ожидается 32-байтный URL-safe base64 ключ Fernet "
            "(44 ASCII-символа, сгенерированные через Fernet.generate_key())."
        ) from exc


def require_encryption_key(key: str | None) -> str:
    """Validate that ``ENCRYPTION_KEY`` is present and is a valid Fernet key."""
    _build_fernet(key)
    assert key is not None
    return key.strip()


def encrypt_secret(plain: str, key: str | None) -> str:
    """Encrypt a plaintext secret using Fernet symmetric authenticated encryption.

    Raises ``MissingEncryptionKeyError`` if ``key`` is not configured or
    ``InvalidEncryptionKeyError`` if ``key`` is malformed. Never includes
    ``plain`` or ``key`` in error messages.
    """
    fernet = _build_fernet(key)
    if not isinstance(plain, str) or not plain:
        raise ValueError("Невозможно зашифровать пустой секрет.")
    return fernet.encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_secret(token: str, key: str | None) -> str:
    """Decrypt a Fernet token back to plaintext UTF-8 string.

    Raises ``MissingEncryptionKeyError`` / ``InvalidEncryptionKeyError`` on
    configuration issues, or ``SecretDecryptionError`` if decryption fails.
    Never includes ``token`` or ``key`` in error messages.
    """
    fernet = _build_fernet(key)
    if not isinstance(token, str) or not token.strip():
        raise SecretDecryptionError("Зашифрованный токен пуст или повреждён.")

    try:
        raw_token = token.strip().encode("ascii")
        decrypted = fernet.decrypt(raw_token)
        return decrypted.decode("utf-8")
    except (InvalidToken, UnicodeEncodeError, UnicodeDecodeError) as exc:
        raise SecretDecryptionError(
            "Не удалось расшифровать сохранённый секрет. "
            "Проверьте, что ENCRYPTION_KEY совпадает с ключом, которым данные были зашифрованы."
        ) from exc


def mask_secret(plain: str) -> str:
    """Mask a secret for safe UI display (e.g. ``'live_****1234'``).

    Never exposes the full secret value, even for short strings.
    """
    if not isinstance(plain, str):
        return ""

    cleaned = plain.strip()
    length = len(cleaned)
    if length == 0:
        return ""
    if length <= 4:
        return "*" * length
    if length <= 8:
        return f"****{cleaned[-2:]}"

    match = _PREFIX_RE.fullmatch(cleaned)
    if match is not None:
        prefix, body = match.group(1), match.group(2)
        if len(body) >= 8:
            return f"{prefix}****{body[-4:]}"

    return f"****{cleaned[-4:]}"


def redact_secrets(text: str, secrets: Iterable[str | None]) -> str:
    """Replace any provided secret values found in ``text`` with ``'***'``."""
    if not text:
        return ""

    candidates = sorted(
        {item.strip() for item in secrets if isinstance(item, str) and len(item.strip()) >= 4},
        key=len,
        reverse=True,
    )
    sanitized = text
    for secret in candidates:
        if secret in sanitized:
            sanitized = sanitized.replace(secret, "***")
    return sanitized
