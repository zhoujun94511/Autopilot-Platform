"""Viewer envelope authz: server must see the same command names the Runner executes."""

from __future__ import annotations

from autopilot_platform.platform.services.remote import session_signaling as sig


def _env(**kw):
    return {"channel": "command", **kw}


def test_viewer_mismatched_type_is_rejected():
    msg = _env(name="device.info", type="input.tap", payload={"x": 1})
    assert not sig.viewer_may_issue_envelope(msg)


def test_viewer_mismatched_payload_t_or_name_is_rejected():
    assert not sig.viewer_may_issue_envelope(
        _env(name="device.info", payload={"t": "input.tap"})
    )
    assert not sig.viewer_may_issue_envelope(
        _env(name="device.info", payload={"name": "input.tap"})
    )
    assert not sig.viewer_may_issue_envelope(_env(name="device.info", t="input.tap"))


def test_viewer_type_only_write_is_rejected():
    assert not sig.viewer_may_issue_envelope(_env(type="input.tap"))


def test_viewer_consistent_readonly_allowed_and_canonicalized():
    msg = _env(name="device.info", type="device.info", payload={"t": "device.info", "k": 1})
    assert sig.viewer_may_issue_envelope(msg)
    assert sig.canonicalize_viewer_envelope(msg)
    assert msg["name"] == msg["type"] == msg["payload"]["t"] == "device.info"


def test_viewer_two_different_readonly_names_not_forwarded():
    msg = _env(name="device.info", type="file.list")
    assert sig.viewer_may_issue_envelope(msg)  # each is read-only...
    assert not sig.canonicalize_viewer_envelope(msg)  # ...but ambiguous: refuse


def test_viewer_canonicalize_strips_payload_name():
    msg = _env(name="file.list", payload={"name": "file.list", "path": "/"})
    assert sig.canonicalize_viewer_envelope(msg)
    assert "name" not in msg["payload"] and msg["payload"]["t"] == "file.list"


def test_controller_path_has_no_name_restriction():
    # Controllers never go through viewer_may_issue_envelope; helper untouched.
    assert sig.command_names_from_envelope(_env(name="input.tap", type="input.tap")) == {
        "input.tap"
    }


# --- Regression: real wire format uses type="request" as the envelope kind -----------------
# (the first version treated "request" as a command name and blocked every viewer command)


def test_viewer_request_kind_envelope_with_readonly_name_is_allowed():
    msg = _env(
        type="request",
        name="stream.keyframe",
        request_id="kf-1",
        payload={"t": "stream.keyframe"},
    )
    assert sig.viewer_may_issue_envelope(msg)
    assert sig.canonicalize_viewer_envelope(msg)
    # the envelope kind must survive; the command name is canonical everywhere else
    assert msg["type"] == "request"
    assert msg["name"] == msg["payload"]["t"] == "stream.keyframe"


def test_viewer_request_kind_envelope_cannot_smuggle_write_via_payload_t():
    msg = _env(type="request", name="stream.keyframe", payload={"t": "input.tap"})
    assert not sig.viewer_may_issue_envelope(msg)
    assert not sig.canonicalize_viewer_envelope(msg)


def test_viewer_request_kind_with_write_name_is_rejected():
    assert not sig.viewer_may_issue_envelope(_env(type="request", name="input.tap"))


def test_viewer_command_type_override_still_rejected_when_kind_is_not_generic():
    # type is a real command name (not an envelope kind): Runner would execute it
    msg = _env(type="input.tap", name="device.info", payload={})
    assert not sig.viewer_may_issue_envelope(msg)
