"""Client and local fallback wrapper for the isolated script-sandbox service."""
from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .. import config as config_store
from .. import db as storage
from ..infrastructure import fetch

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_SANDBOX_RUNNER_ROOT = _BACKEND_DIR / "sandbox_runner"


def _ensure_runner_imported():
    if str(_BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(_BACKEND_DIR))
    from sandbox_runner import executor, probes

    return executor, probes


def sandbox_url() -> str:
    return os.getenv("SANDBOX_URL", "").strip().rstrip("/")


def is_configured() -> bool:
    return bool(sandbox_url()) or _SANDBOX_RUNNER_ROOT.is_dir()


def _headers() -> dict[str, str]:
    token = os.getenv("SANDBOX_AUTH_TOKEN", "").strip()
    return {"X-Sandbox-Token": token} if token else {}


def record_health(ok: bool, detail: str = "") -> None:
    payload = json.dumps({"ok": bool(ok), "detail": detail[:300], "at": storage.now()}, ensure_ascii=False)
    with storage.connect() as db:
        db.execute(
            "INSERT INTO app_settings(key,value) VALUES('runtime.sandbox_health',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (payload,),
        )


def check_health() -> dict[str, Any]:
    url = sandbox_url()
    if not url:
        available = _SANDBOX_RUNNER_ROOT.is_dir()
        return {"configured": available, "available": available, "mode": "local" if available else "unavailable"}
    try:
        with httpx.Client(timeout=4.0) as client:
            resp = client.get(f"{url}/health", headers=_headers())
            resp.raise_for_status()
            data = resp.json()
        record_health(True)
        return {"configured": True, "available": bool(data.get("ok", True)), "mode": "remote"}
    except Exception as exc:
        detail = str(exc)
        try:
            record_health(False, detail)
        except Exception:
            pass
        return {"configured": True, "available": False, "mode": "remote", "detail": detail}


def is_available() -> bool:
    url = sandbox_url()
    if not url:
        return _SANDBOX_RUNNER_ROOT.is_dir()
    raw = config_store._stored_setting("runtime.sandbox_health")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("ok"):
                return True
        except ValueError:
            pass
    return bool(check_health().get("available"))


def _assert_local_destination(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError("无效的公开网址")
    fetch._source_destination(url, {host}, public_only=False)


def _post_sandbox(path: str, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    url = sandbox_url()
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(f"{url}{path}", json=payload, headers=_headers())
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail") or resp.text
        except ValueError:
            detail = resp.text
        raise ValueError(f"沙箱服务失败（HTTP {resp.status_code}）：{str(detail)[:500]}")
    return resp.json()


def validate_script(script_code: str) -> None:
    executor, _ = _ensure_runner_imported()
    executor.validate_script_source(script_code)


def probe_http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: str | None = None,
    cookies: str = "",
    verify_tls: bool = False,
) -> dict[str, Any]:
    if sandbox_url():
        return _post_sandbox(
            "/probe/http",
            {
                "url": url,
                "method": method,
                "headers": headers or {},
                "body": body,
                "cookies": cookies,
                "verify_tls": verify_tls,
            },
            timeout=45.0,
        )
    _assert_local_destination(url)
    _, probes = _ensure_runner_imported()
    return probes.probe_http(
        url,
        method=method,
        headers=headers,
        body=body,
        cookies=cookies,
        verify_tls=verify_tls,
    )


def probe_browser(
    url: str,
    *,
    wait_ms: int = 2000,
    scroll_steps: int = 1,
    click_selector: str = "",
    headers: dict[str, str] | None = None,
    cookies: str = "",
    timeout_ms: int = 35_000,
) -> dict[str, Any]:
    if sandbox_url():
        return _post_sandbox(
            "/probe/browser",
            {
                "url": url,
                "wait_ms": wait_ms,
                "scroll_steps": scroll_steps,
                "click_selector": click_selector,
                "headers": headers or {},
                "cookies": cookies,
                "timeout_ms": timeout_ms,
            },
            timeout=max(60.0, timeout_ms / 1000 + 25.0),
        )
    _assert_local_destination(url)
    _, probes = _ensure_runner_imported()
    return probes.probe_browser(
        url,
        wait_ms=wait_ms,
        scroll_steps=scroll_steps,
        click_selector=click_selector,
        extra_headers=headers,
        cookies=cookies,
        timeout_ms=timeout_ms,
    )


def run_script(
    script_code: str,
    *,
    entry_url: str,
    cursor: str = "",
    max_pages: int = 2,
    max_items: int = 10,
    max_events: int = 5000,
    mode: str = "trial",
    max_image_bytes: int = 20 * 1024 * 1024,
    headers: dict[str, str] | None = None,
    cookies: str = "",
    completed_urls: list[str] | None = None,
    timeout_seconds: int = 90,
    verify_trial_samples: bool = True,
) -> dict[str, Any]:
    if sandbox_url():
        return _post_sandbox(
            "/run-script",
            {
                "script_code": script_code,
                "entry_url": entry_url,
                "cursor": cursor,
                "max_pages": max_pages,
                "max_items": max_items,
                "max_events": max_events,
                "mode": mode,
                "max_image_bytes": max_image_bytes,
                "headers": headers or {},
                "cookies": cookies,
                "completed_urls": list(completed_urls or []),
                "timeout_seconds": timeout_seconds,
                "verify_trial_samples": verify_trial_samples,
            },
            timeout=timeout_seconds + 30.0,
        )
    _assert_local_destination(entry_url)
    executor, _ = _ensure_runner_imported()
    return executor.run_collection_script(
        script_code,
        entry_url=entry_url,
        cursor=cursor,
        max_pages=max_pages,
        max_items=max_items,
        max_events=max_events,
        mode=mode,
        max_image_bytes=max_image_bytes,
        headers=headers,
        cookies=cookies,
        completed_urls=completed_urls,
        timeout_seconds=timeout_seconds,
        verify_trial_samples=verify_trial_samples,
    )


def fetch_media(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    cookies: str = "",
    max_bytes: int = 20 * 1024 * 1024,
    verify_tls: bool = True,
) -> tuple[bytes, str, str]:
    if sandbox_url():
        data = _post_sandbox(
            "/fetch-media",
            {
                "url": url,
                "headers": headers or {},
                "cookies": cookies,
                "max_bytes": max_bytes,
                "verify_tls": verify_tls,
            },
            timeout=60.0,
        )
        return base64.b64decode(data["content_b64"]), data["content_type"], data["final_url"]
    _assert_local_destination(url)
    _, probes = _ensure_runner_imported()
    return probes.fetch_media(
        url,
        headers=headers,
        cookies=cookies,
        max_bytes=max_bytes,
        verify_tls=verify_tls,
    )
