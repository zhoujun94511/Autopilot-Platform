"""Tests for configurable AES-256-GCM API transport encryption, ECDH/compat handshake, and policy RBAC."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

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
    AesPolicyStore,
    get_aes_policy_store,
    is_mandatory_encrypted_path,
    is_whitelisted_path,
    matches_any_pattern,
    parse_path_list,
    should_encrypt_path,
)
from autopilot_platform.core.aes_transport import (
    decrypt_json_envelope,
    encrypt_json_envelope,
    get_aes_session_key_store,
    hkdf_sha256,
)
from autopilot_platform.platform.api.security import reset_handshake_rate_limit
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import session_factory
from autopilot_platform.platform.core.models import AuditLogRow, UserRow
from autopilot_platform.platform.core.security import create_access_token, hash_password
from autopilot_platform.platform.ops.runtime_config import reload_runtime_config
from sqlalchemy import select


@pytest.fixture()
def app_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_ALLOW_LEGACY_TOKEN_ADMIN", "0")
    monkeypatch.delenv("AP_AES_TRANSPORT_ENABLED", raising=False)
    monkeypatch.delenv("AP_AES_TRANSPORT_ENFORCE_REQUIRED", raising=False)
    monkeypatch.delenv("AP_AES_TRANSPORT_WHITELIST_PATHS", raising=False)
    monkeypatch.delenv("AP_AES_TRANSPORT_ENCRYPTED_PATHS", raising=False)
    monkeypatch.delenv("AP_AES_HANDSHAKE_RATE_LIMIT", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("MC_REDIS_URL", raising=False)

    reload_runtime_config()
    policy_store = get_aes_policy_store()
    key_store = get_aes_session_key_store()
    policy_store.reset_from_env()
    key_store.clear()
    reset_handshake_rate_limit()

    db_path = tmp_path / "test_aes_transport.db"
    app = create_app(database_url=f"sqlite:///{db_path}")

    factory = session_factory()
    assert factory is not None
    with factory() as db:
        admin = UserRow(
            username="aes_admin",
            password_hash=hash_password("AdminPass123!"),
            role="admin",
        )
        operator = UserRow(
            username="aes_operator",
            password_hash=hash_password("OperPass123!"),
            role="operator",
        )
        db.add_all([admin, operator])
        db.commit()
        admin_token = create_access_token(
            sub=str(admin.id), username=admin.username, role=admin.role
        )
        operator_token = create_access_token(
            sub=str(operator.id), username=operator.username, role=operator.role
        )

    client = TestClient(app)
    try:
        yield {
            "client": client,
            "app": app,
            "admin_headers": {"Authorization": f"Bearer {admin_token}"},
            "operator_headers": {"Authorization": f"Bearer {operator_token}"},
        }
    finally:
        policy_store.reset_from_env()
        key_store.clear()
        reset_handshake_rate_limit()
        reload_runtime_config()


def test_policy_matching_immutable_whitelist_and_mandatory_protection(
    app_ctx: dict[str, Any],
) -> None:
    store = get_aes_policy_store()
    assert parse_path_list("/api/v1/a/, /api/v1/a, /api/v1/b/*") == [
        "/api/v1/a",
        "/api/v1/b/*",
    ]
    assert matches_any_pattern("/api/v1/jobs/j123/logs/stream", IMMUTABLE_WHITELIST_PATHS)
    assert matches_any_pattern("/healthz", IMMUTABLE_WHITELIST_PATHS)
    assert matches_any_pattern("/api/v1/jobs/j123/report", IMMUTABLE_WHITELIST_PATHS)
    assert is_mandatory_encrypted_path("/api/v1/auth/login")
    assert is_mandatory_encrypted_path("/api/v1/auth/users/u-1")
    assert is_mandatory_encrypted_path("/api/v1/invites/tok-1/register")
    assert is_mandatory_encrypted_path("/api/v1/auth/ide-handoff/consume")
    assert is_mandatory_encrypted_path("/api/v1/tokens/")

    # Disabled by default -> everything whitelisted, nothing required
    default_pol = store.get_policy()
    assert default_pol.enabled is False
    assert default_pol.enforce_required is False
    for p in DEFAULT_ENCRYPTED_PATHS:
        assert p in default_pol.encrypted_paths
    assert is_whitelisted_path("/api/v1/auth/login", default_pol) is True
    assert should_encrypt_path("/api/v1/auth/login", default_pol) is False

    # Enable and set custom whitelist: immutable whitelist must be preserved
    updated = store.update_policy(
        enabled=True,
        whitelist_paths=["/api/v1/custom/open"],
        encrypted_paths=["/api/v1/custom/secret"],
    )
    for imm in IMMUTABLE_WHITELIST_PATHS:
        assert imm in updated.whitelist_paths
    assert "/api/v1/custom/open" in updated.whitelist_paths
    for mand in MANDATORY_ENCRYPTED_PATHS:
        assert mand in updated.encrypted_paths
    assert "/api/v1/custom/secret" in updated.encrypted_paths

    assert is_whitelisted_path("/api/v1/custom/open", updated) is True
    assert should_encrypt_path("/api/v1/custom/open", updated) is False
    assert should_encrypt_path("/api/v1/custom/secret", updated) is True
    assert should_encrypt_path("/api/v1/auth/login", updated) is True

    # Mandatory auth paths cannot be whitelisted directly or via wildcard
    with pytest.raises(ValueError):
        store.update_policy(whitelist_paths=["/api/v1/auth/login"])
    with pytest.raises(ValueError):
        store.update_policy(whitelist_paths=["/api/v1/auth/*"])

    # Invalid paths via admin PUT -> 422
    client: TestClient = app_ctx["client"]
    admin_headers: dict[str, str] = app_ctx["admin_headers"]

    resp_bad_prefix = client.put(
        "/api/v1/security/aes-whitelist",
        headers=admin_headers,
        json={"whitelist_paths": ["no-leading-slash"]},
    )
    assert resp_bad_prefix.status_code == 422

    resp_bad_space = client.put(
        "/api/v1/security/aes-whitelist",
        headers=admin_headers,
        json={"encrypted_paths": ["/api/v1/has space"]},
    )
    assert resp_bad_space.status_code == 422

    resp_mandatory_wl = client.put(
        "/api/v1/security/aes-whitelist",
        headers=admin_headers,
        json={"whitelist_paths": ["/api/v1/tokens"]},
    )
    assert resp_mandatory_wl.status_code == 422


def test_ecdh_p256_handshake_and_encrypted_roundtrip(app_ctx: dict[str, Any]) -> None:
    client: TestClient = app_ctx["client"]
    admin_headers: dict[str, str] = app_ctx["admin_headers"]

    # Enable AES transport encryption via admin API
    enable_resp = client.put(
        "/api/v1/security/aes-whitelist",
        headers=admin_headers,
        json={"enabled": True, "enforce_required": False},
    )
    assert enable_resp.status_code == 200
    assert enable_resp.json()["enabled"] is True

    # Client generates ephemeral P-256 keypair
    client_priv = ec.generate_private_key(ec.SECP256R1())
    client_pub_bytes = client_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    assert len(client_pub_bytes) == 65 and client_pub_bytes[0] == 0x04

    hs_resp = client.post(
        "/api/v1/security/handshake",
        json={
            "mode": "ecdh",
            "client_pub_key": base64.b64encode(client_pub_bytes).decode("ascii"),
        },
    )
    assert hs_resp.status_code == 200
    hs = hs_resp.json()
    assert hs["mode"] == "ecdh"
    assert hs["algorithm"] == AES_ALGORITHM
    assert hs["version"] == AES_VERSION
    assert hs["enabled"] is True
    assert hs["key_id"].startswith("k_")

    # Derive identical 32-byte session key on client side via ECDH + HKDF-SHA256
    server_pub_raw = base64.b64decode(hs["server_pub_key"])
    server_pub = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), server_pub_raw
    )
    shared_secret = client_priv.exchange(ec.ECDH(), server_pub)
    salt = base64.b64decode(hs["hkdf_salt"])
    derived_key = hkdf_sha256(shared_secret, salt=salt, info=HKDF_INFO, length=32)
    assert derived_key == get_aes_session_key_store().get_key(hs["key_id"])

    # Send encrypted POST /api/v1/auth/login and decrypt encrypted JSON response
    login_plain = json.dumps(
        {"username": "aes_admin", "password": "AdminPass123!"}
    ).encode("utf-8")
    encrypted_req = encrypt_json_envelope(login_plain, derived_key)

    resp = client.post(
        "/api/v1/auth/login",
        content=encrypted_req,
        headers={
            "Content-Type": "application/json",
            AES_HEADER: "1",
            AES_ACCEPT_HEADER: "1",
            AES_KEY_ID_HEADER: hs["key_id"],
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get(AES_HEADER) == "1"
    assert resp.headers.get(AES_KEY_ID_HEADER) == hs["key_id"]

    decrypted_bytes = decrypt_json_envelope(resp.content, derived_key)
    decrypted_payload = json.loads(decrypted_bytes.decode("utf-8"))
    assert "access_token" in decrypted_payload
    assert decrypted_payload["user"]["username"] == "aes_admin"


def test_compat_handshake_and_middleware_end_to_end(app_ctx: dict[str, Any]) -> None:
    client: TestClient = app_ctx["client"]
    admin_headers: dict[str, str] = app_ctx["admin_headers"]

    # Enable AES transport via admin PUT
    res = client.put(
        "/api/v1/security/aes-whitelist",
        headers=admin_headers,
        json={"enabled": True},
    )
    assert res.status_code == 200

    # Compat handshake
    hs_resp = client.post("/api/v1/security/handshake", json={"mode": "compat"})
    assert hs_resp.status_code == 200
    hs = hs_resp.json()
    assert hs["mode"] == "compat"
    session_key = base64.b64decode(hs["session_key"])
    assert len(session_key) == 32
    key_id = hs["key_id"]

    # Send encrypted PUT /api/v1/security/aes-whitelist with X-AP-Encrypted: 1 & X-AP-Accept-Encrypted: 1
    body_plain = json.dumps(
        {"enabled": True, "whitelist_paths": ["/api/v1/public/bootstrap"]}
    ).encode("utf-8")
    enc_body = encrypt_json_envelope(body_plain, session_key)

    enc_resp = client.put(
        "/api/v1/security/aes-whitelist",
        content=enc_body,
        headers={
            **admin_headers,
            "Content-Type": "application/json",
            AES_HEADER: "1",
            AES_ACCEPT_HEADER: "1",
            AES_KEY_ID_HEADER: key_id,
        },
    )
    assert enc_resp.status_code == 200
    assert enc_resp.headers.get(AES_HEADER) == "1"
    assert enc_resp.headers.get(AES_KEY_ID_HEADER) == key_id

    decrypted = json.loads(decrypt_json_envelope(enc_resp.content, session_key).decode("utf-8"))
    assert decrypted["enabled"] is True
    assert "/api/v1/public/bootstrap" in decrypted["whitelist_paths"]

    # Invalid key id or tampered ciphertext -> 400
    bad_key_resp = client.post(
        "/api/v1/auth/login",
        content=enc_body,
        headers={
            "Content-Type": "application/json",
            AES_HEADER: "1",
            AES_KEY_ID_HEADER: "k_00000000000000000000",
        },
    )
    assert bad_key_resp.status_code == 400

    bad_env_resp = client.post(
        "/api/v1/auth/login",
        content=b'{"alg":"AES-256-GCM","v":"aes-256-gcm-v1","iv":"AAAA","ct":"BBBB"}',
        headers={
            "Content-Type": "application/json",
            AES_HEADER: "1",
            AES_KEY_ID_HEADER: key_id,
        },
    )
    assert bad_env_resp.status_code == 400


def test_enforce_required_rejects_plaintext_and_allows_whitelist(
    app_ctx: dict[str, Any],
) -> None:
    client: TestClient = app_ctx["client"]
    admin_headers: dict[str, str] = app_ctx["admin_headers"]

    # Enable + enforce_required
    res = client.put(
        "/api/v1/security/aes-whitelist",
        headers=admin_headers,
        json={"enabled": True, "enforce_required": True},
    )
    assert res.status_code == 200
    assert res.json()["enforce_required"] is True

    # Plaintext POST to mandatory encrypted path -> 400
    plain_login = client.post(
        "/api/v1/auth/login",
        json={"username": "aes_admin", "password": "AdminPass123!"},
    )
    assert plain_login.status_code == 400
    assert "AES-256-GCM" in plain_login.json()["detail"]

    # Whitelisted paths remain accessible in plaintext
    policy_resp = client.get("/api/v1/security/crypto-policy")
    assert policy_resp.status_code == 200
    assert policy_resp.json()["enforce_required"] is True

    hs_resp = client.post("/api/v1/security/handshake", json={"mode": "compat"})
    assert hs_resp.status_code == 200


def test_enforce_required_allows_multipart_form_data_passthrough(
    app_ctx: dict[str, Any],
) -> None:
    client: TestClient = app_ctx["client"]
    admin_headers: dict[str, str] = app_ctx["admin_headers"]

    # Enable AES + enforce_required on /api/v1/artifacts (and /api/v1/jobs/*)
    res = client.put(
        "/api/v1/security/aes-whitelist",
        headers=admin_headers,
        json={
            "enabled": True,
            "enforce_required": True,
            "encrypted_paths": ["/api/v1/artifacts", "/api/v1/jobs/*"],
        },
    )
    assert res.status_code == 200

    # Plaintext JSON POST to an encrypted path is still rejected with 400 AES_ENCRYPTION_REQUIRED
    json_resp = client.post(
        "/api/v1/artifacts",
        headers=admin_headers,
        json={"name": "not-encrypted"},
    )
    assert json_resp.status_code == 400
    assert json_resp.json().get("code") == "AES_ENCRYPTION_REQUIRED"

    # Plaintext multipart/form-data upload bypasses enforce_required rejection
    mp_resp = client.post(
        "/api/v1/artifacts",
        headers=admin_headers,
        files={"file": ("demo.zip", b"PK\x05\x06" + b"\x00" * 18, "application/zip")},
    )
    assert mp_resp.status_code != 400 or mp_resp.json().get("code") != "AES_ENCRYPTION_REQUIRED"


def test_admin_rbac_for_aes_whitelist_endpoints(app_ctx: dict[str, Any]) -> None:
    client: TestClient = app_ctx["client"]
    admin_headers: dict[str, str] = app_ctx["admin_headers"]
    operator_headers: dict[str, str] = app_ctx["operator_headers"]

    # Public crypto-policy works without auth
    pub = client.get("/api/v1/security/crypto-policy")
    assert pub.status_code == 200
    assert pub.json()["algorithm"] == AES_ALGORITHM

    # Unauthenticated -> 401
    assert client.get("/api/v1/security/aes-whitelist").status_code == 401
    assert (
        client.put("/api/v1/security/aes-whitelist", json={"enabled": True}).status_code
        == 401
    )

    # Non-admin (operator) -> 403
    assert (
        client.get("/api/v1/security/aes-whitelist", headers=operator_headers).status_code
        == 403
    )
    assert (
        client.put(
            "/api/v1/security/aes-whitelist",
            headers=operator_headers,
            json={"enabled": True},
        ).status_code
        == 403
    )

    # Admin -> 200
    get_admin = client.get("/api/v1/security/aes-whitelist", headers=admin_headers)
    assert get_admin.status_code == 200
    body = get_admin.json()
    assert "immutable_whitelist_paths" in body
    assert "mandatory_encrypted_paths" in body

    put_admin = client.put(
        "/api/v1/security/aes-whitelist",
        headers=admin_headers,
        json={"enabled": True},
    )
    assert put_admin.status_code == 200
    assert put_admin.json()["enabled"] is True


def test_handshake_rate_limit_returns_429(
    app_ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    client: TestClient = app_ctx["client"]
    monkeypatch.setenv("AP_AES_HANDSHAKE_RATE_LIMIT", "3")
    reset_handshake_rate_limit()

    for _ in range(3):
        resp = client.post("/api/v1/security/handshake", json={"mode": "compat"})
        assert resp.status_code == 200

    blocked = client.post("/api/v1/security/handshake", json={"mode": "compat"})
    assert blocked.status_code == 429


def test_policy_persistence_roundtrip(app_ctx: dict[str, Any]) -> None:
    store = get_aes_policy_store()
    saved = store.update_policy(
        enabled=True,
        enforce_required=True,
        whitelist_paths=["/api/v1/custom/persisted"],
        encrypted_paths=["/api/v1/custom/secret-area"],
    )
    assert saved.enabled is True
    assert saved.enforce_required is True

    # Reload runtime_config cache and construct a fresh AesPolicyStore instance
    reload_runtime_config()
    fresh_store = AesPolicyStore()
    loaded = fresh_store.get_policy()
    assert loaded.enabled is True
    assert loaded.enforce_required is True
    assert "/api/v1/custom/persisted" in loaded.whitelist_paths
    assert "/api/v1/custom/secret-area" in loaded.encrypted_paths


def test_admin_aes_whitelist_update_writes_audit_log(app_ctx: dict[str, Any]) -> None:
    client: TestClient = app_ctx["client"]
    admin_headers: dict[str, str] = app_ctx["admin_headers"]

    resp = client.put(
        "/api/v1/security/aes-whitelist",
        headers=admin_headers,
        json={
            "enabled": True,
            "enforce_required": True,
            "whitelist_paths": ["/api/v1/audit-open"],
            "encrypted_paths": ["/api/v1/audit-secret"],
        },
    )
    assert resp.status_code == 200
    body = resp.json()

    factory = session_factory()
    assert factory is not None
    with factory() as db:
        rows = db.scalars(
            select(AuditLogRow)
            .where(AuditLogRow.action == "security.aes_whitelist_update")
            .order_by(AuditLogRow.created_at.desc())
        ).all()
        assert len(rows) >= 1
        entry = rows[0]
        assert entry.actor == "aes_admin"
        assert entry.resource_type == "aes_policy"
        detail = json.loads(entry.detail)
        assert detail["actor_username"] == "aes_admin"
        assert detail["enabled"] is True
        assert detail["enforce_required"] is True
        assert detail["whitelist_count"] == len(body["whitelist_paths"])
        assert detail["encrypted_count"] == len(body["encrypted_paths"])
