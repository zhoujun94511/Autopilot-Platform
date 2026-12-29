"""GitHub & GitLab Commit Status Adapters with SSRF validation and bounded timeout."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote, urljoin

from autopilot_platform.core.webhook_security import pin_webhook_url, validate_webhook_url

_GITHUB_DEFAULT_API = "https://api.github.com"
_GITLAB_DEFAULT_API = "https://gitlab.com"
_SHA_RE = re.compile(r"^[0-9A-Za-z._-]{4,128}$")

_GITHUB_STATE_MAP: dict[str, str] = {
    "pending": "pending",
    "running": "pending",
    "queued": "pending",
    "success": "success",
    "passed": "success",
    "failure": "failure",
    "failed": "failure",
    "error": "error",
    "canceled": "error",
    "cancelled": "error",
}

_GITLAB_STATE_MAP: dict[str, str] = {
    "pending": "pending",
    "queued": "pending",
    "running": "running",
    "success": "success",
    "passed": "success",
    "failed": "failed",
    "failure": "failed",
    "error": "failed",
    "canceled": "canceled",
    "cancelled": "canceled",
}


def _validate_repo_and_sha(provider: str, repo: str, sha: str) -> tuple[str, str]:
    clean_repo = (repo or "").strip().strip("/")
    clean_sha = (sha or "").strip()
    if not clean_repo or ".." in clean_repo or " " in clean_repo:
        raise ValueError("repo 格式无效")
    if provider == "github" and "/" not in clean_repo:
        raise ValueError("GitHub repo 必须为 owner/repo 格式")
    if not clean_sha or not _SHA_RE.match(clean_sha) or ".." in clean_sha:
        raise ValueError("commit sha 格式无效")
    return clean_repo, clean_sha


def build_git_status_request(
    provider: str,
    *,
    repo: str,
    sha: str,
    state: str,
    target_url: str = "",
    description: str = "",
    context: str = "autopilot/tests",
    token: str = "",
    api_base_url: str = "",
) -> dict[str, Any]:
    """Build URL, headers, and JSON payload for GitHub or GitLab commit status APIs."""
    prov = (provider or "").strip().lower()
    if prov not in ("github", "gitlab"):
        raise ValueError(f"不支持的 Git 平台: {provider!r}（仅支持 github / gitlab）")

    clean_repo, clean_sha = _validate_repo_and_sha(prov, repo, sha)
    raw_state = (state or "").strip().lower()
    clean_target = (target_url or "").strip()
    clean_desc = (description or "").strip()
    clean_ctx = (context or "autopilot/tests").strip() or "autopilot/tests"
    clean_token = (token or "").strip()

    if prov == "github":
        mapped = _GITHUB_STATE_MAP.get(raw_state)
        if not mapped:
            raise ValueError(f"无效的 GitHub commit status state: {state!r}")
        base = (api_base_url or _GITHUB_DEFAULT_API).strip().rstrip("/")
        validate_webhook_url(base, resolve=False)
        url = f"{base}/repos/{clean_repo}/statuses/{clean_sha}"
        headers: dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "AutoPilot-Platform/1",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if clean_token:
            headers["Authorization"] = f"Bearer {clean_token}"
        payload: dict[str, Any] = {
            "state": mapped,
            "description": clean_desc[:140],
            "context": clean_ctx,
        }
        if clean_target:
            payload["target_url"] = clean_target
        return {
            "provider": "github",
            "url": url,
            "headers": headers,
            "payload": payload,
        }

    # gitlab
    mapped = _GITLAB_STATE_MAP.get(raw_state)
    if not mapped:
        raise ValueError(f"无效的 GitLab commit status state: {state!r}")
    base = (api_base_url or _GITLAB_DEFAULT_API).strip().rstrip("/")
    validate_webhook_url(base, resolve=False)
    encoded_repo = quote(clean_repo, safe="")
    url = f"{base}/api/v4/projects/{encoded_repo}/statuses/{clean_sha}"
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "AutoPilot-Platform/1",
    }
    if clean_token:
        headers["PRIVATE-TOKEN"] = clean_token
    payload = {
        "state": mapped,
        "description": clean_desc[:255],
        "name": clean_ctx,
    }
    if clean_target:
        payload["target_url"] = clean_target
    return {
        "provider": "gitlab",
        "url": url,
        "headers": headers,
        "payload": payload,
    }


def post_git_commit_status(
    provider: str,
    *,
    repo: str,
    sha: str,
    state: str,
    target_url: str = "",
    description: str = "",
    context: str = "autopilot/tests",
    token: str = "",
    api_base_url: str = "",
    timeout_sec: float = 10.0,
) -> tuple[bool, int | None, str]:
    """POST commit status to GitHub or GitLab with SSRF validation and bounded timeout."""
    req = build_git_status_request(
        provider,
        repo=repo,
        sha=sha,
        state=state,
        target_url=target_url,
        description=description,
        context=context,
        token=token,
        api_base_url=api_base_url,
    )
    try:
        import httpx
    except ImportError:
        return False, None, "httpx not installed"

    bounded_timeout = max(1.0, min(30.0, float(timeout_sec)))
    body = json.dumps(req["payload"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    current_url = str(req["url"])
    base_headers = dict(req["headers"])

    try:
        with httpx.Client(timeout=bounded_timeout, follow_redirects=False) as client:
            response: httpx.Response | None = None
            for _ in range(3):
                pinned = pin_webhook_url(current_url)
                req_headers = dict(base_headers)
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
            return False, response.status_code, f"HTTP {response.status_code}: {(response.text or '')[:200]}"
    except (httpx.HTTPError, ValueError, OSError, RuntimeError) as exc:
        return False, None, str(exc)[:500]
