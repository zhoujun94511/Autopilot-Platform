"""AES-256-GCM transport encryption/decryption middleware with ECDH P-256 handshake."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from autopilot_platform.core.aes_policy import (
    AES_ACCEPT_HEADER,
    AES_ALGORITHM,
    AES_HEADER,
    AES_KEY_ID_HEADER,
    AES_VERSION,
    DEFAULT_ENCRYPTED_PATHS,
    HKDF_INFO,
    IMMUTABLE_WHITELIST_PATHS,
    MANDATORY_ENCRYPTED_PATHS,
    MAX_ENCRYPTED_BODY_BYTES,
    MAX_POLICY_ENTRIES,
    MAX_SESSION_KEYS,
    SESSION_KEY_TTL_SECONDS,
    AesPolicySnapshot,
    AesPolicyStore,
    _get_redis_client,
    _get_redis_url,
    get_aes_policy_store,
    is_mandatory_encrypted_path,
    is_whitelisted_path,
    matches_any_pattern,
    parse_path_list,
    should_encrypt_path,
)

logger = logging.getLogger(__name__)
AES_SESSION_KEY_REDIS_PREFIX = "ap:aes:key:"

__all__ = [
    "AES_ACCEPT_HEADER",
    "AES_ALGORITHM",
    "AES_HEADER",
    "AES_KEY_ID_HEADER",
    "AES_VERSION",
    "DEFAULT_ENCRYPTED_PATHS",
    "HKDF_INFO",
    "IMMUTABLE_WHITELIST_PATHS",
    "MANDATORY_ENCRYPTED_PATHS",
    "MAX_ENCRYPTED_BODY_BYTES",
    "MAX_POLICY_ENTRIES",
    "MAX_SESSION_KEYS",
    "SESSION_KEY_TTL_SECONDS",
    "AesPolicySnapshot",
    "AesPolicyStore",
    "AesSessionKeyStore",
    "AesTransportMiddleware",
    "decrypt_json_envelope",
    "encrypt_json_envelope",
    "get_aes_policy_store",
    "get_aes_session_key_store",
    "hkdf_sha256",
    "is_mandatory_encrypted_path",
    "is_whitelisted_path",
    "matches_any_pattern",
    "parse_path_list",
    "should_encrypt_path",
]

_KEY_ID_RE = re.compile(r"^k_[0-9a-f]{20}$")
_CRYPTO_THREAD_THRESHOLD_BYTES = 64 * 1024
_NEG_KEY_CACHE_TTL_SEC = 5.0
_HEADER_ON_VALUES = frozenset({"1", "true", AES_VERSION})
_AES_HEADER_LOWER = AES_HEADER.lower().encode("ascii")
_AES_ACCEPT_HEADER_LOWER = AES_ACCEPT_HEADER.lower().encode("ascii")
_AES_KEY_ID_HEADER_LOWER = AES_KEY_ID_HEADER.lower().encode("ascii")


def hkdf_sha256(
    ikm: bytes,
    *,
    salt: bytes,
    info: bytes = HKDF_INFO,
    length: int = 32,
) -> bytes:
    """RFC 5869 2-step HKDF-SHA256 key derivation."""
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


def encrypt_json_envelope(plaintext_bytes: bytes, key: bytes) -> bytes:
    """Encrypt raw bytes into an AES-256-GCM JSON envelope."""
    if len(key) != 32:
        raise ValueError("AES-256-GCM 密钥必须为 32 字节")
    iv = os.urandom(12)
    ct_with_tag = AESGCM(key).encrypt(iv, plaintext_bytes, None)
    envelope = {
        "alg": AES_ALGORITHM,
        "v": AES_VERSION,
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ct_with_tag).decode("ascii"),
    }
    return json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def decrypt_json_envelope(envelope_bytes: bytes, key: bytes) -> bytes:
    """Decrypt and authenticate an AES-256-GCM JSON envelope."""
    if len(key) != 32:
        raise ValueError("AES-256-GCM 密钥必须为 32 字节")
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
        return AESGCM(key).decrypt(iv, raw_ct, None)
    except (InvalidTag, ValueError) as exc:
        raise ValueError("AES-256-GCM 认证标签校验失败") from exc


def _compute_ecdh_session(client_pub_key_b64: str) -> tuple[bytes, bytes, bytes]:
    """Validate 65-byte uncompressed P-256 point and derive a 32-byte session key via ECDH + HKDF."""
    try:
        raw_pub = base64.b64decode((client_pub_key_b64 or "").strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("client_pub_key 不是合法的 Base64 编码") from exc

    if len(raw_pub) != 65 or raw_pub[0] != 0x04:
        raise ValueError(
            "client_pub_key 必须为 65 字节未压缩 P-256 公钥 (0x04 || X || Y)"
        )

    try:
        client_pub = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), raw_pub
        )
    except ValueError as exc:
        raise ValueError("client_pub_key 不是有效的 P-256 曲线点") from exc

    server_priv = ec.generate_private_key(ec.SECP256R1())
    shared_secret = server_priv.exchange(ec.ECDH(), client_pub)
    salt = os.urandom(32)
    session_key = hkdf_sha256(shared_secret, salt=salt, info=HKDF_INFO, length=32)
    server_pub_bytes = server_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return session_key, server_pub_bytes, salt


class AesSessionKeyStore:
    """Thread-safe bounded LRU session key store supporting ECDH P-256 and compat handshakes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._keys: OrderedDict[str, tuple[bytes, float]] = OrderedDict()
        self._neg_keys: OrderedDict[str, float] = OrderedDict()

    def clear(self) -> None:
        with self._lock:
            self._keys.clear()
            self._neg_keys.clear()

    def _prune_locked(self, now: float) -> None:
        if len(self._keys) < MAX_SESSION_KEYS:
            return
        expired = [k for k, (_, exp) in self._keys.items() if exp <= now]
        for k in expired:
            self._keys.pop(k, None)
        while len(self._keys) >= MAX_SESSION_KEYS:
            self._keys.popitem(last=False)

    def _prune_neg_locked(self, now: float) -> None:
        if len(self._neg_keys) < MAX_SESSION_KEYS:
            return
        expired = [k for k, exp in self._neg_keys.items() if exp <= now]
        for k in expired:
            self._neg_keys.pop(k, None)
        while len(self._neg_keys) >= MAX_SESSION_KEYS:
            self._neg_keys.popitem(last=False)

    def _store_key(self, key_id: str, key_bytes: bytes, ttl: int = SESSION_KEY_TTL_SECONDS) -> None:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self._neg_keys.pop(key_id, None)
            self._keys[key_id] = (key_bytes, now + ttl)
            self._keys.move_to_end(key_id)
        self._store_key_redis(key_id, key_bytes, ttl)

    @staticmethod
    def _store_key_redis(key_id: str, key_bytes: bytes, ttl: int) -> None:
        client = _get_redis_client()
        if client is None:
            return
        try:
            b64 = base64.b64encode(key_bytes).decode("ascii")
            client.set(f"{AES_SESSION_KEY_REDIS_PREFIX}{key_id}", b64, ex=max(1, int(ttl)))
        except Exception as exc:  # noqa: BLE001
            logger.debug("AES session key Redis write failed for %s: %s", key_id, exc)

    @staticmethod
    def _load_key_redis(key_id: str) -> tuple[bytes, int] | None:
        client = _get_redis_client()
        if client is None:
            return None
        redis_key = f"{AES_SESSION_KEY_REDIS_PREFIX}{key_id}"
        try:
            raw = client.get(redis_key)
            if not raw:
                return None
            raw_str = raw.decode("ascii") if isinstance(raw, bytes) else str(raw)
            key_bytes = base64.b64decode(raw_str, validate=True)
            if len(key_bytes) != 32:
                return None
            ttl_rem = SESSION_KEY_TTL_SECONDS
            try:
                raw_ttl = client.ttl(redis_key)
                if isinstance(raw_ttl, int) and raw_ttl > 0:
                    ttl_rem = min(SESSION_KEY_TTL_SECONDS, raw_ttl)
            except Exception:  # noqa: BLE001
                pass
            return key_bytes, ttl_rem
        except Exception as exc:  # noqa: BLE001
            logger.debug("AES session key Redis read failed for %s: %s", key_id, exc)
            return None

    def create_ecdh_session(self, client_pub_key_b64: str) -> dict[str, Any]:
        """Perform ECDH P-256 key agreement + RFC 5869 HKDF-SHA256 derivation."""
        session_key, server_pub_bytes, salt = _compute_ecdh_session(client_pub_key_b64)
        key_id = f"k_{uuid.uuid4().hex[:20]}"
        self._store_key(key_id, session_key, SESSION_KEY_TTL_SECONDS)
        return {
            "key_id": key_id,
            "mode": "ecdh",
            "algorithm": AES_ALGORITHM,
            "version": AES_VERSION,
            "server_pub_key": base64.b64encode(server_pub_bytes).decode("ascii"),
            "hkdf_salt": base64.b64encode(salt).decode("ascii"),
            "hkdf_info": HKDF_INFO.decode("ascii"),
            "expires_in": SESSION_KEY_TTL_SECONDS,
        }

    def create_compat_session(self) -> dict[str, Any]:
        """Issue a random 256-bit session key for compatibility clients."""
        session_key = os.urandom(32)
        key_id = f"k_{uuid.uuid4().hex[:20]}"
        self._store_key(key_id, session_key, SESSION_KEY_TTL_SECONDS)
        return {
            "key_id": key_id,
            "mode": "compat",
            "algorithm": AES_ALGORITHM,
            "version": AES_VERSION,
            "session_key": base64.b64encode(session_key).decode("ascii"),
            "expires_in": SESSION_KEY_TTL_SECONDS,
        }

    def _get_local_key(self, cleaned: str) -> tuple[bytes | None, bool]:
        """Return (key_bytes, is_neg_cached) from local LRU caches without I/O."""
        now = time.time()
        with self._lock:
            entry = self._keys.get(cleaned)
            if entry is not None:
                key_bytes, exp = entry
                if exp <= now:
                    self._keys.pop(cleaned, None)
                else:
                    self._keys.move_to_end(cleaned)
                    return key_bytes, False
            neg_exp = self._neg_keys.get(cleaned)
            if neg_exp is not None:
                if neg_exp <= now:
                    self._neg_keys.pop(cleaned, None)
                else:
                    self._neg_keys.move_to_end(cleaned)
                    return None, True
        return None, False

    def _cache_redis_lookup(
        self,
        cleaned: str,
        loaded: tuple[bytes, int] | None,
    ) -> bytes | None:
        now = time.time()
        if loaded is None:
            with self._lock:
                self._prune_neg_locked(now)
                self._neg_keys[cleaned] = now + _NEG_KEY_CACHE_TTL_SEC
                self._neg_keys.move_to_end(cleaned)
            return None
        key_bytes, ttl_rem = loaded
        with self._lock:
            self._prune_locked(now)
            self._neg_keys.pop(cleaned, None)
            self._keys[cleaned] = (key_bytes, now + ttl_rem)
            self._keys.move_to_end(cleaned)
        return key_bytes

    def get_key(self, key_id: str) -> bytes | None:
        """Look up an active 32-byte session key by key_id (with optional Redis read-through)."""
        cleaned = (key_id or "").strip()
        if not cleaned or not _KEY_ID_RE.match(cleaned):
            return None
        key_bytes, neg_cached = self._get_local_key(cleaned)
        if key_bytes is not None:
            return key_bytes
        if neg_cached or not _get_redis_url():
            return None
        loaded = self._load_key_redis(cleaned)
        return self._cache_redis_lookup(cleaned, loaded)

    async def get_key_async(self, key_id: str) -> bytes | None:
        """Async-safe session key lookup: local LRU fast-path, offloading Redis miss to a thread."""
        cleaned = (key_id or "").strip()
        if not cleaned or not _KEY_ID_RE.match(cleaned):
            return None
        key_bytes, neg_cached = self._get_local_key(cleaned)
        if key_bytes is not None:
            return key_bytes
        if neg_cached or not _get_redis_url():
            return None
        loaded = await asyncio.to_thread(self._load_key_redis, cleaned)
        return self._cache_redis_lookup(cleaned, loaded)


_SESSION_KEY_STORE = AesSessionKeyStore()


def get_aes_session_key_store() -> AesSessionKeyStore:
    """Return the process-wide AES session key store singleton."""
    return _SESSION_KEY_STORE


def _header_flag_enabled(value: str) -> bool:
    return value.strip().lower() in _HEADER_ON_VALUES


async def _send_json_error(
    send: Any,
    status_code: int,
    detail: str,
    code: str,
) -> None:
    payload = json.dumps(
        {"detail": detail, "code": code},
        ensure_ascii=False,
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(payload)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload, "more_body": False})


class AesTransportMiddleware:
    """Pure ASGI middleware implementing configurable AES-256-GCM API transport encryption."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        policy = await get_aes_policy_store().get_policy_async()
        if not policy.enabled:
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        raw_headers: list[tuple[bytes, bytes]] = list(scope.get("headers") or [])
        header_map = {k.lower(): v for k, v in raw_headers}

        enc_hdr = header_map.get(_AES_HEADER_LOWER, b"").decode("latin-1").strip()
        accept_hdr = header_map.get(_AES_ACCEPT_HEADER_LOWER, b"").decode("latin-1").strip()
        key_id_hdr = header_map.get(_AES_KEY_ID_HEADER_LOWER, b"").decode("latin-1").strip()

        req_was_encrypted = _header_flag_enabled(enc_hdr)
        wants_enc_resp = req_was_encrypted or _header_flag_enabled(accept_hdr)

        path = str(scope.get("path", "/"))
        if (
            matches_any_pattern(path, IMMUTABLE_WHITELIST_PATHS)
            or is_whitelisted_path(path, policy)
        ) and not req_was_encrypted:
            await self.app(scope, receive, send)
            return

        key_bytes: bytes | None = (
            await _SESSION_KEY_STORE.get_key_async(key_id_hdr) if key_id_hdr else None
        )

        downstream_scope = scope
        downstream_receive = receive

        if req_was_encrypted:
            if key_bytes is None:
                await _send_json_error(
                    send,
                    400,
                    "无效或已过期的 AES 会话密钥 (X-AP-Key-Id)",
                    "AES_INVALID_KEY",
                )
                return

            chunks: list[bytes] = []
            total_size = 0
            while True:
                msg = await receive()
                if msg.get("type") != "http.request":
                    break
                chunk = msg.get("body", b"")
                if chunk:
                    total_size += len(chunk)
                    if total_size > MAX_ENCRYPTED_BODY_BYTES:
                        await _send_json_error(
                            send,
                            413,
                            "加密请求体超过最大限制",
                            "PAYLOAD_TOO_LARGE",
                        )
                        return
                    chunks.append(chunk)
                if not msg.get("more_body", False):
                    break

            raw_body = b"".join(chunks)
            if raw_body:
                try:
                    if len(raw_body) > _CRYPTO_THREAD_THRESHOLD_BYTES:
                        plaintext = await asyncio.to_thread(
                            decrypt_json_envelope, raw_body, key_bytes
                        )
                    else:
                        plaintext = decrypt_json_envelope(raw_body, key_bytes)
                except ValueError:
                    await _send_json_error(
                        send,
                        400,
                        "AES-256-GCM 请求解密或完整性校验失败",
                        "AES_DECRYPT_FAILED",
                    )
                    return
            else:
                plaintext = b""

            updated_headers = [
                (k, v) for k, v in raw_headers if k.lower() != b"content-length"
            ]
            updated_headers.append(
                (b"content-length", str(len(plaintext)).encode("ascii"))
            )
            if plaintext and b"content-type" not in header_map:
                updated_headers.append((b"content-type", b"application/json"))

            downstream_scope = {**scope, "headers": updated_headers}
            delivered = False

            async def _replay_receive() -> dict[str, Any]:
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {
                        "type": "http.request",
                        "body": plaintext,
                        "more_body": False,
                    }
                return await receive()

            downstream_receive = _replay_receive

        elif (
            policy.enforce_required
            and should_encrypt_path(path, policy)
            and method in ("POST", "PUT", "PATCH")
        ):
            req_ctype = (
                header_map.get(b"content-type", b"").decode("latin-1").strip().lower()
            )
            if not req_ctype.startswith("multipart/form-data"):
                await _send_json_error(
                    send,
                    400,
                    "当前接口要求使用 AES-256-GCM 传输加密",
                    "AES_ENCRYPTION_REQUIRED",
                )
                return

        if not wants_enc_resp or key_bytes is None:
            await self.app(downstream_scope, downstream_receive, send)
            return

        start_message: dict[str, Any] | None = None
        should_encrypt_resp = False
        overflow_rejected = False
        body_chunks: list[bytes] = []
        buffered_bytes = 0

        async def _encrypting_send(message: dict[str, Any]) -> None:
            nonlocal start_message, should_encrypt_resp, overflow_rejected, buffered_bytes
            if overflow_rejected:
                return
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status_code = int(message.get("status", 200))
                resp_headers = list(message.get("headers") or [])
                ctype = ""
                for hdr_k, hdr_v in resp_headers:
                    if hdr_k.lower() == b"content-type":
                        ctype = hdr_v.decode("latin-1").lower()
                        break
                should_encrypt_resp = (
                    method != "HEAD"
                    and status_code >= 200
                    and status_code not in (204, 304)
                    and ctype.startswith("application/json")
                )
                if should_encrypt_resp:
                    start_message = message
                    return
                await send(message)
                return

            if msg_type == "http.response.body" and should_encrypt_resp:
                resp_chunk = message.get("body", b"") or b""
                more_body = bool(message.get("more_body", False))
                buffered_bytes += len(resp_chunk)
                if buffered_bytes > MAX_ENCRYPTED_BODY_BYTES:
                    should_encrypt_resp = False
                    if policy.enforce_required and should_encrypt_path(path, policy):
                        overflow_rejected = True
                        body_chunks.clear()
                        await _send_json_error(
                            send,
                            413,
                            "加密响应体超过最大限制",
                            "PAYLOAD_TOO_LARGE",
                        )
                        return
                    assert start_message is not None
                    await send(start_message)
                    for prev in body_chunks:
                        if prev:
                            await send(
                                {
                                    "type": "http.response.body",
                                    "body": prev,
                                    "more_body": True,
                                }
                            )
                    body_chunks.clear()
                    await send(
                        {
                            "type": "http.response.body",
                            "body": resp_chunk,
                            "more_body": more_body,
                        }
                    )
                    return

                body_chunks.append(resp_chunk)
                if more_body:
                    return
                assert start_message is not None
                assert key_bytes is not None
                raw_resp = b"".join(body_chunks)
                body_chunks.clear()
                if len(raw_resp) > _CRYPTO_THREAD_THRESHOLD_BYTES:
                    encrypted_body = await asyncio.to_thread(
                        encrypt_json_envelope, raw_resp, key_bytes
                    )
                else:
                    encrypted_body = encrypt_json_envelope(raw_resp, key_bytes)
                filtered_headers = [
                    (hk, hv)
                    for hk, hv in (start_message.get("headers") or [])
                    if hk.lower()
                    not in (
                        b"content-length",
                        _AES_HEADER_LOWER,
                        _AES_KEY_ID_HEADER_LOWER,
                    )
                ]
                filtered_headers.extend(
                    [
                        (b"content-length", str(len(encrypted_body)).encode("ascii")),
                        (_AES_HEADER_LOWER, b"1"),
                        (_AES_KEY_ID_HEADER_LOWER, key_id_hdr.encode("latin-1")),
                    ]
                )
                await send({**start_message, "headers": filtered_headers})
                await send(
                    {
                        "type": "http.response.body",
                        "body": encrypted_body,
                        "more_body": False,
                    }
                )
                return

            await send(message)

        await self.app(downstream_scope, downstream_receive, _encrypting_send)
