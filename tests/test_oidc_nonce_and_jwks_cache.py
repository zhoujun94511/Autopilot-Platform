from __future__ import annotations

import time

import jwt
import pytest

from autopilot_platform.platform.identity import oidc as oidc_mod


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MC_OIDC_ENABLED", "1")
    monkeypatch.setenv("MC_OIDC_ISSUER", "https://idp.example")
    monkeypatch.setenv("MC_OIDC_CLIENT_ID", "mc-client")
    monkeypatch.setenv("MC_OIDC_CLIENT_SECRET", "secret")
    monkeypatch.setenv("MC_JWT_SECRET", "x" * 40)
    oidc_mod.reset_oidc_cache()
    monkeypatch.setattr(
        oidc_mod,
        "get_discovery",
        lambda force=False: {
            "issuer": "https://idp.example",
            "authorization_endpoint": "https://idp.example/auth",
            "token_endpoint": "https://idp.example/token",
            "jwks_uri": "https://idp.example/jwks",
        },
    )
    yield
    oidc_mod.reset_oidc_cache()


class _FakeKey:
    key = "idp-secret-key-idp-secret-key-123456"


class _FakeJwks:
    def get_signing_key_from_jwt(self, _t):
        return _FakeKey()


def _id_token(nonce):
    claims = {
        "iss": "https://idp.example",
        "aud": "mc-client",
        "sub": "s1",
        "exp": int(time.time()) + 300,
    }
    if nonce is not None:
        claims["nonce"] = nonce
    return jwt.encode(claims, _FakeKey.key, algorithm="HS256")


def _patch_hs(monkeypatch):
    monkeypatch.setattr(oidc_mod, "_get_jwks_client", lambda uri: _FakeJwks())
    real = jwt.decode
    monkeypatch.setattr(
        oidc_mod.jwt,
        "decode",
        lambda tok, key, algorithms=None, **kw: real(tok, key, algorithms=["HS256"], **kw),
    )


def test_authorize_url_contains_nonce_bound_to_state():
    from urllib.parse import parse_qs, urlparse

    url, state = oidc_mod.build_authorize_url()
    q = parse_qs(urlparse(url).query)
    assert q["nonce"][0] == oidc_mod.state_oidc_nonce(state) != ""


def test_nonce_match_ok_and_mismatch_missing_rejected(monkeypatch):
    _patch_hs(monkeypatch)
    assert oidc_mod._decode_id_token(_id_token("n1"), expected_nonce="n1")["sub"] == "s1"
    with pytest.raises(ValueError, match="nonce"):
        oidc_mod._decode_id_token(_id_token("evil"), expected_nonce="n1")
    with pytest.raises(ValueError, match="nonce"):
        oidc_mod._decode_id_token(_id_token(None), expected_nonce="n1")


def test_complete_login_passes_state_nonce(monkeypatch):
    seen = {}
    state = oidc_mod.make_state()
    monkeypatch.setattr(oidc_mod, "_exchange_code", lambda c: {"id_token": "t"})

    def fake_decode(_t, *, expected_nonce=None):
        seen["nonce"] = expected_nonce
        raise ValueError("stop")

    monkeypatch.setattr(oidc_mod, "_decode_id_token", fake_decode)
    monkeypatch.setattr(oidc_mod, "verify_state", lambda *a, **k: None)
    with pytest.raises(ValueError, match="stop"):
        oidc_mod.complete_oidc_login(None, code="c", state=state)
    assert seen["nonce"] == oidc_mod.state_oidc_nonce(state) != ""


def test_jwks_client_cached_per_uri(monkeypatch):
    created = []

    class C:
        def __init__(self, uri):
            created.append(uri)

    monkeypatch.setattr(oidc_mod, "PyJWKClient", C)
    a = oidc_mod._get_jwks_client("https://idp.example/jwks")
    b = oidc_mod._get_jwks_client("https://idp.example/jwks")
    c = oidc_mod._get_jwks_client("https://other.example/jwks")
    assert a is b and a is not c
    assert created == ["https://idp.example/jwks", "https://other.example/jwks"]
