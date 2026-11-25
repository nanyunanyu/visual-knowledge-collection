"""Execute generated standalone Python/Playwright collection scripts in an isolated temp workspace."""
from __future__ import annotations

import ast
import base64
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import probes

_DRIVER_CODE = r'''
import json
import os
import sys
import traceback
from pathlib import Path

WORK_DIR = Path(sys.argv[1]).resolve()
CONFIG_PATH = WORK_DIR / "ctx.json"
EVENTS_PATH = WORK_DIR / "events.jsonl"

sys.path.insert(0, str(WORK_DIR))

def emit(record):
    with EVENTS_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")

def main():
    ctx = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    ctx["work_dir"] = str(WORK_DIR)
    ctx["artifacts_dir"] = str(WORK_DIR / "artifacts")
    (WORK_DIR / "artifacts").mkdir(parents=True, exist_ok=True)
    import collect_source
    fn = getattr(collect_source, "collect", None)
    if not callable(fn):
        raise RuntimeError("collect_source.py must define callable collect(ctx)")
    result = fn(ctx)
    max_items = int(ctx.get("max_items") or 0)
    max_events = int(ctx.get("max_events") or 5000)
    emitted_items = 0
    emitted_events = 0
    if result is None:
        return
    for event in result:
        if not isinstance(event, dict):
            continue
        emitted_events += 1
        if emitted_events > max_events:
            emit({"event": "error", "fatal": False, "kind": "event_limit", "message": f"Exceeded max_events={max_events}"})
            break
        emit(event)
        if event.get("event") == "item":
            emitted_items += 1
            if max_items and emitted_items >= max_items:
                break

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        emit({
            "event": "error",
            "fatal": True,
            "kind": "runtime_error",
            "message": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()[-3000:],
        })
        sys.exit(1)
'''


class ScriptValidationError(ValueError):
    """Raised when generated script code fails static AST/contract validation."""


def validate_script_source(script_code: str) -> None:
    if not isinstance(script_code, str) or not script_code.strip():
        raise ScriptValidationError("脚本代码为空")
    if len(script_code) > 200_000:
        raise ScriptValidationError("脚本代码超过 200KB 限制")
    try:
        tree = ast.parse(script_code)
    except SyntaxError as exc:
        raise ScriptValidationError(f"脚本语法错误（第 {exc.lineno} 行）：{exc.msg}") from exc
    has_collect = any(
        isinstance(node, ast.FunctionDef) and node.name == "collect"
        for node in tree.body
    )
    if not has_collect:
        raise ScriptValidationError("脚本顶层必须定义函数 def collect(ctx):")


def _sanitized_env(work_dir: Path, *, proxy_url: str | None = None) -> dict[str, str]:
    allowed_keys = (
        "PATH",
        "LANG",
        "LC_ALL",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "PLAYWRIGHT_BROWSERS_PATH",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    )
    env = {key: os.environ[key] for key in allowed_keys if key in os.environ}
    home_dir = work_dir / "home"
    tmp_dir = work_dir / "tmp"
    home_dir.mkdir(exist_ok=True)
    tmp_dir.mkdir(exist_ok=True)
    env["HOME"] = str(home_dir)
    env["TMPDIR"] = str(tmp_dir)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if proxy_url:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[key] = proxy_url
    return env


def _safe_artifact_bytes(work_dir: Path, rel_path: str, max_image_bytes: int) -> bytes:
    artifacts_root = (work_dir / "artifacts").resolve()
    candidate = (work_dir / rel_path).resolve()
    if candidate != artifacts_root and not str(candidate).startswith(str(artifacts_root) + os.sep):
        # Also allow bare filename relative to artifacts/
        candidate = (artifacts_root / rel_path).resolve()
    if not str(candidate).startswith(str(artifacts_root) + os.sep) or not candidate.is_file():
        raise ValueError(f"无效的本地工件路径：{rel_path}")
    size = candidate.stat().st_size
    if size > max_image_bytes:
        raise ValueError(f"本地图片超过大小上限（{size:,} 字节）")
    return candidate.read_bytes()


def run_collection_script(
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
    proxy_url: str | None = None,
    verify_trial_samples: bool = True,
) -> dict[str, Any]:
    """Execute a generated script in an isolated temporary workspace and collect structured events."""
    validate_script_source(script_code)

    with tempfile.TemporaryDirectory(prefix="sbx-run-") as folder:
        work_dir = Path(folder).resolve()
        (work_dir / "collect_source.py").write_text(script_code, encoding="utf-8")
        (work_dir / "driver.py").write_text(_DRIVER_CODE, encoding="utf-8")
        ctx = {
            "entry_url": entry_url,
            "cursor": cursor,
            "max_pages": max_pages,
            "max_items": max_items,
            "max_events": max_events,
            "mode": mode,
            "headers": headers or {},
            "cookies": cookies,
            "completed_urls": list(completed_urls or []),
        }
        (work_dir / "ctx.json").write_text(json.dumps(ctx, ensure_ascii=False), encoding="utf-8")

        timed_out = False
        try:
            proc = subprocess.run(
                [sys.executable, str(work_dir / "driver.py"), str(work_dir)],
                cwd=str(work_dir),
                env=_sanitized_env(work_dir, proxy_url=proxy_url),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
            returncode = proc.returncode
            stdout = proc.stdout[-8000:]
            stderr = proc.stderr[-8000:]
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            returncode = -1
            stdout = (exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))[-4000:]
            stderr = (exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))[-4000:]

        events: list[dict[str, Any]] = []
        events_file = work_dir / "events.jsonl"
        if events_file.is_file():
            for line in events_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    if item.get("event") == "item" and item.get("local_file"):
                        try:
                            blob = _safe_artifact_bytes(work_dir, str(item["local_file"]), max_image_bytes)
                            item["artifact_b64"] = base64.b64encode(blob).decode("ascii")
                            item["artifact_bytes"] = len(blob)
                        except Exception as exc:
                            item["artifact_error"] = str(exc)
                    events.append(item)

    items = [ev for ev in events if ev.get("event") == "item"]
    pages = [ev for ev in events if ev.get("event") == "page"]
    errors = [ev for ev in events if ev.get("event") == "error"]
    gates = [ev for ev in events if ev.get("event") == "gate"]
    done = next((ev for ev in reversed(events) if ev.get("event") == "done"), None)

    trial_checks: list[dict[str, Any]] = []
    if mode == "trial" and verify_trial_samples:
        for item in items[:5]:
            source_url = str(item.get("image_url") or item.get("source_url") or "")
            check: dict[str, Any] = {"image_url": source_url, "valid": False}
            try:
                if item.get("artifact_b64"):
                    blob = base64.b64decode(item["artifact_b64"])
                    mime = "image/png" if blob.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
                elif source_url:
                    req_headers = item.get("request_headers") if isinstance(item.get("request_headers"), dict) else {}
                    blob, mime, resolved = probes.fetch_media(
                        source_url,
                        headers=req_headers,
                        cookies=cookies,
                        max_bytes=max_image_bytes,
                        proxy_url=proxy_url,
                    )
                    check["resolved_url"] = resolved
                else:
                    raise ValueError("条目缺少 image_url 或 local_file")
                if mime not in probes.IMAGE_TYPES:
                    raise ValueError(f"响应类型不是 JPEG/PNG：{mime}")
                info = probes.inspect_image_bytes(blob)
                check.update(info)
            except Exception as exc:
                check["error"] = str(exc)
            trial_checks.append(check)

    return {
        "ok": (not timed_out and returncode == 0 and not any(ev.get("fatal") for ev in errors)),
        "timed_out": timed_out,
        "returncode": returncode,
        "events": events,
        "item_count": len(items),
        "page_count": len(pages),
        "errors": errors,
        "gates": gates,
        "done": done,
        "trial_checks": trial_checks,
        "stdout": stdout,
        "stderr": stderr,
    }
