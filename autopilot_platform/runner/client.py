"""Platform HTTP 客户端。"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from autopilot_platform.core.aes_transport import (
    AES_ACCEPT_HEADER,
    AES_HEADER,
    AES_KEY_ID_HEADER,
    AES_VERSION,
    HKDF_INFO,
    decrypt_json_envelope,
    encrypt_json_envelope,
    hkdf_sha256,
)
from autopilot_platform.core.constants import API_V1_PREFIX, DEFAULT_API_TOKEN
from autopilot_platform.core.http_ssl import httpx_verify
from autopilot_platform.core.schemas import (
    DeviceInfo,
    HeartbeatIn,
    JobOut,
    JobResultIn,
    RunnerRegister,
)

_AES_RETRY_CODES = frozenset({"AES_ENCRYPTION_REQUIRED", "AES_INVALID_KEY"})
_AES_HEADER_ON_VALUES = frozenset({"1", "true", AES_VERSION})
_AES_KEY_RING_MAX = 8


def _is_encrypted_response(r: httpx.Response) -> bool:
    return (r.headers.get(AES_HEADER) or "").strip().lower() in _AES_HEADER_ON_VALUES


def _is_aes_retry_response(r: httpx.Response) -> bool:
    if r.status_code != 400:
        return False
    try:
        body = r.json()
    except (ValueError, TypeError):
        return False
    return isinstance(body, dict) and str(body.get("code") or "").strip() in _AES_RETRY_CODES


class _RunnerAesSession:
    """Lightweight AES-256-GCM client session reusing core.aes_transport primitives."""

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

    def handshake(self, http_client: httpx.Client, url: str) -> dict[str, Any]:
        client_priv = ec.generate_private_key(ec.SECP256R1())
        client_pub_bytes = client_priv.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        resp = http_client.post(
            url,
            json={
                "mode": "ecdh",
                "client_pub_key": base64.b64encode(client_pub_bytes).decode("ascii"),
            },
        )
        _raise_for_status(resp)
        hs = resp.json()
        if not isinstance(hs, dict) or not str(hs.get("key_id") or "").strip():
            raise RuntimeError("AES 握手响应格式无效")

        key_id = str(hs["key_id"]).strip()
        if str(hs.get("mode") or "").strip().lower() == "ecdh" and hs.get("server_pub_key"):
            server_pub_raw = base64.b64decode(str(hs["server_pub_key"]), validate=True)
            server_pub = ec.EllipticCurvePublicKey.from_encoded_point(
                ec.SECP256R1(), server_pub_raw
            )
            shared_secret = client_priv.exchange(ec.ECDH(), server_pub)
            salt = base64.b64decode(str(hs["hkdf_salt"]), validate=True)
            info_str = str(hs.get("hkdf_info") or "").strip()
            info_bytes = info_str.encode("ascii") if info_str else HKDF_INFO
            derived_key = hkdf_sha256(shared_secret, salt=salt, info=info_bytes, length=32)
        else:
            derived_key = base64.b64decode(str(hs["session_key"]), validate=True)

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
            self._key_ring[key_id] = derived_key
            self._key_ring.move_to_end(key_id)
            while len(self._key_ring) > _AES_KEY_RING_MAX:
                self._key_ring.popitem(last=False)
        return hs

    def _current_key(self) -> tuple[str, bytes]:
        with self._lock:
            if not self.key_id or len(self.key_bytes) != 32:
                raise RuntimeError("AES 会话尚未初始化")
            return self.key_id, self.key_bytes

    def empty_encrypted_headers(self) -> dict[str, str]:
        key_id, _ = self._current_key()
        return {
            AES_HEADER: "1",
            AES_ACCEPT_HEADER: "1",
            AES_KEY_ID_HEADER: key_id,
        }

    def encrypt_bytes(self, plaintext: bytes, *, content_type: str | None = None) -> tuple[bytes, dict[str, str]]:
        key_id, key_bytes = self._current_key()
        envelope = encrypt_json_envelope(plaintext, key_bytes)
        hdrs = {
            AES_HEADER: "1",
            AES_ACCEPT_HEADER: "1",
            AES_KEY_ID_HEADER: key_id,
        }
        if content_type:
            hdrs["Content-Type"] = content_type
        return envelope, hdrs

    def encrypt_json(self, payload: Any) -> tuple[bytes, dict[str, str]]:
        plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return self.encrypt_bytes(plaintext, content_type="application/json")

    def decrypt_response_json(self, r: httpx.Response) -> Any:
        if not _is_encrypted_response(r):
            if not r.content or r.text in ("", "null"):
                return None
            return r.json()
        resp_key_id = (r.headers.get(AES_KEY_ID_HEADER) or "").strip()
        with self._lock:
            key = self._key_ring.get(resp_key_id) if resp_key_id else None
            if key is None and len(self.key_bytes) == 32:
                key = self.key_bytes
        if key is None:
            raise RuntimeError(f"找不到解密响应所需的 AES 会话密钥: {resp_key_id or '<empty>'}")
        plaintext = decrypt_json_envelope(r.content, key)
        if not plaintext or plaintext == b"null":
            return None
        return json.loads(plaintext.decode("utf-8"))


def _raise_for_status(
    r: httpx.Response,
    *,
    aes: _RunnerAesSession | None = None,
) -> None:
    """优先抛出后端错误信封中的 message（中文用户文案）。"""
    if r.is_success:
        return
    detail = ""
    try:
        body = aes.decrypt_response_json(r) if aes is not None else r.json()
        if isinstance(body, dict):
            detail = str(body.get("message") or body.get("detail") or "").strip()
    except (ValueError, TypeError, RuntimeError):
        detail = (r.text or "").strip()
    if detail:
        raise httpx.HTTPStatusError(
            detail,
            request=r.request,
            response=r,
        )
    r.raise_for_status()


class PlatformClient:
    def __init__(
        self,
        base_url: str,
        token: str = DEFAULT_API_TOKEN,
        *,
        timeout: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_token = token
        self._client = (
            client
            if client is not None
            else httpx.Client(
                base_url=self.base_url,
                headers={"X-API-Token": token},
                timeout=timeout,
                verify=httpx_verify(),
            )
        )
        self._aes = _RunnerAesSession()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> PlatformClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @staticmethod
    def _url(path: str) -> str:
        return f"{API_V1_PREFIX}{path}"

    def _send_encrypted(
        self,
        method: str,
        url: str,
        *,
        json_body: Any = None,
        content: bytes | None = None,
        params: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> httpx.Response:
        merged_headers = dict(headers or {})
        kwargs: dict[str, Any] = {}
        if params is not None:
            kwargs["params"] = params
        if timeout is not None:
            kwargs["timeout"] = timeout
        if json_body is not None:
            enc_body, enc_headers = self._aes.encrypt_json(json_body)
            merged_headers.update(enc_headers)
            return self._client.request(
                method,
                url,
                content=enc_body,
                headers=merged_headers,
                **kwargs,
            )
        if content is not None:
            enc_body, enc_headers = self._aes.encrypt_bytes(content)
            merged_headers.update(enc_headers)
            return self._client.request(
                method,
                url,
                content=enc_body,
                headers=merged_headers,
                **kwargs,
            )
        merged_headers.update(self._aes.empty_encrypted_headers())
        return self._client.request(
            method,
            url,
            headers=merged_headers,
            **kwargs,
        )

    def _request(
        self,
        method: str,
        url: str,
        *,
        json_body: Any = None,
        content: bytes | None = None,
        params: Any = None,
        headers: dict[str, str] | None = None,
        files: Any = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> httpx.Response:
        method_up = method.upper()
        can_encrypt = method_up in ("POST", "PUT", "PATCH") and files is None
        if can_encrypt and self._aes.is_active:
            r = self._send_encrypted(
                method_up,
                url,
                json_body=json_body,
                content=content,
                params=params,
                headers=headers,
                timeout=timeout,
            )
        else:
            kwargs: dict[str, Any] = {}
            if json_body is not None:
                kwargs["json"] = json_body
            if content is not None:
                kwargs["content"] = content
            if params is not None:
                kwargs["params"] = params
            if headers is not None:
                kwargs["headers"] = headers
            if files is not None:
                kwargs["files"] = files
            if timeout is not None:
                kwargs["timeout"] = timeout
            r = self._client.request(method_up, url, **kwargs)

        if can_encrypt and _is_aes_retry_response(r):
            self._aes.handshake(self._client, self._url("/security/handshake"))
            r = self._send_encrypted(
                method_up,
                url,
                json_body=json_body,
                content=content,
                params=params,
                headers=headers,
                timeout=timeout,
            )
        return r

    def _decode_json(self, r: httpx.Response) -> Any:
        return self._aes.decrypt_response_json(r)

    @staticmethod
    def _claim_params(runner_id: str, claimed_at: datetime | str | None) -> dict[str, str]:
        params = {"runner_id": runner_id}
        if claimed_at:
            params["claimed_at"] = claimed_at.isoformat() if isinstance(claimed_at, datetime) else claimed_at
        return params

    def register(self, body: RunnerRegister) -> dict[str, Any]:
        r = self._request("POST", self._url("/runners/register"), json_body=body.model_dump())
        _raise_for_status(r, aes=self._aes)
        return self._decode_json(r)

    def heartbeat(self, body: HeartbeatIn) -> dict[str, Any]:
        r = self._request(
            "POST",
            self._url("/runners/heartbeat"),
            json_body=body.model_dump(exclude_none=True),
        )
        _raise_for_status(r, aes=self._aes)
        return self._decode_json(r)

    def claim(self, runner_id: str, *, wait_sec: int = 0) -> Optional[JobOut]:
        """领取任务。``wait_sec>0`` 启用服务端长轮询（需 timeout ≥ wait_sec）。"""
        params: dict[str, Any] = {"runner_id": runner_id}
        sec = max(0, min(30, int(wait_sec or 0)))
        timeout: float | httpx.Timeout | None = None
        if sec > 0:
            params["wait_sec"] = sec
            timeout = float(sec) + 10.0
        r = self._request(
            "POST",
            self._url("/jobs/claim"),
            params=params,
            timeout=timeout,
        )
        _raise_for_status(r, aes=self._aes)
        if r.status_code == 204 or not r.content or r.text in ("", "null"):
            return None
        data = self._decode_json(r)
        if data is None:
            return None
        return JobOut.model_validate(data)

    def get_job(self, job_id: str) -> JobOut:
        r = self._request("GET", self._url(f"/jobs/{job_id}"))
        _raise_for_status(r, aes=self._aes)
        return JobOut.model_validate(self._decode_json(r))

    def mark_running(self, job_id: str, runner_id: str, *, claimed_at: datetime | str | None = None) -> JobOut:
        r = self._request(
            "POST",
            self._url(f"/jobs/{job_id}/running"),
            params=self._claim_params(runner_id, claimed_at),
        )
        _raise_for_status(r, aes=self._aes)
        return JobOut.model_validate(self._decode_json(r))

    def nack(self, job_id: str, runner_id: str, *, reason: str = "", claimed_at: datetime | str | None = None) -> JobOut:
        params = self._claim_params(runner_id, claimed_at)
        note = (reason or "").strip()
        if note:
            params["reason"] = note
        r = self._request(
            "POST",
            self._url(f"/jobs/{job_id}/nack"),
            params=params,
        )
        _raise_for_status(r, aes=self._aes)
        return JobOut.model_validate(self._decode_json(r))

    def complete(self, job_id: str, runner_id: str, body: JobResultIn, *, claimed_at: datetime | str | None = None) -> JobOut:
        payload = (
            body.model_dump(mode="json")
            if hasattr(body, "model_dump")
            else body.to_dict()
        )
        r = self._request(
            "POST",
            self._url(f"/jobs/{job_id}/complete"),
            params=self._claim_params(runner_id, claimed_at),
            json_body=payload,
        )
        _raise_for_status(r, aes=self._aes)
        return JobOut.model_validate(self._decode_json(r))

    def upload_report(self, job_id: str, runner_id: str, html_path: str, *, claimed_at: datetime | str | None = None) -> dict[str, Any]:
        p = Path(html_path)
        files = {"file": (p.name or "report.html", p.read_bytes(), "text/html")}
        r = self._request(
            "POST",
            self._url(f"/jobs/{job_id}/report"),
            params=self._claim_params(runner_id, claimed_at),
            files=files,
        )
        _raise_for_status(r, aes=self._aes)
        return self._decode_json(r)

    def upload_result_json(self, job_id: str, runner_id: str, json_path: str, *, claimed_at: datetime | str | None = None) -> dict[str, Any]:
        p = Path(json_path)
        files = {"file": ("result.json", p.read_bytes(), "application/json")}
        r = self._request(
            "POST",
            self._url(f"/jobs/{job_id}/report"),
            params=self._claim_params(runner_id, claimed_at),
            files=files,
        )
        _raise_for_status(r, aes=self._aes)
        return self._decode_json(r)

    def upload_evidence_zip(self, job_id: str, runner_id: str, zip_path: str, *, claimed_at: datetime | str | None = None) -> dict[str, Any]:
        """上传 D3 evidence.zip（内含 reports/evidence/**）。"""
        p = Path(zip_path)
        files = {"file": ("evidence.zip", p.read_bytes(), "application/zip")}
        r = self._request(
            "POST",
            self._url(f"/jobs/{job_id}/report"),
            params=self._claim_params(runner_id, claimed_at),
            files=files,
        )
        _raise_for_status(r, aes=self._aes)
        return self._decode_json(r)

    def append_job_log(
        self,
        job_id: str,
        runner_id: str,
        text: str,
        *,
        replace: bool = False,
        claimed_at: datetime | str | None = None,
    ) -> dict[str, Any]:
        params = self._claim_params(runner_id, claimed_at)
        params["replace"] = "true" if replace else "false"
        r = self._request(
            "POST",
            self._url(f"/jobs/{job_id}/logs"),
            params=params,
            content=(text or "").encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )
        _raise_for_status(r, aes=self._aes)
        if not r.content:
            return {}
        try:
            return self._decode_json(r) or {}
        except ValueError:
            return {}

    def _stream_download_to_dir(
        self,
        url: str,
        dest_dir: str,
        *,
        default_name: str,
        use_content_disposition: bool = False,
        timeout: float = 300.0,
    ) -> Path:
        from urllib.parse import unquote

        root = Path(dest_dir)
        root.mkdir(parents=True, exist_ok=True)
        target_path: Path | None = None
        try:
            with self._client.stream("GET", url, timeout=timeout) as r:
                if not r.is_success:
                    r.read()
                    _raise_for_status(r)
                name = default_name
                if use_content_disposition:
                    cd = r.headers.get("content-disposition") or ""
                    if "filename=" in cd:
                        part = cd.split("filename=", 1)[1].strip().strip("\"'")
                        if part:
                            name = Path(unquote(part)).name or name
                target_path = root / name
                with target_path.open("wb") as fh:
                    for chunk in r.iter_bytes(chunk_size=1024 * 1024):
                        if chunk:
                            fh.write(chunk)
            return target_path
        except BaseException:
            if target_path is not None:
                target_path.unlink(missing_ok=True)
            raise

    def download_artifact(self, artifact_id: str, dest_dir: str) -> str:
        import zipfile
        from autopilot_platform.core.safe_zip import safe_extractall

        zip_path = self._stream_download_to_dir(
            self._url(f"/artifacts/{artifact_id}/download"),
            dest_dir,
            default_name="project.zip",
            timeout=300.0,
        )
        root = Path(dest_dir)
        extract = root / "project"
        extract.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            safe_extractall(zf, extract)
        children = [p for p in extract.iterdir() if not p.name.startswith(".")]
        if len(children) == 1 and children[0].is_dir():
            return str(children[0].resolve())
        return str(extract.resolve())

    def download_app_build(self, build_id: str, dest_dir: str) -> str:
        path = self._stream_download_to_dir(
            self._url(f"/app-builds/{build_id}/download"),
            dest_dir,
            default_name="app.bin",
            use_content_disposition=True,
            timeout=600.0,
        )
        return str(path.resolve())

    # ---- device remote (Platform Web 远控) ----

    def list_remote_commands(self, runner_id: str = "") -> list[dict[str, Any]]:
        params = {}
        if runner_id:
            params["runner_id"] = runner_id
        r = self._request("GET", self._url("/runners/me/remote-commands"), params=params)
        _raise_for_status(r, aes=self._aes)
        data = self._decode_json(r)
        return list(data) if isinstance(data, list) else []

    def list_prewarm_hints(self, runner_id: str = "") -> list[dict[str, Any]]:
        params = {}
        if runner_id:
            params["runner_id"] = runner_id
        r = self._request("GET", self._url("/runners/me/remote-prewarm-hints"), params=params)
        _raise_for_status(r, aes=self._aes)
        data = self._decode_json(r)
        return list(data) if isinstance(data, list) else []

    def post_remote_signaling(
        self, session_id: str, path: str, body: dict[str, Any]
    ) -> None:
        suffix = path if path.startswith("/") else f"/{path}"
        if not suffix.startswith("/"):
            suffix = "/" + suffix
        # path is offer|answer|ice
        kind = suffix.strip("/").split("/")[-1]
        r = self._request(
            "POST",
            self._url(f"/device-remote-sessions/{session_id}/{kind}"),
            json_body=body,
        )
        _raise_for_status(r, aes=self._aes)

    def poll_remote_signaling(self, session_id: str) -> dict[str, Any]:
        r = self._request(
            "GET",
            self._url(f"/device-remote-sessions/{session_id}/signaling-poll"),
        )
        _raise_for_status(r, aes=self._aes)
        data = self._decode_json(r)
        return data if isinstance(data, dict) else {}

    def post_remote_media(self, session_id: str, body: dict[str, Any]) -> None:
        r = self._request(
            "POST",
            self._url(f"/device-remote-sessions/{session_id}/media"),
            json_body=body,
        )
        _raise_for_status(r, aes=self._aes)

    def poll_remote_media(self, session_id: str) -> dict[str, Any]:
        r = self._request(
            "GET",
            self._url(f"/device-remote-sessions/{session_id}/media-poll"),
        )
        _raise_for_status(r, aes=self._aes)
        data = self._decode_json(r)
        return data if isinstance(data, dict) else {}

    def post_remote_device_logs(self, session_id: str, body: dict[str, Any]) -> None:
        r = self._request(
            "POST",
            self._url(f"/device-remote-sessions/{session_id}/logs"),
            json_body=body,
        )
        _raise_for_status(r, aes=self._aes)

    def report_remote_status(
        self,
        session_id: str,
        *,
        status: str,
        error_message: str = "",
        capabilities: list[str] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "status": status,
            "error_message": error_message or "",
            "capabilities": list(capabilities or []),
        }
        r = self._request(
            "POST",
            self._url(f"/device-remote-sessions/{session_id}/runner-status"),
            json_body=payload,
        )
        _raise_for_status(r, aes=self._aes)


def devices_to_payload(devices: list[DeviceInfo]) -> list[dict[str, Any]]:
    return [d.model_dump() for d in devices]
