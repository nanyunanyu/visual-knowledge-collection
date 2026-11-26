from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from typing import Any
from pathlib import Path, PurePosixPath
from .. import config as config_store
from ..jobs.repository import before_external_call
from . import provider

def _codex_object_schema(**properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object", "properties": properties,
        "required": list(properties), "additionalProperties": False,
    }

ADAPTER_KINDS = {"html_images", "api_images", "json_list", "sitemap", "manual"}

DISPATCH_SCHEMA = _codex_object_schema(
    summary={"type": "string"},
    source_order={"type": "array", "items": {"type": "string"}},
)

ADAPTER_SCHEMA = _codex_object_schema(
    summary={"type": "string"},
    adapter=_codex_object_schema(
        kind={"type": "string", "enum": sorted(ADAPTER_KINDS)},
        entry_url={"type": "string"},
        items_path={"type": "string"},
        image_field={"type": "string"},
        next_path={"type": "string"},
        media_hosts={"type": "array", "items": {"type": "string"}},
        notes={"type": "string"},
    ),
)

RECOVER_SCHEMA = _codex_object_schema(
    summary={"type": "string"},
    kind={"type": "string", "enum": ["html_images", "json_list", "sitemap", "manual"]},
    image_urls={"type": "array", "items": {"type": "string"}},
    items_path={"type": "string"},
    image_field={"type": "string"},
    id_field={"type": "string"},
    next_path={"type": "string"},
    notes={"type": "string"},
)

EXPLORE_SCHEMA = _codex_object_schema(
    summary={"type": "string"},
    page_urls={"type": "array", "items": {"type": "string"}},
    notes={"type": "string"},
)

SCRIPT_AUTHOR_SCHEMA = _codex_object_schema(
    status={"type": "string", "enum": ["ready", "manual", "no_images"]},
    strategy_summary={"type": "string"},
    script_code={"type": "string"},
    media_hosts={"type": "array", "items": {"type": "string"}},
    notes={"type": "string"},
)

EXPLORE_FETCHES = 6

def _run_codex(prompt: str, model: str, *, schema: dict[str, Any]) -> dict[str, Any]:
    profile = config_store._profile("agent")
    if not profile["api_key"]:
        raise ValueError("Agent 模型未配置 API Key")
    codex = __import__("shutil").which("codex")
    if not codex: raise ValueError("未找到 Codex CLI，请安装 codex 并重启后端")
    base_url = config_store._provider_base_url(profile["base_url"])
    with tempfile.TemporaryDirectory(prefix="source-agent-") as folder:
        codex_home = Path(folder) / "codex-home"
        codex_home.mkdir(mode=0o700)
        schema_path, answer_path = Path(folder)/"schema.json", Path(folder)/"answer.json"
        schema_path.write_text(json.dumps(schema))
        effort = config_store._agent_reasoning_effort()
        command = [codex,"exec","--ignore-user-config","--ignore-rules","--skip-git-repo-check","--ephemeral","--sandbox","read-only","--output-schema",str(schema_path),"--output-last-message",str(answer_path),"--model",model,"-c",f'model_reasoning_effort="{effort}"',"-c",'model_provider="source_factory"',"-c",'model_providers.source_factory.name="OpenAI compatible"',"-c",'model_providers.source_factory.wire_api="responses"',"-c",'model_providers.source_factory.requires_openai_auth=false',"-c",'model_providers.source_factory.supports_websockets=false',"-c",'model_providers.source_factory.base_url='+json.dumps(base_url),"-c",'model_providers.source_factory.env_key="SOURCE_AGENT_API_KEY"',"-"]
        inherited = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR") if key in os.environ}
        env = {**inherited,"SOURCE_AGENT_API_KEY":profile["api_key"],"CODEX_HOME":str(codex_home)}
        for attempt in range(2):
            before_external_call()
            answer_path.unlink(missing_ok=True)
            try:
                result = subprocess.run(command,input=prompt,text=True,capture_output=True,timeout=180,env=env,cwd=folder)
            except subprocess.TimeoutExpired:
                if attempt == 0:
                    time.sleep(1)
                    continue
                raise ValueError("Codex 来源 Agent 请求超时，已重试一次")
            if result.returncode:
                detail = result.stderr[-1000:]
                transient = any(token in detail.lower() for token in (
                    "connection reset", "connection refused", "timed out", "unexpected eof",
                    "temporarily unavailable", "http 429", "http 502", "http 503", "http 504",
                ))
                if attempt == 0 and transient:
                    time.sleep(1)
                    continue
                raise ValueError("Codex 来源 Agent 失败：" + detail)
            return json.loads(answer_path.read_text())
        raise ValueError("Codex 来源 Agent 失败")


def _responses_tools() -> list[dict[str, Any]]:
    from ..collection.probe_mcp import TOOL_DEFINITIONS

    return [
        {
            "type": "function",
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["inputSchema"],
            "strict": False,
        }
        for tool in TOOL_DEFINITIONS
    ]


def _run_responses_authoring(
    prompt: str,
    model: str,
    *,
    session,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Direct Responses API tool-calling fallback when Codex MCP cannot run or gateway rejects it."""
    profile = config_store._profile("agent")
    if not profile["api_key"]:
        raise ValueError("Agent 模型未配置 API Key")
    base_url = config_store._provider_base_url(profile["base_url"])
    effort = config_store._agent_reasoning_effort()
    tools = _responses_tools()
    conversation: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    deadline = (time.monotonic() + timeout_seconds) if (timeout_seconds is not None and timeout_seconds > 0) else None

    for _turn in range(20):
        if deadline is not None and time.monotonic() >= deadline:
            raise ValueError("子 Agent 探测与编写脚本超时")
        body = {
            "model": model,
            "input": conversation,
            "tools": tools,
            "tool_choice": "auto",
            "store": False,
            "max_output_tokens": 16000,
            "reasoning": {"effort": effort},
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "script_author",
                    "strict": True,
                    "schema": SCRIPT_AUTHOR_SCHEMA,
                }
            },
        }
        req_timeout = 180 if deadline is None else max(30, min(180, int(deadline - time.monotonic())))
        result = provider._provider_request(
            base_url + "/responses",
            profile["api_key"],
            "子 Agent 网页嗅探",
            body,
            timeout=req_timeout,
        )
        output = result.get("output") or []
        calls = [item for item in output if isinstance(item, dict) and item.get("type") == "function_call"]
        if calls:
            conversation.extend(output)
            for call in calls:
                name = str(call.get("name") or "")
                try:
                    args = json.loads(call.get("arguments") or "{}")
                except ValueError:
                    args = {}
                try:
                    tool_out = session.call_tool(name, args if isinstance(args, dict) else {})
                    text = json.dumps(tool_out, ensure_ascii=False)
                except Exception as exc:
                    text = json.dumps({"error": str(exc)}, ensure_ascii=False)
                conversation.append({
                    "type": "function_call_output",
                    "call_id": call.get("call_id"),
                    "output": text,
                })
            continue
        answer = provider.response_answer(result)
        if not answer:
            raise ValueError("子 Agent 未返回可用的脚本适配结果")
        return json.loads(answer)
    raise ValueError("子 Agent 工具调用轮次超过上限")


def run_authoring_agent(
    prompt: str,
    model: str,
    *,
    entry_url: str,
    credentials: dict[str, Any] | None = None,
    timeout_seconds: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the sub-agent with controlled webprobe MCP tools (shell disabled) and return (answer, probe_state)."""
    from ..collection import sandbox
    from ..collection.probe_mcp import ProbeSession

    profile = config_store._profile("agent")
    if not profile["api_key"]:
        raise ValueError("Agent 模型未配置 API Key")
    base_url = config_store._provider_base_url(profile["base_url"])
    backend_root = str(Path(__file__).resolve().parents[2])

    with tempfile.TemporaryDirectory(prefix="author-agent-") as folder:
        root = Path(folder)
        codex_home = root / "codex-home"
        codex_home.mkdir(mode=0o700)
        schema_path = root / "schema.json"
        answer_path = root / "answer.json"
        state_path = root / "probe_state.json"
        creds_path = root / "probe_creds.json"
        schema_path.write_text(json.dumps(SCRIPT_AUTHOR_SCHEMA), encoding="utf-8")
        if credentials:
            creds_fd = os.open(creds_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(creds_fd, "w", encoding="utf-8") as handle:
                json.dump(credentials, handle, ensure_ascii=False)

        codex = __import__("shutil").which("codex")
        if not codex:
            session = ProbeSession(entry_url=entry_url, state_file=state_path, credentials=credentials)
            answer = _run_responses_authoring(prompt, model, session=session, timeout_seconds=timeout_seconds)
            return answer, session.state

        effort = config_store._agent_reasoning_effort()
        mcp_env: dict[str, str] = {
            "PYTHONPATH": backend_root,
            "PROBE_ENTRY_URL": entry_url,
            "PROBE_STATE_FILE": str(state_path),
            "SANDBOX_URL": sandbox.sandbox_url(),
            "SANDBOX_AUTH_TOKEN": os.getenv("SANDBOX_AUTH_TOKEN", ""),
        }
        if credentials:
            mcp_env["PROBE_CREDS_FILE"] = str(creds_path)
        for key in ("PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "PLAYWRIGHT_BROWSERS_PATH"):
            if key in os.environ:
                mcp_env[key] = os.environ[key]

        mcp_env_args: list[str] = []
        for env_key, env_value in mcp_env.items():
            mcp_env_args.extend(["-c", f"mcp_servers.webprobe.env.{env_key}={json.dumps(env_value)}"])

        command = [
            codex, "exec",
            "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "--ephemeral",
            "--sandbox", "read-only",
            "--disable", "shell_tool", "--disable", "unified_exec",
            "--output-schema", str(schema_path),
            "--output-last-message", str(answer_path),
            "--model", model,
            "-c", f'model_reasoning_effort="{effort}"',
            "-c", 'model_provider="source_factory"',
            "-c", 'model_providers.source_factory.name="OpenAI compatible"',
            "-c", 'model_providers.source_factory.wire_api="responses"',
            "-c", 'model_providers.source_factory.requires_openai_auth=false',
            "-c", 'model_providers.source_factory.supports_websockets=false',
            "-c", "model_providers.source_factory.base_url=" + json.dumps(base_url),
            "-c", 'model_providers.source_factory.env_key="SOURCE_AGENT_API_KEY"',
            "-c", "mcp_servers.webprobe.command=" + json.dumps(sys.executable),
            "-c", "mcp_servers.webprobe.args=" + json.dumps(["-m", "app.collection.probe_mcp"]),
            "-c", 'mcp_servers.webprobe.default_tools_approval_mode="approve"',
            *mcp_env_args,
            "-",
        ]
        inherited = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR")
            if key in os.environ
        }
        env = {**inherited, "SOURCE_AGENT_API_KEY": profile["api_key"], "CODEX_HOME": str(codex_home)}
        before_external_call()
        effective_timeout = timeout_seconds if (timeout_seconds is not None and timeout_seconds > 0) else None
        try:
            result = subprocess.run(
                command,
                input=prompt,
                text=True,
                capture_output=True,
                timeout=effective_timeout,
                env=env,
                cwd=folder,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("子 Agent 嗅探网页与编写脚本超时") from exc

        probe_state: dict[str, Any] = {}
        if state_path.is_file():
            try:
                probe_state = json.loads(state_path.read_text(encoding="utf-8"))
            except ValueError:
                probe_state = {}

        codex_answer: dict[str, Any] | None = None
        if result.returncode == 0 and answer_path.is_file():
            try:
                parsed = json.loads(answer_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    codex_answer = parsed
            except ValueError:
                codex_answer = None

        if codex_answer is not None and probe_state.get("probe_calls"):
            return codex_answer, probe_state

        detail = (result.stderr or "").strip()[-1000:]
        if codex_answer is not None and not probe_state.get("probe_calls"):
            codex_notes = str(codex_answer.get("notes") or "").strip()[:500]
            detail = codex_notes or detail or "Codex 未执行任何网页探测工具调用"
        # Fallback to direct Responses API tool calling when Codex MCP/code-mode host cannot run or gateway rejects it.
        if not probe_state.get("probe_calls"):
            session = ProbeSession(entry_url=entry_url, state_file=state_path, credentials=credentials)
            try:
                answer = _run_responses_authoring(prompt, model, session=session, timeout_seconds=timeout_seconds)
                return answer, session.state
            except Exception as fallback_exc:
                raise ValueError(f"Codex 来源 Agent 失败：{detail}；直连兜底失败：{fallback_exc}") from fallback_exc
        raise ValueError("Codex 来源 Agent 失败：" + detail)
