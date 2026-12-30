"""AES-256-GCM authenticated encryption utility for Platform secrets at rest.

Token format:
    ``v1:aesgcm:<urlsafe_b64(nonce_12B + ciphertext_with_16B_gcm_tag)>``

Key management:
    - Primary key: ``AP_MASTER_KEY`` environment variable (or explicit ``master_key``).
    - Previous keys for zero-downtime rotation: comma-separated ``AP_MASTER_KEY_PREVIOUS``
      environment variable (or explicit ``previous_keys``).
    - Raw keys and plaintext values are never logged or included in exception messages.
"""

from __future__ import annotations

import base64
import binascii
import os
from collections.abc import Sequence

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

TOKEN_PREFIX = "v1:aesgcm:"
ENV_MASTER_KEY = "AP_MASTER_KEY"
ENV_MASTER_KEY_PREVIOUS = "AP_MASTER_KEY_PREVIOUS"

_KEY_SIZE = 32
_NONCE_SIZE = 12
_GCM_TAG_SIZE = 16
_MIN_PAYLOAD_SIZE = _NONCE_SIZE + _GCM_TAG_SIZE
_HKDF_SALT = b"autopilot-platform:kdf:v1"
_HKDF_INFO = b"autopilot-platform:secret:v1:aes256gcm"

__all__ = [
    "TOKEN_PREFIX",
    "ENV_MASTER_KEY",
    "ENV_MASTER_KEY_PREVIOUS",
    "CryptoError",
    "CryptoConfigError",
    "CryptoDecryptError",
    "crypto_configured",
    "is_encrypted_secret",
    "encrypt_secret",
    "decrypt_secret",
    "rotate_secret",
]


class CryptoError(ValueError):
    """Base exception for Platform secret encryption/decryption errors."""


class CryptoConfigError(CryptoError):
    """Raised when the master encryption key is missing or misconfigured."""


class CryptoDecryptError(CryptoError):
    """Raised when an encrypted secret cannot be parsed or authenticated."""


def _resolve_primary_key_raw(*, master_key: str | None = None) -> str:
    raw = os.environ.get(ENV_MASTER_KEY, "") if master_key is None else master_key
    if not isinstance(raw, str):
        raise CryptoConfigError(f"{ENV_MASTER_KEY} must be a non-empty string")
    cleaned = raw.strip()
    if not cleaned:
        raise CryptoConfigError(f"{ENV_MASTER_KEY} is not configured")
    return cleaned


def _resolve_previous_keys_raw(
    *, previous_keys: Sequence[str] | None = None
) -> list[str]:
    if previous_keys is None:
        raw_env = os.environ.get(ENV_MASTER_KEY_PREVIOUS, "")
        candidates: Sequence[str] = raw_env.split(",") if raw_env else ()
    else:
        candidates = previous_keys

    resolved: list[str] = []
    for item in candidates:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned:
            resolved.append(cleaned)
    return resolved


def _derive_aes256_key(key_material: str) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_SIZE,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    )
    return hkdf.derive(key_material.encode("utf-8"))


def _validate_aad(aad: bytes | None) -> bytes | None:
    if aad is not None and not isinstance(aad, bytes):
        raise CryptoError("aad must be bytes or None")
    return aad


def crypto_configured(*, master_key: str | None = None) -> bool:
    """Return True if a non-empty master key is available for encryption."""
    raw = os.environ.get(ENV_MASTER_KEY, "") if master_key is None else master_key
    return isinstance(raw, str) and bool(raw.strip())


def is_encrypted_secret(value: str | None) -> bool:
    """Return True if ``value`` carries the versioned encrypted secret prefix."""
    return (
        isinstance(value, str)
        and value.startswith(TOKEN_PREFIX)
        and len(value) > len(TOKEN_PREFIX)
    )


def encrypt_secret(
    plaintext: str,
    *,
    aad: bytes | None = None,
    master_key: str | None = None,
) -> str:
    """Encrypt ``plaintext`` with AES-256-GCM and return a versioned token."""
    if not isinstance(plaintext, str):
        raise CryptoError("plaintext must be a string")
    validated_aad = _validate_aad(aad)
    primary_raw = _resolve_primary_key_raw(master_key=master_key)
    key = _derive_aes256_key(primary_raw)

    nonce = os.urandom(_NONCE_SIZE)
    ciphertext_with_tag = AESGCM(key).encrypt(
        nonce,
        plaintext.encode("utf-8"),
        validated_aad,
    )
    encoded = base64.urlsafe_b64encode(nonce + ciphertext_with_tag).decode("ascii")
    return f"{TOKEN_PREFIX}{encoded}"


def decrypt_secret(
    token: str,
    *,
    aad: bytes | None = None,
    master_key: str | None = None,
    previous_keys: Sequence[str] | None = None,
) -> str:
    """Decrypt a versioned AES-256-GCM token, falling back to previous keys."""
    validated_aad = _validate_aad(aad)
    primary_raw = _resolve_primary_key_raw(master_key=master_key)

    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        raise CryptoDecryptError("invalid encrypted secret prefix")

    encoded_payload = token[len(TOKEN_PREFIX) :]
    if not encoded_payload:
        raise CryptoDecryptError("encrypted secret payload is empty")

    try:
        raw_payload = base64.urlsafe_b64decode(encoded_payload.encode("ascii"))
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise CryptoDecryptError("encrypted secret payload is not valid base64") from exc

    if len(raw_payload) < _MIN_PAYLOAD_SIZE:
        raise CryptoDecryptError("encrypted secret payload is truncated")

    nonce = raw_payload[:_NONCE_SIZE]
    ciphertext_with_tag = raw_payload[_NONCE_SIZE:]

    candidate_keys: list[str] = [primary_raw]
    for prev in _resolve_previous_keys_raw(previous_keys=previous_keys):
        if prev not in candidate_keys:
            candidate_keys.append(prev)

    for candidate in candidate_keys:
        key = _derive_aes256_key(candidate)
        try:
            plaintext_bytes = AESGCM(key).decrypt(
                nonce,
                ciphertext_with_tag,
                validated_aad,
            )
        except InvalidTag:
            continue
        try:
            return plaintext_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CryptoDecryptError("decrypted secret is not valid UTF-8") from exc

    raise CryptoDecryptError("failed to authenticate encrypted secret")


def rotate_secret(
    token: str,
    *,
    aad: bytes | None = None,
    master_key: str | None = None,
    previous_keys: Sequence[str] | None = None,
) -> str:
    """Decrypt ``token`` (using current or previous keys) and re-encrypt with the current key."""
    plaintext = decrypt_secret(
        token,
        aad=aad,
        master_key=master_key,
        previous_keys=previous_keys,
    )
    return encrypt_secret(plaintext, aad=aad, master_key=master_key)
