"""Multi-device group control broadcast & remote session audit/replay log tests."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient

from autopilot_platform.core.constants import DEFAULT_API_TOKEN
from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import reset_engine
from autopilot_platform.platform.services.remote import session_audit

TOKEN = {"X-API-Token": DEFAULT_API_TOKEN}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "runtime.json"))
    monkeypatch.delenv("MC_ADMIN_API_TOKEN", raising=False)
    reset_engine()
    app = create_app(database_url=f"sqlite:///{(tmp_path / 'db.sqlite').as_posix()}")
    with TestClient(app) as c:
        yield c
    reset_engine()


def login(client: TestClient, username: str = "admin", password: str = "admin") -> dict[str, str]:
    out = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert out.status_code == 200, out.text
    return {"Authorization": f"Bearer {out.json()['access_token']}"}


def create_user(
    client: TestClient,
    admin_hdr: dict[str, str],
    username: str,
    password: str = "Pass1234!",
    duty: str = "user",
) -> dict[str, str]:
    res = client.post(
        "/api/v1/auth/users",
        headers=admin_hdr,
        json={"username": username, "password": password, "duty": duty},
    )
    assert res.status_code in (200, 201), res.text
    return login(client, username, password)


def register_android_devices(
    client: TestClient,
    udids: list[str],
    *,
    runner_id: str = "runner-group-1",
) -> dict[str, str]:
    reg = client.post(
        "/api/v1/runners/register",
        headers=TOKEN,
        json={
            "runner_id": runner_id,
            "hostname": "group-host",
            "version": "0.2.0",
            "capabilities": ["android", "android-remote"],
        },
    )
    assert reg.status_code == 200, reg.text
    devices_payload = [
        {
            "udid": udid,
            "platform": "android",
            "name": f"Pixel-{idx}",
            "model": "Pixel 8",
            "os_version": "14",
            "state": "ready",
            "backends": ["android-appium"],
        }
        for idx, udid in enumerate(udids, start=1)
    ]
    hb = client.post(
        "/api/v1/runners/heartbeat",
        headers=TOKEN,
        json={
            "runner_id": runner_id,
            "capabilities": ["android", "android-remote"],
            "host_backends": ["android-appium"],
            "inventory": devices_payload,
            "devices": devices_payload,
        },
    )
    assert hb.status_code == 200, hb.text
    listed = client.get("/api/v1/devices", headers=login(client))
    assert listed.status_code == 200, listed.text
    items = listed.json().get("items") or []
    return {str(item["udid"]): str(item["id"]) for item in items}


def open_remote_session(
    client: TestClient,
    user_hdr: dict[str, str],
    device_id: str,
) -> str:
    res = client.post(
        f"/api/v1/devices/{device_id}/reservations",
        headers=user_hdr,
        json={"duration_minutes": 15, "reason": "group-control-test"},
    )
    assert res.status_code in (200, 201), res.text
    sess = client.post(
        f"/api/v1/devices/{device_id}/remote-sessions",
        headers=user_hdr,
        json={"duration_minutes": 15},
    )
    assert sess.status_code in (200, 201), sess.text
    return str(sess.json()["id"])


def test_group_control_broadcast_partial_success_and_audit(client: TestClient):
    admin_hdr = login(client)
    alice_hdr = create_user(client, admin_hdr, "alice")
    bob_hdr = create_user(client, admin_hdr, "bob")

    device_map = register_android_devices(
        client,
        ["GROUP-DEV-1", "GROUP-DEV-2", "GROUP-DEV-3", "GROUP-DEV-4"],
    )

    alice_s1 = open_remote_session(client, alice_hdr, device_map["GROUP-DEV-1"])
    alice_s2 = open_remote_session(client, alice_hdr, device_map["GROUP-DEV-2"])
    alice_closed = open_remote_session(client, alice_hdr, device_map["GROUP-DEV-3"])
    bob_s1 = open_remote_session(client, bob_hdr, device_map["GROUP-DEV-4"])

    closed_resp = client.delete(
        f"/api/v1/device-remote-sessions/{alice_closed}",
        headers=alice_hdr,
    )
    assert closed_resp.status_code == 200, closed_resp.text

    # Include duplicate alice_s1, unauthorized bob_s1, closed alice_closed, and missing id.
    resp = client.post(
        "/api/v1/remote/group/input",
        headers=alice_hdr,
        json={
            "session_ids": [
                alice_s1,
                alice_s2,
                alice_s1,
                bob_s1,
                alice_closed,
                "missing-session-id",
            ],
            "action": "input.tap",
            "params": {"x": 320, "y": 640},
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total"] == 5
    assert data["succeeded"] == [alice_s1, alice_s2]
    failed_by_id = {item["session_id"]: item["error"] for item in data["failed"]}
    assert set(failed_by_id.keys()) == {bob_s1, alice_closed, "missing-session-id"}

    # Verify runner media queue received the Android-protocol tap batch for both owned active sessions.
    for sid in (alice_s1, alice_s2):
        polled = client.get(
            f"/api/v1/device-remote-sessions/{sid}/media-poll",
            headers=TOKEN,
        )
        assert polled.status_code == 200, polled.text
        messages = polled.json().get("messages") or []
        assert any(
            msg.get("type") == "input"
            and isinstance(msg.get("payload"), dict)
            and msg["payload"].get("batch")
            == [
                {"t": "touch", "x": 320.0, "y": 640.0, "action": 0},
                {"t": "touch", "x": 320.0, "y": 640.0, "action": 1},
            ]
            for msg in messages
        ), messages

    # Verify audit events were recorded for succeeded sessions and not for unauthorized bob_s1.
    for sid in (alice_s1, alice_s2):
        audit_resp = client.get(
            f"/api/v1/remote/sessions/{sid}/audit-events",
            headers=alice_hdr,
        )
        assert audit_resp.status_code == 200, audit_resp.text
        items = audit_resp.json()["items"]
        assert len(items) == 1
        assert items[0]["session_id"] == sid
        assert items[0]["actor"] == "alice"
        assert items[0]["action"] == "input.tap"
        assert items[0]["payload"]["x"] == 320
        assert items[0]["payload"]["y"] == 640
        assert items[0]["timestamp"]

    bob_audit = client.get(
        f"/api/v1/remote/sessions/{bob_s1}/audit-events",
        headers=bob_hdr,
    )
    assert bob_audit.status_code == 200, bob_audit.text
    assert bob_audit.json()["items"] == []

    # Invalid / non-numeric duration in input.swipe returns clean per-session failure (not 500)
    bad_dur = client.post(
        "/api/v1/remote/group/input",
        headers=alice_hdr,
        json={
            "session_ids": [alice_s1],
            "action": "input.swipe",
            "params": {"x1": 10, "y1": 20, "x2": 30, "y2": 40, "duration": "not-a-number"},
        },
    )
    assert bad_dur.status_code == 200, bad_dur.text
    bad_data = bad_dur.json()
    assert bad_data["succeeded"] == []
    assert len(bad_data["failed"]) == 1
    assert bad_data["failed"][0]["session_id"] == alice_s1


def test_audit_events_authz_and_sensitive_redaction(client: TestClient):
    admin_hdr = login(client)
    alice_hdr = create_user(client, admin_hdr, "alice2")
    bob_hdr = create_user(client, admin_hdr, "bob2")

    device_map = register_android_devices(client, ["AUDIT-DEV-1"], runner_id="runner-audit-1")
    alice_sid = open_remote_session(client, alice_hdr, device_map["AUDIT-DEV-1"])

    # Broadcast input.text with sensitive fields.
    broadcast = client.post(
        "/api/v1/remote/group/input",
        headers=alice_hdr,
        json={
            "session_ids": [alice_sid],
            "action": "input.text",
            "params": {
                "text": "TopSecretPassword123",
                "password": "my-password",
                "auth_token": "tok-xyz",
                "meta": {"x": 10, "api_key": "k-123"},
            },
        },
    )
    assert broadcast.status_code == 200, broadcast.text
    assert broadcast.json()["succeeded"] == [alice_sid]

    # Direct record_remote_action with sensitive=True and sensitive=False.
    session_audit.record_remote_action(
        alice_sid,
        actor="alice2",
        action="input.key",
        payload={"keycode": 66, "token": "secret-tok", "text": "visible-when-not-sensitive"},
        sensitive=False,
    )
    session_audit.record_remote_action(
        alice_sid,
        actor="alice2",
        action="input.text",
        payload={"text": "hidden-text", "note": "ok"},
        sensitive=True,
    )

    # Unauthorized user (bob) must be rejected with 403.
    forbidden = client.get(
        f"/api/v1/remote/sessions/{alice_sid}/audit-events",
        headers=bob_hdr,
    )
    assert forbidden.status_code == 403, forbidden.text

    # Non-existent session must return 404.
    not_found = client.get(
        "/api/v1/remote/sessions/non-existent-session/audit-events",
        headers=alice_hdr,
    )
    assert not_found.status_code == 404, not_found.text

    # Owner can read chronological audit events with sensitive fields redacted.
    owner_resp = client.get(
        f"/api/v1/remote/sessions/{alice_sid}/audit-events",
        headers=alice_hdr,
    )
    assert owner_resp.status_code == 200, owner_resp.text
    items = owner_resp.json()["items"]
    assert len(items) == 3

    first_payload = items[0]["payload"]
    assert first_payload["text"] == "[REDACTED]"
    assert first_payload["password"] == "[REDACTED]"
    assert first_payload["auth_token"] == "[REDACTED]"
    assert first_payload["meta"]["api_key"] == "[REDACTED]"
    assert first_payload["meta"]["x"] == 10

    second_payload = items[1]["payload"]
    assert second_payload["keycode"] == 66
    assert second_payload["token"] == "[REDACTED]"
    assert second_payload["text"] == "visible-when-not-sensitive"

    third_payload = items[2]["payload"]
    assert third_payload["text"] == "[REDACTED]"
    assert third_payload["note"] == "ok"

    # Admin can also read the audit log.
    admin_resp = client.get(
        f"/api/v1/remote/sessions/{alice_sid}/audit-events",
        headers=admin_hdr,
    )
    assert admin_resp.status_code == 200, admin_resp.text
    assert len(admin_resp.json()["items"]) == 3


def test_session_audit_path_traversal_and_group_limits(client: TestClient):
    for bad_sid in ("../escape", "a/b", "a\\b", "..", "", "sid with spaces"):
        with pytest.raises(ValueError):
            session_audit.record_remote_action(
                bad_sid,
                actor="alice",
                action="input.home",
            )
        with pytest.raises(ValueError):
            session_audit.list_remote_actions(bad_sid)

    admin_hdr = login(client)
    too_many = client.post(
        "/api/v1/remote/group/input",
        headers=admin_hdr,
        json={
            "session_ids": [f"sid-{i}" for i in range(21)],
            "action": "input.home",
            "params": {},
        },
    )
    assert too_many.status_code == 400, too_many.text

    bad_action = client.post(
        "/api/v1/remote/group/input",
        headers=admin_hdr,
        json={
            "session_ids": ["sid-1"],
            "action": "shell.exec",
            "params": {},
        },
    )
    assert bad_action.status_code == 400, bad_action.text


def test_group_control_active_controller_param_sanitization_and_ios_protocol(
    client: TestClient,
):
    admin_hdr = login(client)
    alice_hdr = create_user(client, admin_hdr, "alice_ctrl")

    device_map = register_android_devices(
        client, ["CTRL-DEV-1"], runner_id="runner-ctrl-1"
    )
    alice_sid = open_remote_session(client, alice_hdr, device_map["CTRL-DEV-1"])

    # Platform admin does NOT hold controller role on Alice's active session -> rejected
    admin_attempt = client.post(
        "/api/v1/remote/group/input",
        headers=admin_hdr,
        json={
            "session_ids": [alice_sid],
            "action": "input.home",
            "params": {},
        },
    )
    assert admin_attempt.status_code == 200, admin_attempt.text
    assert admin_attempt.json()["succeeded"] == []
    assert admin_attempt.json()["failed"][0]["session_id"] == alice_sid

    # Reserved keys in params are stripped and cannot override dispatched protocol
    sanitized_resp = client.post(
        "/api/v1/remote/group/input",
        headers=alice_hdr,
        json={
            "session_ids": [alice_sid],
            "action": "input.tap",
            "params": {
                "x": 100,
                "y": 200,
                "action": "evil",
                "cmd": "app.uninstall",
                "type": "command",
                "command_id": "forged",
                "t": "app.uninstall",
                "name": "app.uninstall",
            },
        },
    )
    assert sanitized_resp.status_code == 200, sanitized_resp.text
    assert sanitized_resp.json()["succeeded"] == [alice_sid]
    polled = client.get(
        f"/api/v1/device-remote-sessions/{alice_sid}/media-poll",
        headers=TOKEN,
    )
    assert polled.status_code == 200, polled.text
    msgs = polled.json().get("messages") or []
    assert len(msgs) == 1
    assert msgs[0]["type"] == "input"
    assert "cmd" not in msgs[0]
    assert "command_id" not in msgs[0]
    assert msgs[0]["payload"]["batch"][0]["t"] == "touch"

    # Admin joins as viewer and gets promoted to controller -> Alice (creator) loses control
    join_resp = client.post(
        f"/api/v1/device-remote-sessions/{alice_sid}/participants",
        headers=admin_hdr,
        json={"connection_id": "admin-viewer-1"},
    )
    assert join_resp.status_code in (200, 201), join_resp.text
    admin_pid = join_resp.json()["participant_id"]
    promote_resp = client.post(
        f"/api/v1/device-remote-sessions/{alice_sid}/participants/{admin_pid}/promote",
        headers=alice_hdr,
    )
    assert promote_resp.status_code == 200, promote_resp.text

    alice_after = client.post(
        "/api/v1/remote/group/input",
        headers=alice_hdr,
        json={"session_ids": [alice_sid], "action": "input.home", "params": {}},
    )
    assert alice_after.status_code == 200
    assert alice_after.json()["succeeded"] == []
    assert alice_after.json()["failed"][0]["session_id"] == alice_sid

    admin_after = client.post(
        "/api/v1/remote/group/input",
        headers=admin_hdr,
        json={"session_ids": [alice_sid], "action": "input.home", "params": {}},
    )
    assert admin_after.status_code == 200
    assert admin_after.json()["succeeded"] == [alice_sid]

    # iOS session: input.back is rejected in failed[], input.home dispatches 'home'
    ios_reg = client.post(
        "/api/v1/runners/register",
        headers=TOKEN,
        json={
            "runner_id": "runner-ios-group",
            "hostname": "mac-host",
            "version": "0.2.0",
            "capabilities": ["ios", "ios-remote"],
        },
    )
    assert ios_reg.status_code == 200
    ios_dev = [
        {
            "udid": "IOS-GROUP-DEV-1",
            "platform": "ios",
            "name": "iPhone 15",
            "model": "iPhone15,4",
            "os_version": "18.0",
            "state": "ready",
            "backends": ["ios-wda"],
        }
    ]
    hb = client.post(
        "/api/v1/runners/heartbeat",
        headers=TOKEN,
        json={
            "runner_id": "runner-ios-group",
            "capabilities": ["ios", "ios-remote"],
            "host_backends": ["ios-wda"],
            "inventory": ios_dev,
            "devices": ios_dev,
        },
    )
    assert hb.status_code == 200
    listed = client.get("/api/v1/devices", headers=admin_hdr).json().get("items") or []
    ios_dev_id = next(d["id"] for d in listed if d["udid"] == "IOS-GROUP-DEV-1")
    ios_sid = open_remote_session(client, alice_hdr, ios_dev_id)

    ios_back = client.post(
        "/api/v1/remote/group/input",
        headers=alice_hdr,
        json={"session_ids": [ios_sid], "action": "input.back", "params": {}},
    )
    assert ios_back.status_code == 200
    assert ios_back.json()["succeeded"] == []
    assert ios_back.json()["failed"][0]["session_id"] == ios_sid
    assert "iOS" in ios_back.json()["failed"][0]["error"]

    ios_home = client.post(
        "/api/v1/remote/group/input",
        headers=alice_hdr,
        json={"session_ids": [ios_sid], "action": "input.home", "params": {}},
    )
    assert ios_home.status_code == 200
    assert ios_home.json()["succeeded"] == [ios_sid]
    ios_polled = client.get(
        f"/api/v1/device-remote-sessions/{ios_sid}/media-poll",
        headers=TOKEN,
    )
    assert ios_polled.status_code == 200
    ios_msgs = ios_polled.json().get("messages") or []
    assert any(m.get("t") == "home" for m in ios_msgs), ios_msgs
