"""Unit tests for autopilot_platform.core.crypto (AES-256-GCM secrets at rest)."""

from __future__ import annotations

import base64

import pytest

from autopilot_platform.core.crypto import (
    ENV_MASTER_KEY,
    ENV_MASTER_KEY_PREVIOUS,
    TOKEN_PREFIX,
    CryptoConfigError,
    CryptoDecryptError,
    CryptoError,
    crypto_configured,
    decrypt_secret,
    encrypt_secret,
    is_encrypted_secret,
    rotate_secret,
)


def test_round_trip_ascii_unicode_and_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_MASTER_KEY, "platform-test-master-key-01")
    monkeypatch.delenv(ENV_MASTER_KEY_PREVIOUS, raising=False)

    assert crypto_configured() is True

    samples = [
        "sk-live-ascii-secret-123456",
        "中文密钥-测试平台-密钥值-🔐",
        "",
    ]
    for plaintext in samples:
        token = encrypt_secret(plaintext)
        assert token.startswith(TOKEN_PREFIX)
        assert is_encrypted_secret(token) is True
        assert decrypt_secret(token) == plaintext

    assert is_encrypted_secret(None) is False
    assert is_encrypted_secret("") is False
    assert is_encrypted_secret("plain-text") is False
    assert is_encrypted_secret(TOKEN_PREFIX) is False


def test_random_nonce_uniqueness() -> None:
    key = "nonce-uniqueness-master-key"
    plaintext = "same-secret-value"

    token1 = encrypt_secret(plaintext, master_key=key)
    token2 = encrypt_secret(plaintext, master_key=key)

    assert token1 != token2
    assert decrypt_secret(token1, master_key=key) == plaintext
    assert decrypt_secret(token2, master_key=key) == plaintext


def test_tampered_truncated_and_wrong_prefix_raise_decrypt_error() -> None:
    key = "tamper-test-master-key"
    token = encrypt_secret("sensitive-token", master_key=key)

    # Wrong prefix
    with pytest.raises(CryptoDecryptError):
        decrypt_secret("v2:aesgcm:abc", master_key=key)
    with pytest.raises(CryptoDecryptError):
        decrypt_secret("not-a-token", master_key=key)
    with pytest.raises(CryptoDecryptError):
        decrypt_secret(TOKEN_PREFIX, master_key=key)

    # Invalid base64
    with pytest.raises(CryptoDecryptError):
        decrypt_secret(f"{TOKEN_PREFIX}!!!not-base64!!!", master_key=key)

    # Truncated payload (< 12B nonce + 16B tag)
    short_b64 = base64.urlsafe_b64encode(b"short-payload").decode("ascii")
    with pytest.raises(CryptoDecryptError):
        decrypt_secret(f"{TOKEN_PREFIX}{short_b64}", master_key=key)

    # Tampered ciphertext byte
    raw = bytearray(base64.urlsafe_b64decode(token[len(TOKEN_PREFIX) :].encode("ascii")))
    raw[-1] ^= 0x01
    tampered = f"{TOKEN_PREFIX}{base64.urlsafe_b64encode(bytes(raw)).decode('ascii')}"
    with pytest.raises(CryptoDecryptError):
        decrypt_secret(tampered, master_key=key)


def test_aad_binding() -> None:
    key = "aad-binding-master-key"
    token = encrypt_secret("org-secret-value", aad=b"org:123", master_key=key)

    assert decrypt_secret(token, aad=b"org:123", master_key=key) == "org-secret-value"

    with pytest.raises(CryptoDecryptError):
        decrypt_secret(token, aad=b"org:456", master_key=key)

    with pytest.raises(CryptoDecryptError):
        decrypt_secret(token, master_key=key)


def test_key_rotation_via_env_and_rotate_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    # Encrypt with old key
    monkeypatch.setenv(ENV_MASTER_KEY, "old-key")
    monkeypatch.delenv(ENV_MASTER_KEY_PREVIOUS, raising=False)
    old_token = encrypt_secret("rotated-secret", aad=b"tenant:alpha")

    # Rotate to new key while keeping old key in AP_MASTER_KEY_PREVIOUS
    monkeypatch.setenv(ENV_MASTER_KEY, "new-key")
    monkeypatch.setenv(ENV_MASTER_KEY_PREVIOUS, "other-legacy-key, old-key")

    assert decrypt_secret(old_token, aad=b"tenant:alpha") == "rotated-secret"

    rotated_token = rotate_secret(old_token, aad=b"tenant:alpha")
    assert rotated_token != old_token
    assert rotated_token.startswith(TOKEN_PREFIX)

    # Drop previous keys: rotated token must decrypt with only new-key
    monkeypatch.delenv(ENV_MASTER_KEY_PREVIOUS, raising=False)
    assert decrypt_secret(rotated_token, aad=b"tenant:alpha") == "rotated-secret"

    # Old token no longer decrypts once old-key is removed
    with pytest.raises(CryptoDecryptError):
        decrypt_secret(old_token, aad=b"tenant:alpha")


def test_missing_master_key_raises_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_MASTER_KEY, raising=False)
    monkeypatch.delenv(ENV_MASTER_KEY_PREVIOUS, raising=False)

    assert crypto_configured() is False
    assert crypto_configured(master_key="  ") is False
    assert crypto_configured(master_key="explicit-key") is True

    with pytest.raises(CryptoConfigError):
        encrypt_secret("hello")

    with pytest.raises(CryptoConfigError):
        decrypt_secret(f"{TOKEN_PREFIX}AAAA")

    with pytest.raises(CryptoConfigError):
        rotate_secret(f"{TOKEN_PREFIX}AAAA")

    # Whitespace-only AP_MASTER_KEY is also treated as unconfigured
    monkeypatch.setenv(ENV_MASTER_KEY, "   ")
    assert crypto_configured() is False
    with pytest.raises(CryptoConfigError):
        encrypt_secret("hello")

    # Hierarchy check
    assert issubclass(CryptoConfigError, CryptoError)
    assert issubclass(CryptoDecryptError, CryptoError)
    assert issubclass(CryptoError, ValueError)
