"""Stdio MCP server exposing controlled webpage probes and script dry-run checks to the sub-agent."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import sandbox

MAX_PROBE_CALLS = 14
MAX_TEST_CALLS = 5

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "probe_http",
        "description": (
            "Send an HTTP(S) request via the isolated sandbox to inspect HTML, JSON APIs, sitemaps, or image headers. "
            "Returns status, content_type, links, images, embedded_scripts, html_digest, or json_shape/json_preview."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Target HTTP(S) URL to inspect."},
                "method": {"type": "string", "enum": ["GET", "POST"], "default": "GET"},
                "headers": {"type": "object", "additionalProperties": {"type": "string"}},
                "body": {"type": "string", "description": "Optional request body for POST APIs."},
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "probe_browser",
        "description": (
            "Open a page in headless Chromium via the isolated sandbox, capture XHR/Fetch JSON API calls, "
            "semantic DOM containers, pagination/load-more controls, embedded scripts, and rendered image elements."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Target HTTP(S) webpage URL."},
                "wait_ms": {"type": "integer", "default": 2000},
                "scroll_steps": {"type": "integer", "default": 1},
                "click_selector": {"type": "string", "description": "Optional CSS selector to click before reading DOM/XHR."},
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "test_collector_script",
        "description": (
            "Run a candidate standalone Python/Playwright script inside the isolated sandbox in trial mode "
            "(max_pages<=3, max_items<=12) and verify sample JPEG/PNG downloads."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "script_code": {"type": "string", "description": "Complete Python script defining def collect(ctx): ..."},
                "entry_url": {"type": "string", "description": "Entry URL passed to ctx['entry_url']."},
                "max_pages": {"type": "integer", "default": 2},
                "max_items": {"type": "integer", "default": 8},
            },
            "required": ["script_code", "entry_url"],
            "additionalProperties": False,
        },
    },
]


class ProbeBudgetError(ValueError):
    """Raised when the sub-agent exceeds its allowed probe or dry-run tool budget."""


class ProbeSession:
    """Stateful tool executor shared by both MCP stdio and Responses function-calling loops."""

    def __init__(self, *, entry_url: str, state_file: Path | None = None, credentials: dict[str, Any] | None = None):
        self.entry_url = entry_url
        self.state_file = state_file
        self.credentials = credentials or {}
        self.state = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        if self.state_file and self.state_file.is_file():
            try:
                loaded = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded
            except ValueError:
                pass
        return {
            "probe_calls": 0,
            "test_calls": 0,
            "visited_urls": [],
            "last_passing_sha256": "",
            "last_passing_script": "",
            "last_trial": None,
        }

    def _save_state(self) -> None:
        if not self.state_file:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.state_file)

    @staticmethod
    def _validate_url(raw: str) -> str:
        url = (raw or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("URL must be a valid http(s) URL")
        return url

    def _creds(self) -> tuple[dict[str, str], str]:
        headers = self.credentials.get("headers") if isinstance(self.credentials.get("headers"), dict) else {}
        cookies = str(self.credentials.get("cookies") or "")
        return headers, cookies

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        headers, cookies = self._creds()
        if name == "probe_http":
            if self.state["probe_calls"] >= MAX_PROBE_CALLS:
                raise ProbeBudgetError(f"已达到探测次数上限（{MAX_PROBE_CALLS} 次），请基于已有发现编写脚本或给出结论。")
            url = self._validate_url(str(arguments.get("url") or ""))
            self.state["probe_calls"] += 1
            if url not in self.state["visited_urls"]:
                self.state["visited_urls"].append(url)
            req_headers = {**headers, **(arguments.get("headers") or {})}
            result = sandbox.probe_http(
                url,
                method=str(arguments.get("method") or "GET"),
                headers=req_headers,
                body=arguments.get("body"),
                cookies=cookies,
            )
            self._save_state()
            return result

        if name == "probe_browser":
            if self.state["probe_calls"] >= MAX_PROBE_CALLS:
                raise ProbeBudgetError(f"已达到探测次数上限（{MAX_PROBE_CALLS} 次），请基于已有发现编写脚本或给出结论。")
            url = self._validate_url(str(arguments.get("url") or ""))
            self.state["probe_calls"] += 1
            if url not in self.state["visited_urls"]:
                self.state["visited_urls"].append(url)
            result = sandbox.probe_browser(
                url,
                wait_ms=int(arguments.get("wait_ms") or 2000),
                scroll_steps=int(arguments.get("scroll_steps") or 1),
                click_selector=str(arguments.get("click_selector") or ""),
                headers=headers,
                cookies=cookies,
            )
            self._save_state()
            return result

        if name == "test_collector_script":
            if self.state["test_calls"] >= MAX_TEST_CALLS:
                raise ProbeBudgetError(f"已达到脚本试跑次数上限（{MAX_TEST_CALLS} 次），请输出最终结果。")
            script_code = str(arguments.get("script_code") or "")
            entry_url = self._validate_url(str(arguments.get("entry_url") or self.entry_url))
            self.state["test_calls"] += 1
            trial = sandbox.run_script(
                script_code,
                entry_url=entry_url,
                max_pages=max(1, min(int(arguments.get("max_pages") or 2), 3)),
                max_items=max(1, min(int(arguments.get("max_items") or 8), 12)),
                mode="trial",
                headers=headers,
                cookies=cookies,
                timeout_seconds=90,
                verify_trial_samples=True,
            )
            summary_trial = {
                "ok": trial["ok"],
                "timed_out": trial["timed_out"],
                "returncode": trial["returncode"],
                "item_count": trial["item_count"],
                "page_count": trial["page_count"],
                "errors": trial["errors"][:5],
                "gates": trial["gates"][:3],
                "done": trial["done"],
                "trial_checks": trial["trial_checks"],
                "sample_items": [
                    {k: v for k, v in item.items() if k != "artifact_b64"}
                    for item in trial["events"]
                    if item.get("event") == "item"
                ][:5],
                "stdout_tail": trial["stdout"][-1500:],
                "stderr_tail": trial["stderr"][-1500:],
            }
            valid_images = [c for c in trial["trial_checks"] if c.get("valid")]
            if trial["ok"] and valid_images:
                self.state["last_passing_sha256"] = hashlib.sha256(script_code.encode("utf-8")).hexdigest()
                self.state["last_passing_script"] = script_code
                self.state["last_trial"] = summary_trial
            self._save_state()
            return summary_trial

        raise ValueError(f"Unknown tool: {name}")


def _mcp_response(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _mcp_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def serve_stdio(session: ProbeSession) -> None:
    """Serve newline-delimited JSON-RPC MCP requests over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if req_id is None:
            # Notification such as notifications/initialized requires no reply.
            continue
        if method == "initialize":
            reply = _mcp_response(
                req_id,
                {
                    "protocolVersion": str(params.get("protocolVersion") or "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "webprobe", "version": "1.0.0"},
                },
            )
        elif method == "ping":
            reply = _mcp_response(req_id, {})
        elif method == "tools/list":
            reply = _mcp_response(req_id, {"tools": TOOL_DEFINITIONS})
        elif method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                output = session.call_tool(tool_name, tool_args)
                reply = _mcp_response(
                    req_id,
                    {"content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}], "isError": False},
                )
            except Exception as exc:
                reply = _mcp_response(
                    req_id,
                    {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                )
        else:
            reply = _mcp_error(req_id, -32601, f"Method not found: {method}")
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def main() -> None:
    entry_url = os.getenv("PROBE_ENTRY_URL", "")
    state_raw = os.getenv("PROBE_STATE_FILE", "")
    creds_raw = os.getenv("PROBE_CREDS_FILE", "")
    credentials = {}
    if creds_raw and Path(creds_raw).is_file():
        try:
            credentials = json.loads(Path(creds_raw).read_text(encoding="utf-8"))
        except Exception:
            credentials = {}
    session = ProbeSession(
        entry_url=entry_url,
        state_file=Path(state_raw) if state_raw else None,
        credentials=credentials,
    )
    serve_stdio(session)


if __name__ == "__main__":
    main()
