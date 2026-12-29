"""TURN/STUN 最小健康探针（RFC 5389 Binding request，支持 UDP / TCP / TLS）。"""

from __future__ import annotations

import os
import socket
import ssl
import struct
from urllib.parse import parse_qs, urlsplit

from ..core.settings import turn_enabled, turn_urls

_MAGIC_COOKIE = 0x2112A442
_SUPPORTED_SCHEMES = ("turns:", "stuns:", "turn:", "stun:")


def _parse_turn_url(url: str) -> tuple[str, str, int]:
    """Parse a STUN/TURN URL into ``(transport, host, port)``.

    ``transport`` is one of ``"tls"``, ``"tcp"``, or ``"udp"``.
    """
    raw = (url or "").strip()
    lower = raw.lower()
    if lower.startswith(("turns:", "stuns:")):
        scheme_end = raw.index(":") + 1
        rest = raw[scheme_end:].lstrip("/")
        normalized = f"tcp://{rest}"
        default_port = 5349
        transport = "tls"
    elif lower.startswith(("turn:", "stun:")):
        scheme_end = raw.index(":") + 1
        rest = raw[scheme_end:].lstrip("/")
        normalized = f"udp://{rest}"
        default_port = 3478
        transport = "udp"
    else:
        raise ValueError(f"不支持的 STUN/TURN URL: {raw}")

    parts = urlsplit(normalized)
    if not parts.hostname:
        raise ValueError("TURN URL 缺少主机名")

    if transport == "udp" and parts.query:
        qs = parse_qs(parts.query)
        transports = [v.strip().lower() for v in qs.get("transport", []) if v.strip()]
        if "tcp" in transports:
            transport = "tcp"

    return transport, parts.hostname, int(parts.port or default_port)


def _host_port(url: str) -> tuple[str, int]:
    _transport, host, port = _parse_turn_url(url)
    return host, port


def _build_stun_binding_request() -> tuple[bytes, bytes]:
    transaction_id = os.urandom(12)
    request = struct.pack("!HHI12s", 0x0001, 0, _MAGIC_COOKIE, transaction_id)
    return request, transaction_id


def _validate_stun_binding_response(response: bytes, transaction_id: bytes) -> None:
    if len(response) < 20:
        raise OSError("STUN response too short")
    msg_type, _length, cookie, response_tx = struct.unpack(
        "!HHI12s", response[:20]
    )
    if msg_type != 0x0101 or cookie != _MAGIC_COOKIE or response_tx != transaction_id:
        raise OSError("invalid STUN binding response")


def _recv_stun_response(sock: socket.socket) -> bytes:
    buf = b""
    while len(buf) < 20:
        chunk = sock.recv(2048)
        if not chunk:
            break
        buf += chunk
    return buf


def _probe_tcp_or_tls_turn(
    host: str,
    port: int,
    *,
    use_tls: bool,
    timeout_s: float = 2.0,
) -> dict[str, object]:
    """Probe a TURN/STUN endpoint over TCP or TLS with an RFC 5389 Binding Request."""
    transport = "tls" if use_tls else "tcp"
    request, transaction_id = _build_stun_binding_request()
    try:
        with socket.create_connection((host, port), timeout=timeout_s) as raw_sock:
            raw_sock.settimeout(timeout_s)
            if use_tls:
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
                    tls_sock.settimeout(timeout_s)
                    tls_sock.sendall(request)
                    response = _recv_stun_response(tls_sock)
            else:
                raw_sock.sendall(request)
                response = _recv_stun_response(raw_sock)
        _validate_stun_binding_response(response, transaction_id)
        return {
            "enabled": True,
            "status": "ok",
            "transport": transport,
            "host": host,
            "port": port,
        }
    except (OSError, ValueError) as exc:
        return {
            "enabled": True,
            "status": "failed",
            "transport": transport,
            "host": host,
            "port": port,
            "error": str(exc),
        }


def probe_turn_health(timeout: float = 2.0) -> dict[str, object]:
    if not turn_enabled():
        return {"enabled": False, "status": "disabled"}
    candidate = next(
        (
            item
            for item in turn_urls()
            if item.strip().lower().startswith(_SUPPORTED_SCHEMES)
        ),
        "",
    )
    if not candidate:
        return {
            "enabled": True,
            "status": "failed",
            "error": "没有可探测的 STUN/TURN URL",
        }
    try:
        transport, host, port = _parse_turn_url(candidate)
    except ValueError as exc:
        return {
            "enabled": True,
            "status": "failed",
            "error": str(exc),
        }

    if transport in ("tls", "tcp"):
        return _probe_tcp_or_tls_turn(
            host,
            port,
            use_tls=(transport == "tls"),
            timeout_s=timeout,
        )

    request, transaction_id = _build_stun_binding_request()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(request, (host, port))
            response, _peer = sock.recvfrom(2048)
        _validate_stun_binding_response(response, transaction_id)
        return {
            "enabled": True,
            "status": "ok",
            "transport": "udp",
            "host": host,
            "port": port,
        }
    except (OSError, ValueError) as exc:
        return {
            "enabled": True,
            "status": "failed",
            "transport": "udp",
            "host": host,
            "port": port,
            "error": str(exc),
        }


check_turn_health = probe_turn_health
