"""Reliable Webhook Outbox, Exponential Backoff Retry, and Per-Project Subscriptions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.orm import Session

from autopilot_platform.core.webhook_security import pin_webhook_url, validate_webhook_url

from ..core.models import WebhookDeliveryRow, WebhookSubscriptionRow, utcnow
from ..core.settings import jwt_secret
from . import runtime_config

logger = logging.getLogger(__name__)

_FALLBACK_ENC_PREFIX = "enc:wh1:"
_BASE_BACKOFF_SEC = 30
_MAX_BACKOFF_SEC = 3600
_DEFAULT_MAX_ATTEMPTS = 5
_DELIVERY_LEASE_SEC = 60


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fallback_fernet():
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    material = (jwt_secret() or "autopilot-webhook-fallback").encode("utf-8")
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"autopilot-mc-webhook-secret-v1",
        info=b"webhook-secret",
    ).derive(material)
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_webhook_secret(plain: str) -> str:
    """Encrypt a webhook signing secret using runtime_config Fernet or settings secret."""
    text = (plain or "").strip()
    if not text:
        return ""
    if text.startswith("enc:v1:") or text.startswith(_FALLBACK_ENC_PREFIX):
        return text
    if runtime_config.has_secure_config_secret_material():
        return runtime_config.encrypt_secret(text)
    token = _fallback_fernet().encrypt(text.encode("utf-8")).decode("ascii")
    return _FALLBACK_ENC_PREFIX + token


def decrypt_webhook_secret(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if text.startswith("enc:v1:"):
        return runtime_config.decrypt_secret(text)
    if text.startswith(_FALLBACK_ENC_PREFIX):
        from cryptography.fernet import InvalidToken

        raw = text[len(_FALLBACK_ENC_PREFIX) :].encode("ascii")
        try:
            return _fallback_fernet().decrypt(raw).decode("utf-8")
        except (InvalidToken, ValueError, TypeError, UnicodeDecodeError) as exc:
            logger.warning("webhook secret decrypt failed: %s", exc)
            return ""
    return text


def sign_webhook_payload(body: bytes, secret: str) -> str:
    dig = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={dig}"


def compute_retry_backoff_seconds(attempt_count: int) -> int:
    """Exponential backoff: 30s * 2^(attempt-1), capped at 1h (3600s)."""
    attempt = max(1, int(attempt_count))
    delay = _BASE_BACKOFF_SEC * (2 ** (attempt - 1))
    return min(_MAX_BACKOFF_SEC, delay)


def parse_subscription_events(events_json: str | None) -> list[str]:
    raw = (events_json or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x).strip() for x in parsed if str(x or "").strip()]


def _subscription_matches_event(sub: WebhookSubscriptionRow, event: str) -> bool:
    events = parse_subscription_events(sub.events_json)
    if not events or "*" in events:
        return True
    return event in events


def find_matching_subscriptions(
    db: Session,
    *,
    event: str,
    project_id: str = "",
    org_id: str = "",
) -> list[WebhookSubscriptionRow]:
    clean_proj = (project_id or "").strip()
    clean_org = (org_id or "").strip()

    conditions: list[ColumnElement[bool]] = [
        (WebhookSubscriptionRow.project_id == "") & (WebhookSubscriptionRow.org_id == "")
    ]
    if clean_org:
        conditions.append(
            (WebhookSubscriptionRow.project_id == "")
            & (WebhookSubscriptionRow.org_id == clean_org)
        )
    if clean_proj:
        conditions.append(WebhookSubscriptionRow.project_id == clean_proj)

    rows = db.scalars(
        select(WebhookSubscriptionRow)
        .where(WebhookSubscriptionRow.enabled.is_(True), or_(*conditions))
        .order_by(WebhookSubscriptionRow.created_at.asc())
    ).all()
    return [r for r in rows if _subscription_matches_event(r, event)]


def deliver_webhook_http(
    url: str,
    body: bytes,
    *,
    event: str,
    secret: str = "",
    timeout_sec: float = 10.0,
) -> tuple[bool, int | None, str]:
    """Deliver a webhook payload via SSRF-pinned HTTP POST."""
    try:
        import httpx
    except ImportError:
        return False, None, "httpx not installed"

    current_url = (url or "").strip()
    if not current_url:
        return False, None, "empty webhook url"

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "User-Agent": "AutoPilot-MC-Webhook/1",
        "X-MC-Event": event,
    }
    if secret:
        headers["X-MC-Signature"] = sign_webhook_payload(body, secret)

    bounded_timeout = max(1.0, min(30.0, float(timeout_sec)))
    try:
        with httpx.Client(timeout=bounded_timeout, follow_redirects=False) as client:
            response: httpx.Response | None = None
            for _ in range(4):
                pinned = pin_webhook_url(current_url)
                req_headers = dict(headers)
                if pinned.host_header:
                    req_headers["Host"] = pinned.host_header
                extensions: dict[str, Any] = {}
                if pinned.sni_hostname:
                    extensions["sni_hostname"] = pinned.sni_hostname
                response = client.post(
                    pinned.url,
                    content=body,
                    headers=req_headers,
                    extensions=extensions or None,
                )
                if response.status_code not in (301, 302, 303, 307, 308):
                    break
                location = (response.headers.get("location") or "").strip()
                if not location:
                    return False, response.status_code, "redirect without location"
                current_url = urljoin(current_url, location)
            else:
                return False, None, "exceeded redirect limit"

            if response is None:
                return False, None, "no response"
            if 200 <= response.status_code < 300:
                return True, response.status_code, ""
            snippet = (response.text or "")[:200]
            return False, response.status_code, f"HTTP {response.status_code}: {snippet}"
    except (httpx.HTTPError, ValueError, OSError, RuntimeError) as exc:
        return False, None, str(exc)[:500]


def enqueue_webhook_deliveries(
    db: Session,
    *,
    event: str,
    payload: dict[str, Any],
    job_id: str = "",
    project_id: str = "",
    org_id: str = "",
    extra_url: str = "",
    extra_secret: str = "",
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
    attempt_immediate: bool = False,
) -> list[WebhookDeliveryRow]:
    """Persist pending WebhookDeliveryRow records for matching subscriptions and optional extra_url."""
    now = utcnow()
    payload_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    matched = find_matching_subscriptions(
        db,
        event=event,
        project_id=project_id,
        org_id=org_id,
    )

    created: list[WebhookDeliveryRow] = []
    seen_urls: set[str] = set()
    for sub in matched:
        target_url = (sub.url or "").strip()
        if not target_url:
            continue
        seen_urls.add(target_url)
        row = WebhookDeliveryRow(
            subscription_id=sub.id,
            job_id=(job_id or "").strip(),
            event=event,
            url=target_url,
            secret_enc=sub.secret_enc or "",
            payload_json=payload_str,
            status="pending",
            attempt_count=0,
            max_attempts=max(1, int(max_attempts)),
            next_retry_at=now,
            created_at=now,
        )
        db.add(row)
        created.append(row)

    clean_extra = (extra_url or "").strip()
    if clean_extra and clean_extra not in seen_urls:
        try:
            validated_extra = validate_webhook_url(clean_extra, resolve=False)
        except ValueError as exc:
            logger.warning("skip invalid extra_url %s: %s", clean_extra, exc)
            validated_extra = ""
        if validated_extra:
            row = WebhookDeliveryRow(
                subscription_id="",
                job_id=(job_id or "").strip(),
                event=event,
                url=validated_extra,
                secret_enc=encrypt_webhook_secret(extra_secret) if extra_secret else "",
                payload_json=payload_str,
                status="pending",
                attempt_count=0,
                max_attempts=max(1, int(max_attempts)),
                next_retry_at=now,
                created_at=now,
            )
            db.add(row)
            created.append(row)

    if created:
        try:
            db.commit()
        except Exception:
            db.rollback()
            raise
        for r in created:
            db.refresh(r)

    if attempt_immediate and created:
        process_pending_webhooks(db, limit=len(created))
        for r in created:
            db.refresh(r)

    return created


def process_pending_webhooks(
    db: Session,
    *,
    limit: int = 20,
    now: datetime | None = None,
    lease_sec: int = _DELIVERY_LEASE_SEC,
) -> dict[str, int]:
    """Deliver due pending WebhookDeliveryRow records with exponential backoff and dead-lettering.

    Phase 1 claims due ``pending`` rows (and lease-expired ``sending`` rows for crash recovery)
    in a short transaction and commits immediately so no DB row lock is held during HTTP I/O.
    Phase 2 performs HTTP POST deliveries completely outside any DB transaction.
    Phase 3 records each delivery outcome in a short DB commit.
    """
    current = _as_utc(now) if now is not None else utcnow()
    batch_limit = max(1, int(limit))
    lease_until = current + timedelta(seconds=max(5, int(lease_sec)))

    # Phase 1: Claim due pending rows (or expired 'sending' rows) in a short transaction.
    stmt = (
        select(WebhookDeliveryRow)
        .where(
            WebhookDeliveryRow.status.in_(("pending", "sending")),
            or_(
                WebhookDeliveryRow.next_retry_at.is_(None),
                WebhookDeliveryRow.next_retry_at <= current,
            ),
        )
        .order_by(WebhookDeliveryRow.created_at.asc())
        .limit(batch_limit)
    )
    bind = db.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect and dialect != "sqlite":
        stmt = stmt.with_for_update(skip_locked=True)

    due = list(db.scalars(stmt).all())

    stats = {"processed": 0, "delivered": 0, "retried": 0, "dead": 0}
    if not due:
        return stats

    claimed: list[tuple[str, str, str, str, str, int, int]] = []
    for row in due:
        row.status = "sending"
        row.next_retry_at = lease_until
        claimed.append(
            (
                str(row.id),
                str(row.url or ""),
                str(row.event or ""),
                str(row.secret_enc or ""),
                str(row.payload_json or "{}"),
                int(row.attempt_count or 0),
                max(1, int(row.max_attempts or _DEFAULT_MAX_ATTEMPTS)),
            )
        )
    db.commit()

    # Phase 2: Perform HTTP deliveries outside any DB transaction / row lock.
    outcomes: list[tuple[str, bool, int | None, str, int, int]] = []
    for delivery_id, url, event, secret_enc, payload_json, prev_attempts, max_att in claimed:
        secret = decrypt_webhook_secret(secret_enc)
        body = payload_json.encode("utf-8")
        ok, status_code, err = deliver_webhook_http(
            url,
            body,
            event=event,
            secret=secret,
        )
        outcomes.append((delivery_id, ok, status_code, err, prev_attempts + 1, max_att))

    # Phase 3: Persist delivery outcomes in short commits.
    for delivery_id, ok, status_code, err, next_attempts, max_att in outcomes:
        row = db.get(WebhookDeliveryRow, delivery_id)
        if row is None or row.status != "sending":
            continue
        stats["processed"] += 1
        row.attempt_count = next_attempts
        row.last_status_code = status_code
        if ok:
            row.status = "delivered"
            row.last_error = ""
            row.delivered_at = current
            row.next_retry_at = None
            stats["delivered"] += 1
        else:
            row.last_error = (err or "delivery failed")[:1000]
            if row.attempt_count >= max_att:
                row.status = "dead"
                row.next_retry_at = None
                stats["dead"] += 1
            else:
                delay_sec = compute_retry_backoff_seconds(row.attempt_count)
                row.status = "pending"
                row.next_retry_at = current + timedelta(seconds=delay_sec)
                stats["retried"] += 1
        db.commit()

    return stats
