"""FastAPI service running inside the network-isolated script-sandbox container."""
from __future__ import annotations

import asyncio
import base64
import os
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from . import executor, probes

app = FastAPI(title="Collector Script Sandbox")

MAX_CONCURRENCY = max(1, int(os.getenv("SANDBOX_MAX_CONCURRENCY", "3")))
_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENCY)


def _proxy_url() -> str | None:
    value = (os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or "").strip()
    return value or None


def _require_token(token: str | None) -> None:
    expected = (os.getenv("SANDBOX_AUTH_TOKEN") or "").strip()
    if expected and token != expected:
        raise HTTPException(status_code=401, detail="Unauthorized sandbox call")


class HttpProbeRequest(BaseModel):
    url: str
    method: str = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    cookies: str = ""
    verify_tls: bool = False


class BrowserProbeRequest(BaseModel):
    url: str
    wait_ms: int = 2000
    scroll_steps: int = 1
    click_selector: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    cookies: str = ""
    timeout_ms: int = 35_000


class RunScriptRequest(BaseModel):
    script_code: str
    entry_url: str
    cursor: str = ""
    max_pages: int = 2
    max_items: int = 10
    max_events: int = 5000
    mode: str = "trial"
    max_image_bytes: int = 20 * 1024 * 1024
    headers: dict[str, str] = Field(default_factory=dict)
    cookies: str = ""
    completed_urls: list[str] = Field(default_factory=list)
    timeout_seconds: int = 90
    verify_trial_samples: bool = True


class FetchMediaRequest(BaseModel):
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    cookies: str = ""
    max_bytes: int = 20 * 1024 * 1024
    verify_tls: bool = True


@app.get("/health")
def health():
    return {"ok": True, "max_concurrency": MAX_CONCURRENCY}


@app.post("/probe/http")
async def probe_http(payload: HttpProbeRequest, x_sandbox_token: str | None = Header(default=None)):
    _require_token(x_sandbox_token)
    async with _SEMAPHORE:
        try:
            return await asyncio.to_thread(
                probes.probe_http,
                payload.url,
                method=payload.method,
                headers=payload.headers,
                body=payload.body,
                cookies=payload.cookies,
                verify_tls=payload.verify_tls,
                proxy_url=_proxy_url(),
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"HTTP probe failed: {exc}") from exc


@app.post("/probe/browser")
async def probe_browser(payload: BrowserProbeRequest, x_sandbox_token: str | None = Header(default=None)):
    _require_token(x_sandbox_token)
    async with _SEMAPHORE:
        try:
            return await asyncio.to_thread(
                probes.probe_browser,
                payload.url,
                wait_ms=payload.wait_ms,
                scroll_steps=payload.scroll_steps,
                click_selector=payload.click_selector,
                extra_headers=payload.headers,
                cookies=payload.cookies,
                timeout_ms=payload.timeout_ms,
                proxy_url=_proxy_url(),
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Browser probe failed: {exc}") from exc


@app.post("/run-script")
async def run_script(payload: RunScriptRequest, x_sandbox_token: str | None = Header(default=None)):
    _require_token(x_sandbox_token)
    async with _SEMAPHORE:
        try:
            return await asyncio.to_thread(
                executor.run_collection_script,
                payload.script_code,
                entry_url=payload.entry_url,
                cursor=payload.cursor,
                max_pages=payload.max_pages,
                max_items=payload.max_items,
                max_events=payload.max_events,
                mode=payload.mode,
                max_image_bytes=payload.max_image_bytes,
                headers=payload.headers,
                cookies=payload.cookies,
                completed_urls=payload.completed_urls,
                timeout_seconds=payload.timeout_seconds,
                proxy_url=_proxy_url(),
                verify_trial_samples=payload.verify_trial_samples,
            )
        except executor.ScriptValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Sandbox execution failed: {exc}") from exc


@app.post("/fetch-media")
async def fetch_media(payload: FetchMediaRequest, x_sandbox_token: str | None = Header(default=None)):
    _require_token(x_sandbox_token)
    async with _SEMAPHORE:
        try:
            blob, mime, final_url = await asyncio.to_thread(
                probes.fetch_media,
                payload.url,
                headers=payload.headers,
                cookies=payload.cookies,
                max_bytes=payload.max_bytes,
                verify_tls=payload.verify_tls,
                proxy_url=_proxy_url(),
            )
            return {
                "final_url": final_url,
                "content_type": mime,
                "bytes": len(blob),
                "content_b64": base64.b64encode(blob).decode("ascii"),
            }
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Media fetch failed: {exc}") from exc
