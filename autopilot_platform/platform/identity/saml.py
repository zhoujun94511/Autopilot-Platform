"""SAML 2.0 Web SSO（轻量）：SP 元数据 + ACS；签名校验用 signxml/cryptography（无 xmlsec）。

生产：配置 MC_SAML_IDP_CERT(_FILE)，关闭 MC_SAML_ALLOW_UNSIGNED。
联调：MC_SAML_ALLOW_UNSIGNED=1 可跳过签名。
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import threading
import time
import zlib
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

from lxml import etree
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from autopilot_platform.core.schemas import TokenOut

from ..core import api_messages as msg
from ..core.models import UserRow, new_id
from ..core.security import hash_password
from ..core.settings import (
    saml_acs_url,
    is_production,
    saml_allow_idp_initiated,
    saml_allow_unsigned,
    saml_auto_provision,
    saml_clock_skew_sec,
    saml_default_role,
    saml_enabled,
    saml_frontend_redirect,
    saml_idp_cert_pem,
    saml_idp_entity_id,
    saml_idp_sso_url,
    saml_sp_entity_id,
)

_NS = {
    "saml2": "urn:oasis:names:tc:SAML:2.0:assertion",
    "samlp": "urn:oasis:names:tc:SAML:2.0:protocol",
    "ds": "http://www.w3.org/2000/09/xmldsig#",
    "md": "urn:oasis:names:tc:SAML:2.0:metadata",
}


def saml_status() -> dict[str, Any]:
    ok = saml_enabled() and bool(saml_idp_sso_url() and saml_acs_url())
    cert = bool(saml_idp_cert_pem())
    return {
        "enabled": ok,
        "idp_sso_url": saml_idp_sso_url() if ok else "",
        "acs_url": saml_acs_url() if ok else "",
        "sp_entity_id": saml_sp_entity_id() if ok else "",
        "signature_verify": cert and not saml_allow_unsigned(),
        "idp_cert_configured": cert,
    }


def _require() -> None:
    if not saml_enabled():
        raise RuntimeError(msg.AUTH_SAML_DISABLED)
    if not saml_idp_sso_url():
        raise RuntimeError(msg.AUTH_SAML_CONFIG_REQUIRED)


_REPLAY_LOCK = threading.Lock()
_CONSUMED_ASSERTIONS: dict[str, float] = {}
_REPLAY_TTL_SEC = 3600.0
_REPLAY_MAX_ENTRIES = 4096
_SAML_REPLAY_DB_PREFIX = "saml_rp:"
_REPLAY_STORE_ERROR = "SAML replay store unavailable; login rejected (fail closed)"


def _resolve_db_session(db: Session | None) -> tuple[Session | None, bool]:
    if db is not None:
        return db, False
    try:
        from ..core.db import session_factory

        factory = session_factory()
        if factory is None:
            return None, False
        return factory(), True
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None, False


def _consume_assertion_db(
    assertion_key: str, *, exp_ts: float, db: Session | None = None
) -> None:
    sess, owns = _resolve_db_session(db)
    if sess is None:
        if is_production():
            raise ValueError(_REPLAY_STORE_ERROR)
        return
    try:
        from sqlalchemy import delete

        from ..core.models import OpsLockRow

        digest = hashlib.sha256(assertion_key.encode("utf-8")).hexdigest()[:50]
        db_key = f"{_SAML_REPLAY_DB_PREFIX}{digest}"
        now_dt = datetime.now(timezone.utc)
        exp_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc)
        sess.execute(
            delete(OpsLockRow).where(
                OpsLockRow.name.like(f"{_SAML_REPLAY_DB_PREFIX}%"),
                OpsLockRow.lease_until <= now_dt,
            )
        )
        if sess.get(OpsLockRow, db_key) is not None:
            raise ValueError("SAML Assertion replay detected")
        sess.add(
            OpsLockRow(
                name=db_key,
                holder="saml",
                lease_until=exp_dt,
                updated_at=now_dt,
            )
        )
        sess.commit()
    except ValueError:
        sess.rollback()
        raise
    except IntegrityError as exc:
        sess.rollback()
        raise ValueError("SAML Assertion replay detected") from exc
    except Exception as exc:  # noqa: BLE001
        sess.rollback()
        if is_production():
            raise ValueError(_REPLAY_STORE_ERROR) from exc
    finally:
        if owns:
            sess.close()


def reset_saml_cache() -> None:
    with _REPLAY_LOCK:
        _CONSUMED_ASSERTIONS.clear()
    sess, owns = _resolve_db_session(None)
    if sess is not None:
        try:
            from sqlalchemy import delete

            from ..core.models import OpsLockRow

            sess.execute(
                delete(OpsLockRow).where(OpsLockRow.name.like(f"{_SAML_REPLAY_DB_PREFIX}%"))
            )
            sess.commit()
        except Exception:  # noqa: BLE001
            sess.rollback()
        finally:
            if owns:
                sess.close()


def _consume_assertion_id(
    assertion_key: str,
    *,
    ttl_sec: float = _REPLAY_TTL_SEC,
    db: Session | None = None,
) -> None:
    key = (assertion_key or "").strip()
    if not key:
        return
    now = time.time()
    exp_ts = now + max(60.0, float(ttl_sec))
    with _REPLAY_LOCK:
        expired = [k for k, exp in _CONSUMED_ASSERTIONS.items() if exp <= now]
        for k in expired:
            del _CONSUMED_ASSERTIONS[k]
        if key in _CONSUMED_ASSERTIONS:
            raise ValueError("SAML Assertion replay detected")
    _consume_assertion_db(key, exp_ts=exp_ts, db=db)
    with _REPLAY_LOCK:
        if key in _CONSUMED_ASSERTIONS:
            raise ValueError("SAML Assertion replay detected")
        if len(_CONSUMED_ASSERTIONS) >= _REPLAY_MAX_ENTRIES:
            oldest_key = min(_CONSUMED_ASSERTIONS, key=_CONSUMED_ASSERTIONS.__getitem__)
            del _CONSUMED_ASSERTIONS[oldest_key]
        _CONSUMED_ASSERTIONS[key] = exp_ts


def _xml_attr(value: str) -> str:
    return '"' + xml_escape(str(value or ""), {'"': "&quot;", "'": "&apos;"}) + '"'


def sp_metadata_xml() -> str:
    _require()
    entity = saml_sp_entity_id()
    acs = saml_acs_url()
    want_signed = "true" if saml_idp_cert_pem() and not saml_allow_unsigned() else "false"
    return (
        '<?xml version="1.0"?>'
        f'<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" entityID={_xml_attr(entity)}>'
        "<md:SPSSODescriptor "
        'protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol" '
        f'AuthnRequestsSigned="false" WantAssertionsSigned="{want_signed}">'
        '<md:NameIDFormat>urn:oasis:names:tc:SAML:1.1:nameid-format:unspecified</md:NameIDFormat>'
        f'<md:AssertionConsumerService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
        f'Location={_xml_attr(acs)} index="0" isDefault="true"/>'
        "</md:SPSSODescriptor>"
        "</md:EntityDescriptor>"
    )


def build_login_redirect() -> tuple[str, str]:
    """SP-initiated：返回 (重定向 URL, AuthnRequest ID)。"""
    _require()
    sso = saml_idp_sso_url()
    req_id = "_" + secrets.token_hex(16)
    acs = saml_acs_url()
    issuer = saml_sp_entity_id()
    xml = (
        f'<samlp:AuthnRequest xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        f'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" '
        f'ID={_xml_attr(req_id)} Version="2.0" '
        f'AssertionConsumerServiceURL={_xml_attr(acs)} '
        f'ProtocolBinding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST">'
        f"<saml:Issuer>{xml_escape(issuer)}</saml:Issuer>"
        "</samlp:AuthnRequest>"
    )
    raw = zlib.compress(xml.encode("utf-8"))[2:-4]  # DEFLATE raw
    saml_req = base64.b64encode(raw).decode("ascii")
    q = urlencode({"SAMLRequest": saml_req, "RelayState": "mc"})
    sep = "&" if "?" in sso else "?"
    return f"{sso}{sep}{q}", req_id


def build_login_redirect_url() -> str:
    """SP-initiated：跳转到 IdP SSO（可选带压缩 AuthnRequest）。"""
    url, _req_id = build_login_redirect()
    return url


def _local(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _load_idp_cert():
    pem = saml_idp_cert_pem()
    if not pem:
        return None
    from cryptography import x509

    return x509.load_pem_x509_certificate(pem.encode("utf-8"))


def _verify_xml_signature(root: Any) -> Any:
    """用 IdP 证书校验 XML-DSig；失败抛 ValueError，返回已验签子树。

    ``root`` 为 ``lxml.etree.fromstring`` 返回的元素（内部类型 ``_Element``，无公开别名）。
    """
    cert = _load_idp_cert()
    if cert is None:
        raise ValueError(
            "SAML signature required: set MC_SAML_IDP_CERT or MC_SAML_IDP_CERT_FILE "
            "(or MC_SAML_ALLOW_UNSIGNED=1 for lab only)"
        )
    has_sig = root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is not None
    if not has_sig:
        raise ValueError("SAMLResponse missing Signature")
    try:
        from signxml import XMLVerifier
    except ImportError as exc:
        raise ValueError("signxml required for SAML signature verify") from exc
    try:
        result = XMLVerifier().verify(root, x509_cert=cert)
    except Exception as exc:  # noqa: BLE001 — 统一为业务错误
        raise ValueError(f"SAML signature verify failed: {exc}") from exc
    signed_xml = getattr(result, "signed_xml", None)
    if signed_xml is None:
        raise ValueError("SAML signature verify returned empty signed_xml")
    return signed_xml


def _parse_xs_datetime(raw: str) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _validate_destination_and_recipient(outer_root: Any, verified_root: Any) -> None:
    expected_acs = (saml_acs_url() or "").strip()
    if not expected_acs:
        return
    for candidate in (outer_root, verified_root):
        if _local(candidate.tag) == "Response":
            dest = (candidate.get("Destination") or "").strip()
            if dest and dest != expected_acs:
                raise ValueError(f"SAML Destination mismatch: {dest!r}")
    skew = saml_clock_skew_sec()
    now = datetime.now(timezone.utc)
    from datetime import timedelta

    for el in verified_root.iter():
        if _local(el.tag) == "SubjectConfirmationData":
            recip = (el.get("Recipient") or "").strip()
            if recip and recip != expected_acs:
                raise ValueError(f"SAML Recipient mismatch: {recip!r}")
            na = _parse_xs_datetime(el.get("NotOnOrAfter") or "")
            if na is not None and now - timedelta(seconds=skew) >= na:
                raise ValueError("SAML SubjectConfirmationData expired (NotOnOrAfter)")


def _validate_conditions(root: Any) -> float:
    """校验 Assertion Conditions：时间窗与 Audience。返回建议 replay TTL（秒）。"""
    from datetime import timedelta

    skew = saml_clock_skew_sec()
    now = datetime.now(timezone.utc)
    audiences_expected = {a for a in (saml_sp_entity_id(), saml_acs_url()) if a}
    explicit_audience = bool(
        os.environ.get("MC_SAML_SP_ENTITY_ID", "").strip()
        or os.environ.get("MC_SAML_ACS_URL", "").strip()
    )
    require_conditions = (not saml_allow_unsigned()) or explicit_audience

    conditions_els = [el for el in root.iter() if _local(el.tag) == "Conditions"]
    if not conditions_els:
        if require_conditions and audiences_expected:
            raise ValueError("SAML Assertion missing Conditions")
        return _REPLAY_TTL_SEC

    ttl = _REPLAY_TTL_SEC
    for el in conditions_els:
        nb = _parse_xs_datetime(el.get("NotBefore") or "")
        na = _parse_xs_datetime(el.get("NotOnOrAfter") or "")
        if nb is not None and now + timedelta(seconds=skew) < nb:
            raise ValueError("SAML Assertion NotBefore in the future")
        if na is not None:
            if now - timedelta(seconds=skew) >= na:
                raise ValueError("SAML Assertion expired (NotOnOrAfter)")
            rem = (na - now).total_seconds() + skew
            if rem > 0:
                ttl = max(ttl, min(86400.0, rem))

        found: list[str] = []
        for child in el.iter():
            if _local(child.tag) == "Audience" and (child.text or "").strip():
                found.append(child.text.strip())
        if audiences_expected:
            if not found:
                raise ValueError("SAML Assertion missing Audience")
            if not (set(found) & audiences_expected):
                raise ValueError(f"SAML Audience mismatch: {found[0]!r}")
    return ttl


def _validate_in_response_to(
    outer_root: Any, verified_root: Any, expected_in_response_to: str
) -> None:
    expected = (expected_in_response_to or "").strip()
    allow_idp_initiated = saml_allow_idp_initiated()
    if not expected:
        if allow_idp_initiated:
            return
        raise ValueError("SAML request binding cookie missing (InResponseTo required)")
    found: list[str] = []
    for candidate in (outer_root, verified_root):
        if _local(candidate.tag) == "Response":
            irt = (candidate.get("InResponseTo") or "").strip()
            if irt:
                found.append(irt)
    for el in verified_root.iter():
        if _local(el.tag) == "SubjectConfirmationData":
            irt = (el.get("InResponseTo") or "").strip()
            if irt:
                found.append(irt)
    if not found and not allow_idp_initiated:
        raise ValueError("SAML Response missing InResponseTo")
    for irt in found:
        if irt != expected:
            raise ValueError(f"SAML InResponseTo mismatch: {irt!r}")


def parse_saml_response(
    saml_response_b64: str,
    *,
    expected_in_response_to: str = "",
    db: Session | None = None,
) -> dict[str, str]:
    """解析 SAMLResponse，返回 nameid / username 等。"""
    try:
        xml_bytes = base64.b64decode(saml_response_b64)
    except Exception as exc:  # noqa: BLE001 — base64 解码统一为业务错误
        raise ValueError("invalid SAMLResponse encoding") from exc
    try:
        parser = etree.XMLParser(
            resolve_entities=False,
            no_network=True,
            dtd_validation=False,
            load_dtd=False,
        )
        root = etree.fromstring(xml_bytes, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError("invalid SAMLResponse XML") from exc

    verified_root = root
    if saml_allow_unsigned():
        has_sig = root.find(".//{http://www.w3.org/2000/09/xmldsig#}Signature") is not None
        # 联调：无签名放行；若已签名且配了证书则仍校验（防误配）
        if has_sig and saml_idp_cert_pem():
            verified_root = _verify_xml_signature(root)
    else:
        verified_root = _verify_xml_signature(root)

    # Issuer 校验（可选配置），仅从已验签子树读取（防 XSW 签名包装攻击）
    expected_idp = saml_idp_entity_id()
    if expected_idp:
        issuers = verified_root.xpath(
            "//saml2:Issuer/text() | //saml:Issuer/text()",
            namespaces={
                "saml2": _NS["saml2"],
                "saml": "urn:oasis:names:tc:SAML:2.0:assertion",
            },
        )
        if not issuers:
            issuers = [
                (el.text or "").strip()
                for el in verified_root.iter()
                if _local(el.tag) == "Issuer" and (el.text or "").strip()
            ]
        if issuers and expected_idp not in issuers:
            raise ValueError(f"unexpected Issuer: {issuers[0]!r}")

    _validate_destination_and_recipient(root, verified_root)
    _validate_in_response_to(root, verified_root, expected_in_response_to)
    replay_ttl = _validate_conditions(verified_root)

    assertion_ids = [
        (el.get("ID") or "").strip()
        for el in verified_root.iter()
        if _local(el.tag) == "Assertion" and (el.get("ID") or "").strip()
    ]
    if not assertion_ids and not saml_allow_unsigned():
        raise ValueError("SAML Assertion missing ID")

    nameid = ""
    for el in verified_root.iter():
        if _local(el.tag) == "NameID" and (el.text or "").strip():
            nameid = el.text.strip()
            break
    if not nameid:
        raise ValueError("NameID missing in SAMLResponse")

    replay_key = (
        f"id:{assertion_ids[0]}"
        if assertion_ids
        else f"sha256:{hashlib.sha256(xml_bytes).hexdigest()}"
    )
    _consume_assertion_id(replay_key, ttl_sec=replay_ttl, db=db)

    attrs: dict[str, str] = {}
    for el in verified_root.iter():
        if _local(el.tag) == "Attribute":
            name = el.get("Name") or el.get("FriendlyName") or ""
            vals = [
                (c.text or "").strip()
                for c in el
                if _local(c.tag) == "AttributeValue" and (c.text or "").strip()
            ]
            if name and vals:
                attrs[name] = vals[0]

    username = (
        attrs.get("uid")
        or attrs.get("username")
        or attrs.get("http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name")
        or attrs.get("email")
        or attrs.get("mail")
        or nameid
    )
    if "@" in username:
        username = username.split("@", 1)[0]
    username = "".join(c if c.isalnum() or c in "._-" else "_" for c in username.strip())[:64]
    if not username:
        username = f"saml_{secrets.token_hex(4)}"

    return {"nameid": nameid, "username": username}


def resolve_or_create_saml_user(db: Session, *, nameid: str, username: str) -> UserRow:
    row = db.scalars(select(UserRow).where(UserRow.saml_nameid == nameid)).first()
    if row is not None:
        return row

    existing = db.scalars(select(UserRow).where(UserRow.username == username)).first()
    if existing is not None:
        # 禁止仅凭同名/邮箱前缀自动绑定已有本地账号（防账号接管）
        username = f"{username}_{secrets.token_hex(2)}"

    if not saml_auto_provision():
        raise PermissionError(msg.AUTH_SAML_USER_NOT_PROVISIONED)

    base = username
    n = 0
    while db.scalars(select(UserRow).where(UserRow.username == username)).first():
        n += 1
        username = f"{base}_{n}"

    row = UserRow(
        id=new_id(),
        username=username,
        password_hash=hash_password(secrets.token_urlsafe(24)),
        role=saml_default_role(),
        saml_nameid=nameid,
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        db.rollback()
        raced = db.scalars(select(UserRow).where(UserRow.saml_nameid == nameid)).first()
        if raced is not None:
            return raced
        raise


def complete_saml_login(
    db: Session,
    *,
    saml_response_b64: str,
    expected_in_response_to: str = "",
) -> TokenOut:
    _require()
    claims = parse_saml_response(
        saml_response_b64,
        expected_in_response_to=expected_in_response_to,
        db=db,
    )
    user = resolve_or_create_saml_user(db, nameid=claims["nameid"], username=claims["username"])
    from .session_tokens import issue_session

    return issue_session(db, user)


def frontend_success_redirect(
    token: TokenOut, *, include_refresh: bool = False
) -> str:
    """把短期 access 放进 URL fragment，避免进 access log / Referer；refresh 走 HttpOnly Cookie。"""
    base = saml_frontend_redirect().strip() or "/"
    if "#" in base:
        base = base.split("#", 1)[0]
    base = base.rstrip("/") or ""
    params = {
        "saml": "1",
        "access_token": token.access_token,
        "username": token.user.username,
        "role": token.user.role,
        "user_id": token.user.id,
    }
    if include_refresh and token.refresh_token:
        params["refresh_token"] = token.refresh_token
    q = urlencode(params)
    return f"{base}/#{q}" if base else f"/#{q}"
