"""Lightweight headless AES-256-GCM transport session for AutoPilot IDE client.

Uses lazy ``cryptography`` imports so environments without AES enabled incur
zero import overhead and zero extra HTTP round-trips.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import threading
import time
from collections import OrderedDict
from typing import Any

AES_HEADER = "X-AP-Encrypted"
AES_ACCEPT_HEADER = "X-AP-Accept-Encrypted"
AES_KEY_ID_HEADER = "X-AP-Key-Id"
AES_ALGORITHM = "AES-256-GCM"
AES_VERSION = "aes-256-gcm-v1"
HKDF_INFO: bytes = b"autopilot-aes-transport-v1"

AES_RETRY_CODES = frozenset({"AES_ENCRYPTION_REQUIRED", "AES_INVALID_KEY"})
_HEADER_ON_VALUES = frozenset({"1", "true", AES_VERSION})
MAX_KEY_RING_SIZE = 8


def hkdf_sha256(
    ikm: bytes,
    *,
    salt: bytes,
    info: bytes = HKDF_INFO,
    length: int = 32,
) -> bytes:
    """RFC 5869 2-step HKDF-SHA256 key derivation (stdlib only)."""
    if length <= 0 or length > 255 * 32:
        raise ValueError("HKDF 派生长度无效")
    effective_salt = salt if salt else (b"\x00" * 32)
    prk = hmac.new(effective_salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    prev = b""
    counter = 1
    while len(okm) < length:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(prev)
        counter += 1
    return bytes(okm[:length])


def _load_ec_crypto() -> tuple[Any, Any] | None:
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError:
        return None
    return ec, serialization


def _load_aesgcm() -> tuple[Any, Any]:
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError(
            "AES-256-GCM 传输加密需要安装 cryptography 依赖"
        ) from exc
    return AESGCM, InvalidTag


def encrypt_envelope(plaintext_bytes: bytes, key: bytes) -> bytes:
    """Encrypt raw bytes into an AES-256-GCM JSON envelope."""
    if len(key) != 32:
        raise ValueError("AES-256-GCM 密钥必须为 32 字节")
    aesgcm_cls, _ = _load_aesgcm()
    iv = os.urandom(12)
    ct_with_tag = aesgcm_cls(key).encrypt(iv, plaintext_bytes, None)
    envelope = {
        "alg": AES_ALGORITHM,
        "v": AES_VERSION,
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ct_with_tag).decode("ascii"),
    }
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def decrypt_envelope(envelope_bytes: bytes, key: bytes) -> bytes:
    """Decrypt and authenticate an AES-256-GCM JSON envelope."""
    if len(key) != 32:
        raise ValueError("AES-256-GCM 密钥必须为 32 字节")
    aesgcm_cls, invalid_tag_cls = _load_aesgcm()
    try:
        parsed = json.loads(envelope_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("加密信封不是合法 JSON") from exc

    if not isinstance(parsed, dict):
        raise ValueError("加密信封必须为 JSON 对象")
    if parsed.get("v") != AES_VERSION:
        raise ValueError(f"不支持的加密协议版本: {parsed.get('v')}")

    iv_b64 = parsed.get("iv")
    ct_b64 = parsed.get("ct")
    if not isinstance(iv_b64, str) or not isinstance(ct_b64, str):
        raise ValueError("加密信封缺少 iv 或 ct 字段")

    try:
        iv = base64.b64decode(iv_b64, validate=True)
        raw_ct = base64.b64decode(ct_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("加密信封 Base64 解码失败") from exc

    if len(iv) != 12 or len(raw_ct) < 16:
        raise ValueError("加密信封长度无效")

    try:
        return aesgcm_cls(key).decrypt(iv, raw_ct, None)
    except (invalid_tag_cls, ValueError) as exc:
        raise ValueError("AES-256-GCM 认证标签校验失败") from exc


def is_encrypted_response(resp: Any) -> bool:
    """Return True if the HTTP response carries an active X-AP-Encrypted flag."""
    headers = getattr(resp, "headers", None)
    if headers is None:
        return False
    val = str(headers.get(AES_HEADER) or "").strip().lower()
    return val in _HEADER_ON_VALUES


def is_aes_retry_response(resp: Any) -> bool:
    """Return True if response is HTTP 400 with AES_ENCRYPTION_REQUIRED or AES_INVALID_KEY."""
    if int(getattr(resp, "status_code", 0) or 0) != 400:
        return False
    try:
        body = resp.json()
    except (ValueError, TypeError):
        return False
    if not isinstance(body, dict):
        return False
    code = str(body.get("code") or "").strip()
    return code in AES_RETRY_CODES


class AesClientSession:
    """Client-side AES-256-GCM transport session with bounded key ring."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.key_id: str = ""
        self.key_bytes: bytes = b""
        self.expires_at: float = 0.0
        self.policy: dict[str, Any] = {
            "enabled": False,
            "enforce_required": False,
            "whitelist_paths": [],
            "encrypted_paths": [],
        }
        self._key_ring: OrderedDict[str, bytes] = OrderedDict()

    @property
    def is_active(self) -> bool:
        with self._lock:
            if not self.policy.get("enabled"):
                return False
            if not self.key_id or len(self.key_bytes) != 32:
                return False
            if self.expires_at > 0 and time.monotonic() >= self.expires_at:
                return False
            return True

    def _remember_key_locked(self, key_id: str, key_bytes: bytes) -> None:
        self._key_ring[key_id] = key_bytes
        self._key_ring.move_to_end(key_id)
        while len(self._key_ring) > MAX_KEY_RING_SIZE:
            self._key_ring.popitem(last=False)

    def handshake(
        self,
        http_client: Any,
        base_url: str = "",
        *,
        mode: str = "auto",
    ) -> dict[str, Any]:
        """Perform ECDH P-256 (preferred) or compat handshake with Platform."""
        cleaned_base = (base_url or "").rstrip("/")
        url = (
            f"{cleaned_base}/api/v1/security/handshake"
            if cleaned_base
            else "/api/v1/security/handshake"
        )

        ec_pair = None if mode == "compat" else _load_ec_crypto()
        if mode == "ecdh" and ec_pair is None:
            raise RuntimeError("ECDH 握手需要安装 cryptography 依赖")

        client_priv = None
        if ec_pair is not None:
            ec_mod, ser_mod = ec_pair
            client_priv = ec_mod.generate_private_key(ec_mod.SECP256R1())
            client_pub_bytes = client_priv.public_key().public_bytes(
                encoding=ser_mod.Encoding.X962,
                format=ser_mod.PublicFormat.UncompressedPoint,
            )
            req_body: dict[str, Any] = {
                "mode": "ecdh",
                "client_pub_key": base64.b64encode(client_pub_bytes).decode("ascii"),
            }
        else:
            req_body = {"mode": "compat"}

        resp = http_client.post(url, json=req_body)
        if int(getattr(resp, "status_code", 0) or 0) >= 400:
            raise RuntimeError(
                f"AES 握手失败（{resp.status_code}）: {getattr(resp, 'text', '')}"
            )
        hs = resp.json()
        if not isinstance(hs, dict):
            raise RuntimeError("AES 握手响应格式无效")

        key_id = str(hs.get("key_id") or "").strip()
        if not key_id:
            raise RuntimeError("AES 握手响应缺少 key_id")

        hs_mode = str(hs.get("mode") or "").strip().lower()
        if hs_mode == "ecdh" and client_priv is not None and ec_pair is not None:
            ec_mod, _ = ec_pair
            server_pub_b64 = str(hs.get("server_pub_key") or "").strip()
            salt_b64 = str(hs.get("hkdf_salt") or "").strip()
            if not server_pub_b64 or not salt_b64:
                raise RuntimeError("ECDH 握手响应缺少 server_pub_key 或 hkdf_salt")
            server_pub_raw = base64.b64decode(server_pub_b64, validate=True)
            server_pub = ec_mod.EllipticCurvePublicKey.from_encoded_point(
                ec_mod.SECP256R1(), server_pub_raw
            )
            shared_secret = client_priv.exchange(ec_mod.ECDH(), server_pub)
            salt = base64.b64decode(salt_b64, validate=True)
            info_str = str(hs.get("hkdf_info") or "").strip()
            info_bytes = info_str.encode("ascii") if info_str else HKDF_INFO
            derived_key = hkdf_sha256(
                shared_secret,
                salt=salt,
                info=info_bytes,
                length=32,
            )
        else:
            session_key_b64 = str(hs.get("session_key") or "").strip()
            if not session_key_b64:
                raise RuntimeError("AES 握手响应缺少 session_key")
            derived_key = base64.b64decode(session_key_b64, validate=True)

        if len(derived_key) != 32:
            raise RuntimeError("AES 会话密钥长度无效")

        ttl = int(hs.get("expires_in") or 7200)
        expires_at = time.monotonic() + max(30, ttl - 30)
        policy = {
            "enabled": bool(hs.get("enabled", False)),
            "enforce_required": bool(hs.get("enforce_required", False)),
            "whitelist_paths": list(hs.get("whitelist_paths") or []),
            "encrypted_paths": list(hs.get("encrypted_paths") or []),
        }

        with self._lock:
            self.key_id = key_id
            self.key_bytes = derived_key
            self.expires_at = expires_at
            self.policy = policy
            self._remember_key_locked(key_id, derived_key)

        return hs

    def _current_key(self) -> tuple[str, bytes]:
        with self._lock:
            if not self.key_id or len(self.key_bytes) != 32:
                raise RuntimeError("AES 会话尚未初始化")
            return self.key_id, self.key_bytes

    def empty_encrypted_headers(self) -> dict[str, str]:
        """Headers for bodyless POST/PUT/PATCH requests under enforced AES policy."""
        key_id, _ = self._current_key()
        return {
            AES_HEADER: "1",
            AES_ACCEPT_HEADER: "1",
            AES_KEY_ID_HEADER: key_id,
        }

    def encrypt_json(self, payload_dict: Any) -> tuple[bytes, dict[str, str]]:
        """Encrypt a JSON-serializable payload into an AES-256-GCM envelope and headers."""
        key_id, key_bytes = self._current_key()
        if isinstance(payload_dict, bytes):
            plaintext = payload_dict
        elif isinstance(payload_dict, str):
            plaintext = payload_dict.encode("utf-8")
        else:
            plaintext = json.dumps(
                payload_dict,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        envelope = encrypt_envelope(plaintext, key_bytes)
        headers = {
            AES_HEADER: "1",
            AES_ACCEPT_HEADER: "1",
            AES_KEY_ID_HEADER: key_id,
            "Content-Type": "application/json",
        }
        return envelope, headers

    def decrypt_response(self, resp: Any) -> Any:
        """Decrypt an AES-encrypted HTTP response JSON body, or parse plaintext JSON."""
        if not is_encrypted_response(resp):
            raw = getattr(resp, "content", b"")
            text = getattr(resp, "text", "")
            if not raw or text in ("", "null"):
                return None
            return resp.json()

        resp_key_id = str(resp.headers.get(AES_KEY_ID_HEADER) or "").strip()
        with self._lock:
            key = self._key_ring.get(resp_key_id) if resp_key_id else None
            if key is None and len(self.key_bytes) == 32:
                key = self.key_bytes
        if key is None:
            raise RuntimeError(
                f"找不到解密响应所需的 AES 会话密钥: {resp_key_id or '<empty>'}"
            )

        plaintext = decrypt_envelope(resp.content, key)
        if not plaintext or plaintext == b"null":
            return None
        return json.loads(plaintext.decode("utf-8"))
