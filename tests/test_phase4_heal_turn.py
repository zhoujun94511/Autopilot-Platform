"""Phase 4 tests: Self-Healing Locator Approval Queue & TURN TCP/TLS Probe."""

from __future__ import annotations

import socket
import ssl
import struct
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import session_factory
from autopilot_platform.platform.core.models import (
    AuditLogRow,
    OrganizationMemberRow,
    OrganizationRow,
    ProjectMemberRow,
    ProjectRow,
    UserRow,
    new_id,
)
from autopilot_platform.platform.core.security import create_access_token, hash_password
from autopilot_platform.platform.ops import turn_health
from autopilot_platform.platform.services.intent import heal_approval


@pytest.fixture()
def app_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    db_path = tmp_path / "test_phase4_heal.db"
    app = create_app(database_url=f"sqlite:///{db_path}")
    client = TestClient(app)
    yield client, app


def _seed_rbac_context() -> dict[str, Any]:
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        admin = UserRow(
            username="heal_admin",
            password_hash=hash_password("Pass1234!"),
            role="admin",
        )
        alice = UserRow(
            username="heal_alice",
            password_hash=hash_password("Pass1234!"),
            role="operator",
        )
        viewer = UserRow(
            username="heal_viewer",
            password_hash=hash_password("Pass1234!"),
            role="operator",
        )
        bob = UserRow(
            username="heal_bob",
            password_hash=hash_password("Pass1234!"),
            role="operator",
        )
        db.add_all([admin, alice, viewer, bob])
        db.flush()

        org_a = OrganizationRow(id=new_id(), name="HealOrgA", created_by=admin.username)
        org_b = OrganizationRow(id=new_id(), name="HealOrgB", created_by=admin.username)
        db.add_all([org_a, org_b])
        db.flush()

        db.add_all(
            [
                OrganizationMemberRow(org_id=org_a.id, user_id=alice.id, role="member"),
                OrganizationMemberRow(org_id=org_a.id, user_id=viewer.id, role="member"),
                OrganizationMemberRow(org_id=org_b.id, user_id=bob.id, role="member"),
            ]
        )

        proj_a = ProjectRow(
            id=new_id(), name="HealProjA", owner_user_id=alice.id, org_id=org_a.id
        )
        proj_b = ProjectRow(
            id=new_id(), name="HealProjB", owner_user_id=bob.id, org_id=org_b.id
        )
        db.add_all([proj_a, proj_b])
        db.flush()

        db.add_all(
            [
                ProjectMemberRow(project_id=proj_a.id, user_id=alice.id, role="owner"),
                ProjectMemberRow(project_id=proj_a.id, user_id=viewer.id, role="viewer"),
                ProjectMemberRow(project_id=proj_b.id, user_id=bob.id, role="owner"),
            ]
        )
        db.commit()

        return {
            "proj_a_id": proj_a.id,
            "proj_b_id": proj_b.id,
            "admin_jwt": create_access_token(
                sub=admin.id, username=admin.username, role="admin"
            ),
            "alice_jwt": create_access_token(
                sub=alice.id, username=alice.username, role="operator"
            ),
            "viewer_jwt": create_access_token(
                sub=viewer.id, username=viewer.username, role="operator"
            ),
            "bob_jwt": create_access_token(
                sub=bob.id, username=bob.username, role="operator"
            ),
        }


# ---------------------------------------------------------------------------
# 1. Self-Healing Locator Approval Queue Tests
# ---------------------------------------------------------------------------


def test_heal_proposal_lifecycle_and_audit(app_client) -> None:
    client, _ = app_client
    ctx = _seed_rbac_context()
    alice_hdr = {"Authorization": f"Bearer {ctx['alice_jwt']}"}

    # Submit two proposals in Project A
    r1 = client.post(
        "/api/v1/intent/heals",
        headers=alice_hdr,
        json={
            "project_id": ctx["proj_a_id"],
            "case_name": "login_flow",
            "intent_id": "tap_submit_btn",
            "old_locator": "id=btn_login_old",
            "new_locator": "id=btn_login_v2",
            "confidence": 0.92,
            "job_id": "job-101",
        },
    )
    assert r1.status_code == 201, r1.text
    p1 = r1.json()
    assert p1["status"] == "pending"
    assert p1["submitted_by"] == "heal_alice"
    assert p1["reviewed_at"] is None
    assert p1["confidence"] == pytest.approx(0.92)

    r2 = client.post(
        "/api/v1/intent/heals",
        headers=alice_hdr,
        json={
            "project_id": ctx["proj_a_id"],
            "case_name": "checkout_flow",
            "intent_id": "tap_pay",
            "old_locator": "text=Pay",
            "new_locator": "text=Pay Now",
            "confidence": 0.78,
            "job_id": "job-102",
        },
    )
    assert r2.status_code == 201
    p2 = r2.json()

    # List pending proposals
    r_list = client.get(
        "/api/v1/intent/heals",
        headers=alice_hdr,
        params={"project_id": ctx["proj_a_id"], "status": "pending"},
    )
    assert r_list.status_code == 200
    data = r_list.json()
    assert data["total"] == 2
    assert {item["id"] for item in data["items"]} == {p1["id"], p2["id"]}

    # Approve p1
    r_approve = client.post(
        f"/api/v1/intent/heals/{p1['id']}/approve",
        headers=alice_hdr,
        json={"note": "verified on staging"},
    )
    assert r_approve.status_code == 200, r_approve.text
    approved = r_approve.json()
    assert approved["status"] == "approved"
    assert approved["reviewed_by"] == "heal_alice"
    assert approved["review_note"] == "verified on staging"
    assert approved["reviewed_at"] is not None

    # Reject p2
    r_reject = client.post(
        f"/api/v1/intent/heals/{p2['id']}/reject",
        headers=alice_hdr,
        json={"note": "ambiguous text selector"},
    )
    assert r_reject.status_code == 200, r_reject.text
    rejected = r_reject.json()
    assert rejected["status"] == "rejected"
    assert rejected["reviewed_by"] == "heal_alice"
    assert rejected["review_note"] == "ambiguous text selector"

    # Filter by status
    r_approved = client.get(
        "/api/v1/intent/heals",
        headers=alice_hdr,
        params={"project_id": ctx["proj_a_id"], "status": "approved"},
    )
    assert r_approved.status_code == 200
    assert [i["id"] for i in r_approved.json()["items"]] == [p1["id"]]

    r_rejected = client.get(
        "/api/v1/intent/heals",
        headers=alice_hdr,
        params={"project_id": ctx["proj_a_id"], "status": "rejected"},
    )
    assert r_rejected.status_code == 200
    assert [i["id"] for i in r_rejected.json()["items"]] == [p2["id"]]

    # Verify audit log entries were written
    factory = session_factory()
    assert factory is not None
    with factory() as db:
        audits = db.scalars(
            select(AuditLogRow).where(AuditLogRow.resource_type == "intent_heal")
        ).all()
        actions = {(row.resource_id, row.action, row.actor) for row in audits}
        assert (p1["id"], "intent_heal.approve", "heal_alice") in actions
        assert (p2["id"], "intent_heal.reject", "heal_alice") in actions


def test_heal_proposal_rbac_isolation_and_state_guard(app_client) -> None:
    client, _ = app_client
    ctx = _seed_rbac_context()
    alice_hdr = {"Authorization": f"Bearer {ctx['alice_jwt']}"}
    viewer_hdr = {"Authorization": f"Bearer {ctx['viewer_jwt']}"}
    bob_hdr = {"Authorization": f"Bearer {ctx['bob_jwt']}"}
    admin_hdr = {"Authorization": f"Bearer {ctx['admin_jwt']}"}

    # Viewer cannot submit to Project A
    r_viewer_post = client.post(
        "/api/v1/intent/heals",
        headers=viewer_hdr,
        json={
            "project_id": ctx["proj_a_id"],
            "case_name": "c1",
            "old_locator": "a",
            "new_locator": "b",
        },
    )
    assert r_viewer_post.status_code == 403

    # Bob cannot submit to Project A
    r_bob_post = client.post(
        "/api/v1/intent/heals",
        headers=bob_hdr,
        json={
            "project_id": ctx["proj_a_id"],
            "case_name": "c1",
            "old_locator": "a",
            "new_locator": "b",
        },
    )
    assert r_bob_post.status_code == 403

    # Alice submits in Project A; Bob submits in Project B
    p_a = client.post(
        "/api/v1/intent/heals",
        headers=alice_hdr,
        json={
            "project_id": ctx["proj_a_id"],
            "case_name": "case_a",
            "old_locator": "old_a",
            "new_locator": "new_a",
            "confidence": 0.9,
        },
    ).json()
    p_b = client.post(
        "/api/v1/intent/heals",
        headers=bob_hdr,
        json={
            "project_id": ctx["proj_b_id"],
            "case_name": "case_b",
            "old_locator": "old_b",
            "new_locator": "new_b",
            "confidence": 0.85,
        },
    ).json()

    # Viewer CAN read Project A proposals
    r_viewer_list = client.get(
        "/api/v1/intent/heals",
        headers=viewer_hdr,
        params={"project_id": ctx["proj_a_id"]},
    )
    assert r_viewer_list.status_code == 200
    assert [i["id"] for i in r_viewer_list.json()["items"]] == [p_a["id"]]

    # Bob CANNOT read Project A proposals
    r_bob_proj_a = client.get(
        "/api/v1/intent/heals",
        headers=bob_hdr,
        params={"project_id": ctx["proj_a_id"]},
    )
    assert r_bob_proj_a.status_code == 403

    # Unfiltered list isolates by visible projects
    r_bob_all = client.get("/api/v1/intent/heals", headers=bob_hdr)
    assert r_bob_all.status_code == 200
    assert [i["id"] for i in r_bob_all.json()["items"]] == [p_b["id"]]

    r_admin_all = client.get("/api/v1/intent/heals", headers=admin_hdr)
    assert r_admin_all.status_code == 200
    assert {i["id"] for i in r_admin_all.json()["items"]} == {p_a["id"], p_b["id"]}

    # Viewer and Bob CANNOT approve Project A proposal
    assert (
        client.post(f"/api/v1/intent/heals/{p_a['id']}/approve", headers=viewer_hdr).status_code
        == 403
    )
    assert (
        client.post(f"/api/v1/intent/heals/{p_a['id']}/approve", headers=bob_hdr).status_code
        == 403
    )

    # Approve once succeeds; second approve or reject fails with 409 Conflict
    assert (
        client.post(f"/api/v1/intent/heals/{p_a['id']}/approve", headers=alice_hdr).status_code
        == 200
    )
    assert (
        client.post(f"/api/v1/intent/heals/{p_a['id']}/approve", headers=alice_hdr).status_code
        == 409
    )
    assert (
        client.post(f"/api/v1/intent/heals/{p_a['id']}/reject", headers=alice_hdr).status_code
        == 409
    )

    # Service-level LookupError & ValueError checks
    with pytest.raises(LookupError):
        heal_approval.review_heal_proposal(
            "non-existent-id", decision="approved", reviewer="admin"
        )
    with pytest.raises(ValueError):
        heal_approval.review_heal_proposal(
            p_a["id"], decision="rejected", reviewer="admin"
        )


# ---------------------------------------------------------------------------
# 2. TURN TCP/TLS Reachability Probe Tests
# ---------------------------------------------------------------------------


def _make_stun_binding_response(request_bytes: bytes) -> bytes:
    tx_id = request_bytes[8:20]
    return struct.pack("!HHI12s", 0x0101, 0, turn_health._MAGIC_COOKIE, tx_id)


def test_turn_url_parsing() -> None:
    assert turn_health._parse_turn_url("stun:stun.example.com") == (
        "udp",
        "stun.example.com",
        3478,
    )
    assert turn_health._parse_turn_url("turn:turn.example.com:3479") == (
        "udp",
        "turn.example.com",
        3479,
    )
    assert turn_health._parse_turn_url("turn:turn.example.com:3478?transport=tcp") == (
        "tcp",
        "turn.example.com",
        3478,
    )
    assert turn_health._parse_turn_url("turns:turn.example.com") == (
        "tls",
        "turn.example.com",
        5349,
    )
    assert turn_health._parse_turn_url("turns:turn.example.com:443?transport=tcp") == (
        "tls",
        "turn.example.com",
        443,
    )
    assert turn_health._parse_turn_url("stuns:stuns.example.com") == (
        "tls",
        "stuns.example.com",
        5349,
    )
    with pytest.raises(ValueError):
        turn_health._parse_turn_url("http://example.com")
    with pytest.raises(ValueError):
        turn_health._parse_turn_url("turns:")


def test_probe_turns_tls_success(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_payloads: list[bytes] = []

    raw_sock = MagicMock()
    raw_sock.__enter__.return_value = raw_sock
    raw_sock.__exit__.return_value = False

    tls_sock = MagicMock()
    tls_sock.__enter__.return_value = tls_sock
    tls_sock.__exit__.return_value = False

    def fake_sendall(data: bytes) -> None:
        sent_payloads.append(data)

    def fake_recv(_n: int) -> bytes:
        assert sent_payloads
        return _make_stun_binding_response(sent_payloads[-1])

    tls_sock.sendall.side_effect = fake_sendall
    tls_sock.recv.side_effect = fake_recv

    fake_ctx = MagicMock()
    fake_ctx.wrap_socket.return_value = tls_sock

    monkeypatch.setattr(turn_health, "turn_enabled", lambda: True)
    monkeypatch.setattr(
        turn_health, "turn_urls", lambda: ["turns:turn.example.com:5349"]
    )
    monkeypatch.setattr(
        socket, "create_connection", MagicMock(return_value=raw_sock)
    )
    monkeypatch.setattr(
        ssl, "create_default_context", MagicMock(return_value=fake_ctx)
    )

    result = turn_health.probe_turn_health(timeout=1.5)
    assert result == {
        "enabled": True,
        "status": "ok",
        "transport": "tls",
        "host": "turn.example.com",
        "port": 5349,
    }
    fake_ctx.wrap_socket.assert_called_once_with(
        raw_sock, server_hostname="turn.example.com"
    )
    assert len(sent_payloads) == 1
    assert len(sent_payloads[0]) == 20


def test_probe_turn_tcp_success(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_payloads: list[bytes] = []

    raw_sock = MagicMock()
    raw_sock.__enter__.return_value = raw_sock
    raw_sock.__exit__.return_value = False
    raw_sock.sendall.side_effect = lambda data: sent_payloads.append(data)
    raw_sock.recv.side_effect = lambda _n: _make_stun_binding_response(sent_payloads[-1])

    monkeypatch.setattr(turn_health, "turn_enabled", lambda: True)
    monkeypatch.setattr(
        turn_health,
        "turn_urls",
        lambda: ["turn:tcp-turn.example.com:3478?transport=tcp"],
    )
    monkeypatch.setattr(
        socket, "create_connection", MagicMock(return_value=raw_sock)
    )

    result = turn_health.probe_turn_health(timeout=1.0)
    assert result == {
        "enabled": True,
        "status": "ok",
        "transport": "tcp",
        "host": "tcp-turn.example.com",
        "port": 3478,
    }


def test_probe_turns_tls_handshake_and_connection_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. TLS handshake failure
    raw_sock = MagicMock()
    raw_sock.__enter__.return_value = raw_sock
    raw_sock.__exit__.return_value = False

    fake_ctx = MagicMock()
    fake_ctx.wrap_socket.side_effect = ssl.SSLError("certificate verify failed")

    monkeypatch.setattr(
        socket, "create_connection", MagicMock(return_value=raw_sock)
    )
    monkeypatch.setattr(
        ssl, "create_default_context", MagicMock(return_value=fake_ctx)
    )

    res_ssl = turn_health._probe_tcp_or_tls_turn(
        "bad-cert.example.com", 5349, use_tls=True, timeout_s=1.0
    )
    assert res_ssl["status"] == "failed"
    assert res_ssl["transport"] == "tls"
    assert "certificate verify failed" in str(res_ssl["error"])

    # 2. TCP connection refused
    monkeypatch.setattr(
        socket,
        "create_connection",
        MagicMock(side_effect=OSError("Connection refused")),
    )
    res_conn = turn_health._probe_tcp_or_tls_turn(
        "offline.example.com", 3478, use_tls=False, timeout_s=1.0
    )
    assert res_conn["status"] == "failed"
    assert res_conn["transport"] == "tcp"
    assert "Connection refused" in str(res_conn["error"])


def test_probe_turn_udp_backward_compatible(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_payloads: list[bytes] = []

    udp_sock = MagicMock()
    udp_sock.__enter__.return_value = udp_sock
    udp_sock.__exit__.return_value = False
    udp_sock.sendto.side_effect = lambda data, _addr: sent_payloads.append(data)
    udp_sock.recvfrom.side_effect = lambda _n: (
        _make_stun_binding_response(sent_payloads[-1]),
        ("127.0.0.1", 3478),
    )

    monkeypatch.setattr(turn_health, "turn_enabled", lambda: True)
    monkeypatch.setattr(turn_health, "turn_urls", lambda: ["turn:udp.example.com:3478"])
    monkeypatch.setattr(socket, "socket", MagicMock(return_value=udp_sock))

    result = turn_health.check_turn_health(timeout=1.0)
    assert result["enabled"] is True
    assert result["status"] == "ok"
    assert result["transport"] == "udp"
    assert result["host"] == "udp.example.com"
    assert result["port"] == 3478
