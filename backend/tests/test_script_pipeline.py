import importlib.util
import io
import json
import os
import shutil
import sys
from pathlib import Path
from threading import Event

import pytest
from PIL import Image

from test_app import VISION_RELATED, _png_bytes, backend, client, collector_vision, isolated_collector_db

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.collection import gallery as gallery_engine, manual, probe_mcp, runs, sandbox, script_author  # noqa: E402
from sandbox_runner import executor, probes  # noqa: E402


def _load_egress_proxy():
    spec = importlib.util.spec_from_file_location("egress_proxy", ROOT / "deploy" / "egress_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _solid_png_bytes(width=480, height=320, color=(40, 120, 200)):
    buf = io.BytesIO()
    img = Image.effect_noise((width, height), 45).convert("RGB")
    img.putpixel((0, 0), color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_egress_proxy_blocks_private_internal_and_rebinding_targets():
    proxy = _load_egress_proxy()

    for bad_host, bad_port in [
        ("localhost", 80),
        ("postgres", 5432),
        ("redis", 6379),
        ("api", 8001),
        ("127.0.0.1", 80),
        ("10.0.0.5", 443),
        ("192.168.1.9", 443),
        ("169.254.169.254", 80),
        ("::1", 443),
        ("service.internal", 80),
        ("example.org", 5432),
    ]:
        with pytest.raises(proxy.ProxyBlockedError):
            proxy.validate_and_resolve(bad_host, bad_port, resolver=lambda h, p, **_: [(0, 0, 0, "", ("127.0.0.1", p))])

    # Domain resolving only to private IP must be rejected; mixed DNS keeps only global IP.
    with pytest.raises(proxy.ProxyBlockedError):
        proxy.validate_and_resolve("rebind.example", 443, resolver=lambda *a, **kw: [(0, 0, 0, "", ("10.1.2.3", 443))])

    host, addrs = proxy.validate_and_resolve(
        "public.example",
        443,
        resolver=lambda *a, **kw: [(0, 0, 0, "", ("10.0.0.1", 443)), (0, 0, 0, "", ("93.184.216.34", 443))],
    )
    assert host == "public.example" and addrs == ["93.184.216.34"]


def test_sandbox_executor_strips_secrets_and_blocks_artifact_traversal(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret/db")
    monkeypatch.setenv("AGENT_API_KEY", "sk-secret-agent")
    monkeypatch.setenv("VISION_API_KEY", "sk-secret-vision")
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://secret/0")

    script = """
import os
from pathlib import Path

def collect(ctx):
    print("debug noise that should not break jsonl")
    leaked = {k: os.environ.get(k) for k in ("DATABASE_URL", "AGENT_API_KEY", "VISION_API_KEY", "CELERY_BROKER_URL")}
    out = Path(ctx["artifacts_dir"]) / "sample.png"
    out.write_bytes(b"\\x89PNG\\r\\n\\x1a\\n")
    yield {"event": "page", "url": ctx["entry_url"], "cursor": "p2"}
    yield {"event": "item", "image_url": "https://bioart.example/api/files/1", "local_file": "sample.png", "title": str(leaked)}
    yield {"event": "item", "image_url": "https://bioart.example/api/files/2", "local_file": "../../etc/passwd"}
    yield {"event": "done", "next_cursor": "p2", "exhausted": False}
"""
    res = executor.run_collection_script(
        script,
        entry_url="https://bioart.example/",
        mode="collect",
        verify_trial_samples=False,
    )
    assert res["ok"] is True
    assert res["item_count"] == 2
    items = [ev for ev in res["events"] if ev.get("event") == "item"]
    assert items[0]["title"] == "{'DATABASE_URL': None, 'AGENT_API_KEY': None, 'VISION_API_KEY': None, 'CELERY_BROKER_URL': None}"
    assert "artifact_b64" in items[0]
    assert "artifact_error" in items[1] and "artifact_b64" not in items[1]
    assert res["done"] == {"event": "done", "next_cursor": "p2", "exhausted": False}

    with pytest.raises(executor.ScriptValidationError):
        executor.validate_script_source("x = 1")


def test_probe_mcp_session_and_stdio_roundtrip(tmp_path, monkeypatch):
    png = _solid_png_bytes()
    monkeypatch.setattr(sandbox, "probe_http", lambda url, **kwargs: {"url": url, "status": 200, "content_type": "text/html"})
    monkeypatch.setattr(sandbox, "probe_browser", lambda url, **kwargs: {"url": url, "xhr_requests": [{"url": url + "api/list"}], "images": []})
    monkeypatch.setattr(
        sandbox,
        "run_script",
        lambda code, **kwargs: {
            "ok": True,
            "timed_out": False,
            "returncode": 0,
            "item_count": 1,
            "page_count": 1,
            "errors": [],
            "gates": [],
            "done": {"event": "done", "next_cursor": "", "exhausted": True},
            "trial_checks": [{"image_url": "https://atlas.example/api/img/1", "valid": True, "width": 480, "height": 320}],
            "events": [{"event": "item", "image_url": "https://atlas.example/api/img/1"}],
            "stdout": "",
            "stderr": "",
        },
    )

    state_file = tmp_path / "probe_state.json"
    session = probe_mcp.ProbeSession(
        entry_url="https://atlas.example/",
        state_file=state_file,
        credentials={"headers": {"Authorization": "Bearer secret"}, "cookies": "sid=xyz"},
    )
    stdin_payload = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "probe_browser", "arguments": {"url": "https://atlas.example/"}}}),
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "test_collector_script", "arguments": {"script_code": "def collect(ctx):\n yield {'event':'item'}\n", "entry_url": "https://atlas.example/"}}}),
    ]) + "\n"

    out = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_payload))
    monkeypatch.setattr(sys, "stdout", out)
    probe_mcp.serve_stdio(session)

    replies = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4]
    assert len(replies[1]["result"]["tools"]) == 3
    assert replies[2]["result"]["isError"] is False
    assert replies[3]["result"]["isError"] is False
    assert session.state["probe_calls"] == 1
    assert session.state["test_calls"] == 1
    assert session.state["last_passing_sha256"]
    assert "secret" not in state_file.read_text(encoding="utf-8")


def test_responses_authoring_fallback_runs_multi_turn_tool_calls(isolated_collector_db, monkeypatch):
    monkeypatch.setenv("AGENT_API_KEY", "agent-key")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-model")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(sandbox, "probe_http", lambda url, **kwargs: {"url": url, "status": 200, "html_digest": "<div>gallery</div>"})

    calls = []

    def fake_provider(url, api_key, action, body, *, timeout):
        calls.append(body)
        if len(calls) == 1:
            return {
                "status": "completed",
                "output": [{"type": "function_call", "call_id": "call-1", "name": "probe_http", "arguments": json.dumps({"url": "https://bioart.example/"})}],
            }
        return {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps({
                "status": "ready",
                "strategy_summary": "静态列表",
                "script_code": "def collect(ctx):\n    yield {'event': 'done', 'next_cursor': '', 'exhausted': True}\n",
                "media_hosts": ["bioart.example"],
                "notes": "",
            })}]}],
        }

    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", fake_provider)
    answer, state = backend.infrastructure.agent.run_authoring_agent(
        "probe",
        "sub-model",
        entry_url="https://bioart.example/",
    )
    assert len(calls) == 2
    assert answer["status"] == "ready"
    assert state["probe_calls"] == 1


def test_codex_authoring_zero_probe_calls_falls_back_to_responses(isolated_collector_db, monkeypatch):
    from subprocess import CompletedProcess

    monkeypatch.setenv("AGENT_API_KEY", "agent-key")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-model")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/local/bin/codex")
    monkeypatch.setattr(sandbox, "probe_http", lambda url, **kwargs: {"url": url, "status": 200, "html_digest": "<div>gallery</div>"})

    def fake_codex_run(command, *, input, text, capture_output, timeout, env, cwd):
        answer_path = Path(command[command.index("--output-last-message") + 1])
        answer_path.write_text(
            json.dumps({
                "status": "manual",
                "strategy_summary": "",
                "script_code": "",
                "media_hosts": [],
                "notes": "failed to spawn code-mode host (/usr/local/bin/codex-code-mode-host: No such file or directory)",
            }),
            encoding="utf-8",
        )
        return CompletedProcess(command, 0, stdout="", stderr="")

    calls = []

    def fake_provider(url, api_key, action, body, *, timeout):
        calls.append(body)
        if len(calls) == 1:
            return {
                "status": "completed",
                "output": [{"type": "function_call", "call_id": "call-1", "name": "probe_http", "arguments": json.dumps({"url": "https://bioart.example/"})}],
            }
        return {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps({
                "status": "ready",
                "strategy_summary": "直连兜底探测成功",
                "script_code": "def collect(ctx):\n    yield {'event': 'done', 'next_cursor': '', 'exhausted': True}\n",
                "media_hosts": ["bioart.example"],
                "notes": "",
            })}]}],
        }

    monkeypatch.setattr(backend.infrastructure.agent.subprocess, "run", fake_codex_run)
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", fake_provider)

    answer, state = backend.infrastructure.agent.run_authoring_agent(
        "probe",
        "sub-model",
        entry_url="https://bioart.example/",
    )
    assert len(calls) == 2
    assert answer["status"] == "ready"
    assert state["probe_calls"] == 1


def test_codex_authoring_returns_directly_when_probes_ran(isolated_collector_db, monkeypatch):
    from subprocess import CompletedProcess

    monkeypatch.setenv("AGENT_API_KEY", "agent-key")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-model")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/local/bin/codex")

    def fake_codex_run(command, *, input, text, capture_output, timeout, env, cwd):
        assert timeout is None
        assert 'mcp_servers.webprobe.default_tools_approval_mode="approve"' in command
        state_path = Path(cwd) / "probe_state.json"
        state_path.write_text(json.dumps({"probe_calls": 2, "test_calls": 1}), encoding="utf-8")
        answer_path = Path(command[command.index("--output-last-message") + 1])
        answer_path.write_text(
            json.dumps({
                "status": "ready",
                "strategy_summary": "Codex MCP 探测成功",
                "script_code": "def collect(ctx):\n    yield {'event': 'done', 'next_cursor': '', 'exhausted': True}\n",
                "media_hosts": ["bioart.example"],
                "notes": "",
            }),
            encoding="utf-8",
        )
        return CompletedProcess(command, 0, stdout="", stderr="")

    def fail_provider(*_args, **_kwargs):
        raise AssertionError("Should not invoke Responses fallback when Codex completed probes")

    monkeypatch.setattr(backend.infrastructure.agent.subprocess, "run", fake_codex_run)
    monkeypatch.setattr(backend.infrastructure.provider, "_provider_request", fail_provider)

    answer, state = backend.infrastructure.agent.run_authoring_agent(
        "probe",
        "sub-model",
        entry_url="https://bioart.example/",
    )
    assert answer["status"] == "ready"
    assert state["probe_calls"] == 2


def test_backend_dockerfile_installs_codex_code_mode_host():
    dockerfile = (ROOT / "deploy" / "backend.Dockerfile").read_text(encoding="utf-8")
    assert "codex-package.json" in dockerfile
    assert "codex-code-mode-host" in dockerfile


def test_unified_script_pipeline_covers_manual_extensionless_images_and_adapter_toggle(isolated_collector_db, collector_vision, monkeypatch):
    monkeypatch.setenv("AGENT_API_KEY", "agent-key")
    monkeypatch.setenv("AGENT_MAIN_MODEL", "main-model")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-model")

    url = "https://bioart.example/discover"
    img1 = "https://bioart.example/api/bioarts/10/files/100"
    img2 = "https://bioart.example/api/bioarts/11/files/101"
    img3 = "https://bioart.example/api/bioarts/12/files/102"
    png_1 = _solid_png_bytes(color=(10, 20, 30))
    png_2 = _solid_png_bytes(color=(40, 50, 60))
    png_3 = _solid_png_bytes(color=(70, 80, 90))

    script_v1 = """
def collect(ctx):
    yield {"event": "page", "url": ctx["entry_url"], "cursor": "page=2"}
    yield {"event": "item", "image_url": "https://bioart.example/api/bioarts/10/files/100", "stable_id": "10", "title": "细胞膜示意图", "description": "展示磷脂双分子层与跨膜蛋白通道结构。"}
    yield {"event": "item", "image_url": "https://bioart.example/api/bioarts/11/files/101", "stable_id": "11", "title": "线粒体结构", "description": "展示内膜嵴与基质酶分布。"}
    yield {"event": "done", "next_cursor": "", "exhausted": True}
"""
    script_v2 = """
def collect(ctx):
    yield {"event": "page", "url": ctx["entry_url"], "cursor": ""}
    yield {"event": "item", "image_url": "https://bioart.example/api/bioarts/12/files/102", "stable_id": "12", "title": "高尔基体", "description": "囊泡转运示意图。"}
    yield {"event": "done", "next_cursor": "", "exhausted": True}
"""

    author_calls = []

    def fake_author(prompt, model, *, entry_url, credentials=None, timeout_seconds=300):
        author_calls.append(entry_url)
        code = script_v1 if len(author_calls) == 1 else script_v2
        return (
            {
                "status": "ready",
                "strategy_summary": f"BioArt RSC 解析 v{len(author_calls)}",
                "script_code": code,
                "media_hosts": ["bioart.example"],
                "notes": "",
            },
            {"probe_calls": 2, "test_calls": 1},
        )

    media_blobs = {img1: png_1, img2: png_2, img3: png_3}
    fetched_media = []

    def fake_probe_http(target, **kwargs):
        return {"url": target, "final_url": target, "status": 200, "content_type": "text/html", "links": [], "html_digest": ""}

    def fake_fetch_media(target, **kwargs):
        fetched_media.append(target)
        return media_blobs[target], "image/png", target

    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda host, port, **_kw: [(0, 0, 0, "", ("93.184.216.34", port or 443))])
    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", fake_author)
    monkeypatch.setattr(sandbox, "probe_http", fake_probe_http)
    monkeypatch.setattr(sandbox, "fetch_media", fake_fetch_media)
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", lambda *a, **kw: {"source_order": [], "summary": "ok"})

    # 1. Paste a new URL in a manual batch -> triggers sniffing + script authoring + trial + full collection.
    created = client.post("/api/v1/batches", json={"kind": "manual", "urls": [url]})
    assert created.status_code == 202, created.text
    batch_id = created.json()["id"]
    with backend.db.connect() as db:
        source_id = db.execute("SELECT source_id FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()[0]
    manual._source_task(batch_id, source_id)

    detail = client.get(f"/api/v1/batches/{batch_id}/sources").json()
    assert detail["status"] == "completed", detail
    assert detail["sources"][0]["collected_count"] == 2
    assert len(author_calls) == 1
    assert any(event["stage"] == "sniff" for event in detail["events"])
    assert any(event["stage"] == "sandbox" for event in detail["events"])

    # Verify adapter inspection endpoint exposes script and strategy.
    adapter_resp = client.get(f"/api/v1/sources/{source_id}/adapter")
    assert adapter_resp.status_code == 200, adapter_resp.text
    adapter_json = adapter_resp.json()
    assert adapter_json["adapter_version"] == 1
    assert adapter_json["current"]["kind"] == "python_script"
    assert adapter_json["current"]["enabled"] is True
    assert "BioArt RSC" in adapter_json["current"]["strategy_summary"]
    assert "def collect(ctx):" in adapter_json["current"]["script_code"]

    # 2. Incremental run replays v1 without calling sub-agent again and skips seen items.
    fetched_media.clear()
    inc_resp = client.post(f"/api/v1/sources/{source_id}/run", json={})
    assert inc_resp.status_code == 202, inc_resp.text
    assert runs.work_once(Event())
    assert len(author_calls) == 1
    assert fetched_media == []
    assert client.get(f"/api/v1/batches/{inc_resp.json()['id']}/sources").json()["status"] == "no_images"

    # 3. Disabling the script prevents scheduling/running until re-enabled.
    disabled = client.patch(f"/api/v1/sources/{source_id}/adapter", json={"enabled": False, "reason": "人工停用检查"})
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False
    blocked = client.post(f"/api/v1/sources/{source_id}/run", json={})
    assert blocked.status_code == 409 and "停用" in blocked.json()["detail"]

    reenabled = client.patch(f"/api/v1/sources/{source_id}/adapter", json={"enabled": True})
    assert reenabled.status_code == 200 and reenabled.json()["enabled"] is True

    # 4. Revalidate generates v2 script and collects new image without extension.
    reval = client.post(f"/api/v1/sources/{source_id}/run", json={"revalidate": True})
    assert reval.status_code == 202, reval.text
    assert runs.work_once(Event())
    assert len(author_calls) == 2
    assert client.get(f"/api/v1/batches/{reval.json()['id']}/sources").json()["sources"][0]["collected_count"] == 1
    assert len(client.get(f"/api/v1/sources/{source_id}/adapter").json()["versions"]) == 2


def test_chunked_script_collection_prefetches_signed_urls_and_skips_inclusive_overlap(
    isolated_collector_db, collector_vision, monkeypatch
):
    """Short-lived signed URLs must be prefetched per small page slice before slow vision expires them."""
    monkeypatch.setenv("AGENT_API_KEY", "agent-key")
    monkeypatch.setenv("AGENT_MAIN_MODEL", "main-model")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-model")

    entry = "https://signed.example/gallery"
    page_urls = [entry, "https://signed.example/p1", "https://signed.example/p2", "https://signed.example/p3"]
    blobs = {
        "p1-0": _solid_png_bytes(color=(10, 10, 10)),
        "p1-1": _solid_png_bytes(color=(20, 20, 20)),
        "p2-0": _solid_png_bytes(color=(30, 30, 30)),
        "p3-0": _solid_png_bytes(color=(40, 40, 40)),
    }
    page_items = {
        "https://signed.example/p1": ["p1-0", "p1-1"],
        "https://signed.example/p2": ["p2-0"],
        "https://signed.example/p3": ["p3-0"],
    }

    # Track active token generation; simulating slow vision expiring URLs if fetched after screening starts.
    state = {"gen": 0, "vision_calls": 0, "fetch_calls": [], "script_calls": []}

    def fake_run_script(_code, *, entry_url, cursor="", max_pages=2, max_items=0, mode="collect", **_kwargs):
        state["gen"] += 1
        gen = state["gen"]
        state["script_calls"].append((mode, cursor, max_pages))
        if mode == "trial":
            return {
                "ok": True,
                "timed_out": False,
                "returncode": 0,
                "events": [
                    {"event": "page", "url": "https://signed.example/p1", "cursor": "https://signed.example/p1"},
                    {"event": "item", "image_url": f"https://signed.example/img/p1-0?tok={gen}", "page_url": "https://signed.example/p1"},
                    {"event": "done", "next_cursor": "https://signed.example/p1", "exhausted": False},
                ],
                "item_count": 1,
                "page_count": 1,
                "errors": [],
                "gates": [],
                "done": {"event": "done", "next_cursor": "https://signed.example/p1", "exhausted": False},
                "trial_checks": [],
                "stdout": "",
                "stderr": "",
            }
        # Inclusive resume cursor (like BlueLink v1): starts at cursor page itself.
        start_idx = page_urls.index(cursor) if cursor in page_urls else 0
        window = page_urls[start_idx : start_idx + (max_pages or len(page_urls))]
        events = []
        for p in window:
            for key in page_items.get(p, []):
                events.append({
                    "event": "item",
                    "image_url": f"https://signed.example/img/{key}?tok={gen}",
                    "page_url": p,
                    "stable_id": f"{key}-{gen}",
                })
            events.append({"event": "page", "url": p, "cursor": p})
        exhausted = (start_idx + len(window)) >= len(page_urls)
        done = {"event": "done", "next_cursor": window[-1] if window else cursor, "exhausted": exhausted}
        events.append(done)
        return {
            "ok": True,
            "timed_out": False,
            "returncode": 0,
            "events": events,
            "item_count": sum(1 for e in events if e["event"] == "item"),
            "page_count": len(window),
            "errors": [],
            "gates": [],
            "done": done,
            "trial_checks": [],
            "stdout": "",
            "stderr": "",
        }

    vision_at_slice_start = {}

    def fake_fetch_media(url, **_kwargs):
        state["fetch_calls"].append(url)
        key = url.split("/img/")[1].split("?")[0]
        tok = int(url.split("tok=")[1])
        # Expire any URL if vision already ran after this slice's token was issued!
        if state["vision_calls"] > vision_at_slice_start.get(tok, 0):
            raise ValueError("沙箱服务失败（HTTP 502）：Client error '403 Forbidden'")
        return blobs[key], "image/png", url

    orig_screen = backend.vision.service._screen_image

    def wrapped_screen(*args, **kwargs):
        state["vision_calls"] += 1
        return orig_screen(*args, **kwargs)

    def wrapped_run_script(*args, **kwargs):
        res = fake_run_script(*args, **kwargs)
        vision_at_slice_start[state["gen"]] = state["vision_calls"]
        return res

    def fake_author(prompt, model, *, entry_url, credentials=None, timeout_seconds=None):
        return (
            {
                "status": "ready",
                "strategy_summary": "分片签名图库",
                "script_code": "def collect(ctx):\n    yield {'event': 'done', 'next_cursor': '', 'exhausted': True}\n",
                "media_hosts": ["signed.example"],
                "notes": "",
            },
            {"probe_calls": 1, "test_calls": 1},
        )

    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda host, port, **_kw: [(0, 0, 0, "", ("93.184.216.34", port or 443))])
    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", fake_author)
    monkeypatch.setattr(sandbox, "probe_http", lambda target, **kw: {"url": target, "final_url": target, "status": 200, "content_type": "text/html", "links": [], "html_digest": ""})
    monkeypatch.setattr(sandbox, "run_script", wrapped_run_script)
    monkeypatch.setattr(sandbox, "fetch_media", fake_fetch_media)
    monkeypatch.setattr(backend.vision.service, "_screen_image", wrapped_screen)
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", lambda *a, **kw: {"source_order": [], "summary": "ok"})

    created = client.post("/api/v1/batches", json={"kind": "manual", "urls": [entry]})
    assert created.status_code == 202, created.text
    batch_id = created.json()["id"]
    with backend.db.connect() as db:
        source_id = db.execute("SELECT source_id FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()[0]
    manual._source_task(batch_id, source_id)

    detail = client.get(f"/api/v1/batches/{batch_id}/sources").json()
    assert detail["status"] == "completed", detail
    assert detail["sources"][0]["collected_count"] == 4
    assert detail["sources"][0]["duplicate_count"] == 0
    # Collect phase fetched each of the 4 images exactly once across 3 slices with zero inclusive-cursor re-downloads.
    collect_fetches = [u for u in state["fetch_calls"] if "tok=1" not in u]
    assert len(collect_fetches) == 4
    collect_calls = [c for c in state["script_calls"] if c[0] == "collect"]
    assert len(collect_calls) == 3
    assert all(max_p == gallery_engine.SCRIPT_SLICE_MAX_PAGES for _, _, max_p in collect_calls)


def test_chunked_script_collection_recovers_from_transient_403_burst_and_continues(
    isolated_collector_db, collector_vision, monkeypatch
):
    """A transient 403 burst on one slice should trigger cooldown+refresh and keep collecting subsequent pages."""
    monkeypatch.setenv("AGENT_API_KEY", "agent-key")
    monkeypatch.setenv("AGENT_MAIN_MODEL", "main-model")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-model")
    monkeypatch.setattr(gallery_engine, "INTERVAL_SECONDS", 0)

    entry = "https://burst.example/gallery"
    page_urls = [entry, "https://burst.example/p1", "https://burst.example/p2"]
    blobs = {f"img-{i}": _solid_png_bytes(color=(i * 20 % 250, 80, 120)) for i in range(1, 10)}
    # Page 1 has 6 images (first attempt triggers 5 consecutive 403s -> triggers slice refresh); Page 2 has 2 images.
    page_items = {
        "https://burst.example/p1": [f"img-{i}" for i in range(1, 7)],
        "https://burst.example/p2": ["img-7", "img-8"],
    }
    state = {"gen": 0, "p1_runs": 0}

    def fake_run_script(_code, *, entry_url, cursor="", max_pages=2, mode="collect", **_kwargs):
        state["gen"] += 1
        gen = state["gen"]
        if mode == "trial":
            return {
                "ok": True,
                "timed_out": False,
                "returncode": 0,
                "events": [
                    {"event": "page", "url": "https://burst.example/p1", "cursor": "https://burst.example/p1"},
                    {"event": "item", "image_url": f"https://burst.example/img/img-1?tok={gen}", "page_url": "https://burst.example/p1"},
                    {"event": "done", "next_cursor": "https://burst.example/p1", "exhausted": False},
                ],
                "item_count": 1,
                "page_count": 1,
                "errors": [],
                "gates": [],
                "done": {"event": "done", "next_cursor": "https://burst.example/p1", "exhausted": False},
                "trial_checks": [],
                "stdout": "",
                "stderr": "",
            }
        start_idx = page_urls.index(cursor) if cursor in page_urls else 0
        window = page_urls[start_idx : start_idx + (max_pages or len(page_urls))]
        if "https://burst.example/p1" in window:
            state["p1_runs"] += 1
        events = []
        for p in window:
            for key in page_items.get(p, []):
                events.append({
                    "event": "item",
                    "image_url": f"https://burst.example/img/{key}?tok={gen}&run={state['p1_runs']}",
                    "page_url": p,
                    "stable_id": f"{key}-{gen}",
                })
            events.append({"event": "page", "url": p, "cursor": p})
        exhausted = (start_idx + len(window)) >= len(page_urls)
        done = {"event": "done", "next_cursor": window[-1], "exhausted": exhausted}
        events.append(done)
        return {
            "ok": True,
            "timed_out": False,
            "returncode": 0,
            "events": events,
            "item_count": sum(1 for e in events if e["event"] == "item"),
            "page_count": len(window),
            "errors": [],
            "gates": [],
            "done": done,
            "trial_checks": [],
            "stdout": "",
            "stderr": "",
        }

    def fake_fetch_media(url, **_kwargs):
        key = url.split("/img/")[1].split("?")[0]
        # First collect run of p1 returns 403 for img-2..img-6 (5 consecutive 403s); refresh run succeeds!
        if "run=1" in url and key in {"img-2", "img-3", "img-4", "img-5", "img-6"}:
            raise ValueError("沙箱服务失败（HTTP 502）：Client error '403 Forbidden'")
        return blobs[key], "image/png", url

    def fake_author(prompt, model, *, entry_url, credentials=None, timeout_seconds=None):
        return (
            {
                "status": "ready",
                "strategy_summary": "限流恢复测试",
                "script_code": "def collect(ctx):\n    yield {'event': 'done', 'next_cursor': '', 'exhausted': True}\n",
                "media_hosts": ["burst.example"],
                "notes": "",
            },
            {"probe_calls": 1, "test_calls": 1},
        )

    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda host, port, **_kw: [(0, 0, 0, "", ("93.184.216.34", port or 443))])
    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", fake_author)
    monkeypatch.setattr(sandbox, "probe_http", lambda target, **kw: {"url": target, "final_url": target, "status": 200, "content_type": "text/html", "links": [], "html_digest": ""})
    monkeypatch.setattr(sandbox, "run_script", fake_run_script)
    monkeypatch.setattr(sandbox, "fetch_media", fake_fetch_media)
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", lambda *a, **kw: {"source_order": [], "summary": "ok"})

    created = client.post("/api/v1/batches", json={"kind": "manual", "urls": [entry]})
    assert created.status_code == 202, created.text
    batch_id = created.json()["id"]
    with backend.db.connect() as db:
        source_id = db.execute("SELECT source_id FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()[0]
    manual._source_task(batch_id, source_id)

    detail = client.get(f"/api/v1/batches/{batch_id}/sources").json()
    assert detail["status"] == "completed", detail
    assert detail["sources"][0]["collected_count"] == 8
    assert state["p1_runs"] >= 2


def test_script_author_retries_transient_empty_trial_and_falls_back_to_last_passing_script(
    isolated_collector_db, collector_vision, monkeypatch
):
    monkeypatch.setenv("AGENT_API_KEY", "agent-key")
    monkeypatch.setenv("AGENT_MAIN_MODEL", "main-model")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-model")
    monkeypatch.setattr(script_author.time, "sleep", lambda _s: None)

    entry = "https://flowcharts.example/commodities/energy"
    png = _solid_png_bytes(color=(30, 140, 210))
    broken_script = "def collect(ctx):\n    yield {'event': 'done', 'next_cursor': '', 'exhausted': True}"
    good_script = (
        "def collect(ctx):\n"
        "    yield {'event': 'item', 'image_url': 'https://flowcharts.example/orig/chart1.png', 'title': 'Energy 2024'}\n"
        "    yield {'event': 'done', 'next_cursor': '', 'exhausted': True}"
    )
    seen_scripts = []

    def fake_author(prompt, model, *, entry_url, credentials=None, timeout_seconds=None):
        return (
            {
                "status": "ready",
                "strategy_summary": "LLNL 静态 PNG 列表",
                "script_code": broken_script,
                "media_hosts": ["flowcharts.example"],
                "notes": "",
            },
            {"probe_calls": 2, "test_calls": 2, "last_passing_script": good_script},
        )

    def fake_run_script(code, *, mode="trial", **_kwargs):
        seen_scripts.append((mode, code == good_script))
        if code == good_script:
            return {
                "ok": True,
                "timed_out": False,
                "returncode": 0,
                "events": [
                    {"event": "item", "image_url": "https://flowcharts.example/orig/chart1.png", "title": "Energy 2024"},
                    {"event": "done", "next_cursor": "", "exhausted": True},
                ],
                "item_count": 1,
                "page_count": 1,
                "errors": [],
                "gates": [],
                "done": {"event": "done", "next_cursor": "", "exhausted": True},
                "trial_checks": [],
                "stdout": "",
                "stderr": "",
            }
        return {
            "ok": True,
            "timed_out": False,
            "returncode": 0,
            "events": [{"event": "done", "next_cursor": "", "exhausted": True}],
            "item_count": 0,
            "page_count": 0,
            "errors": [],
            "gates": [],
            "done": {"event": "done", "next_cursor": "", "exhausted": True},
            "trial_checks": [],
            "stdout": "",
            "stderr": "",
        }

    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda host, port, **_kw: [(0, 0, 0, "", ("93.184.216.34", port or 443))])
    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", fake_author)
    monkeypatch.setattr(sandbox, "probe_http", lambda target, **kw: {"url": target, "final_url": target, "status": 200, "content_type": "text/html", "links": [], "html_digest": ""})
    monkeypatch.setattr(sandbox, "run_script", fake_run_script)
    monkeypatch.setattr(sandbox, "fetch_media", lambda url, **kw: (png, "image/png", url))
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", lambda *a, **kw: {"source_order": [], "summary": "ok"})

    created = client.post("/api/v1/batches", json={"kind": "manual", "urls": [entry]})
    assert created.status_code == 202, created.text
    batch_id = created.json()["id"]
    with backend.db.connect() as db:
        source_id = db.execute("SELECT source_id FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()[0]
    manual._source_task(batch_id, source_id)

    detail = client.get(f"/api/v1/batches/{batch_id}/sources").json()
    assert detail["status"] == "completed", detail
    assert detail["sources"][0]["collected_count"] == 1
    # Broken script tried twice, then fell back to last_passing_script for trial + collect.
    assert seen_scripts[:3] == [("trial", False), ("trial", False), ("trial", True)]
    assert client.get(f"/api/v1/sources/{source_id}/adapter").json()["current"]["script_code"] == good_script


def test_virtual_pagination_retries_transient_script_ssl_and_vision_drops(
    isolated_collector_db, collector_vision, monkeypatch
):
    """Virtual-page scripts sharing entry URL must survive transient SSL errors on later slices and transient vision drops."""
    monkeypatch.setenv("AGENT_API_KEY", "agent-key")
    monkeypatch.setenv("AGENT_MAIN_MODEL", "main-model")
    monkeypatch.setenv("AGENT_SUB_MODEL", "sub-model")
    monkeypatch.setattr(gallery_engine, "INTERVAL_SECONDS", 0)

    entry = "https://wind.example/maps"
    all_keys = [f"map-{i}" for i in range(1, 7)]
    blobs = {k: _solid_png_bytes(color=(i * 35 % 250, 90, 150)) for i, k in enumerate(all_keys, 1)}
    state = {"slice2_attempts": 0, "vision_drop_once": False}

    def fake_run_script(_code, *, entry_url, cursor="", max_pages=2, mode="collect", **_kwargs):
        if mode == "trial":
            return {
                "ok": True,
                "timed_out": False,
                "returncode": 0,
                "events": [
                    {"event": "page", "url": entry, "cursor": "0"},
                    {"event": "item", "image_url": "https://wind.example/img/map-1.png", "page_url": entry},
                    {"event": "done", "next_cursor": "1", "exhausted": False},
                ],
                "item_count": 1,
                "page_count": 1,
                "errors": [],
                "gates": [],
                "done": {"event": "done", "next_cursor": "1", "exhausted": False},
                "trial_checks": [],
                "stdout": "",
                "stderr": "",
            }
        offset = int(cursor or "0")
        if offset == 4:
            state["slice2_attempts"] += 1
            if state["slice2_attempts"] == 1:
                return {
                    "ok": False,
                    "timed_out": False,
                    "returncode": 1,
                    "events": [{"event": "error", "fatal": True, "message": "RuntimeError: [SSL: UNEXPECTED_EOF_WHILE_READING]"}],
                    "item_count": 0,
                    "page_count": 0,
                    "errors": [{"event": "error", "fatal": True, "message": "RuntimeError: [SSL: UNEXPECTED_EOF_WHILE_READING]"}],
                    "gates": [],
                    "done": None,
                    "trial_checks": [],
                    "stdout": "",
                    "stderr": "",
                }
        page_size = 2
        pages_emitted = 0
        events = []
        start = offset
        while start < len(all_keys) and pages_emitted < (max_pages or 10):
            events.append({"event": "page", "url": entry, "cursor": str(start)})
            for k in all_keys[start : start + page_size]:
                events.append({"event": "item", "image_url": f"https://wind.example/img/{k}.png", "page_url": entry})
                start += 1
            pages_emitted += 1
        exhausted = start >= len(all_keys)
        done = {"event": "done", "next_cursor": "" if exhausted else str(start), "exhausted": exhausted}
        events.append(done)
        return {
            "ok": True,
            "timed_out": False,
            "returncode": 0,
            "events": events,
            "item_count": sum(1 for e in events if e["event"] == "item"),
            "page_count": pages_emitted,
            "errors": [],
            "gates": [],
            "done": done,
            "trial_checks": [],
            "stdout": "",
            "stderr": "",
        }

    orig_screen = backend.vision.service._screen_image

    def flaky_screen(blob, context, settings, *, stage):
        if stage == "recognition_screen" and not state["vision_drop_once"]:
            state["vision_drop_once"] = True
            raise backend.errors.BusinessError(502, "视觉识别失败：模型连接中断")
        return orig_screen(blob, context, settings, stage=stage)

    def fake_author(prompt, model, *, entry_url, credentials=None, timeout_seconds=None):
        return (
            {
                "status": "ready",
                "strategy_summary": "虚拟分页 JSON-LD 地图表",
                "script_code": "def collect(ctx):\n    yield {'event': 'done', 'next_cursor': '', 'exhausted': True}",
                "media_hosts": ["wind.example"],
                "notes": "",
            },
            {"probe_calls": 1, "test_calls": 1},
        )

    monkeypatch.setattr(backend.infrastructure.fetch.socket, "getaddrinfo", lambda host, port, **_kw: [(0, 0, 0, "", ("93.184.216.34", port or 443))])
    monkeypatch.setattr(backend.infrastructure.agent, "run_authoring_agent", fake_author)
    monkeypatch.setattr(sandbox, "probe_http", lambda target, **kw: {"url": target, "final_url": target, "status": 200, "content_type": "text/html", "links": [], "html_digest": ""})
    monkeypatch.setattr(sandbox, "run_script", fake_run_script)
    monkeypatch.setattr(sandbox, "fetch_media", lambda url, **kw: (blobs[url.rsplit("/", 1)[-1].split(".")[0]], "image/png", url))
    monkeypatch.setattr(backend.vision.service, "_screen_image", flaky_screen)
    monkeypatch.setattr(backend.infrastructure.agent, "_run_codex", lambda *a, **kw: {"source_order": [], "summary": "ok"})

    created = client.post("/api/v1/batches", json={"kind": "manual", "urls": [entry]})
    assert created.status_code == 202, created.text
    batch_id = created.json()["id"]
    with backend.db.connect() as db:
        source_id = db.execute("SELECT source_id FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()[0]
    manual._source_task(batch_id, source_id)

    detail = client.get(f"/api/v1/batches/{batch_id}/sources").json()
    assert detail["status"] == "completed", detail
    assert detail["sources"][0]["collected_count"] == 6
    assert state["slice2_attempts"] == 2
    assert state["vision_drop_once"] is True
