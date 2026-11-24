from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from typing import Any
from pathlib import Path, PurePosixPath
from .. import config as config_store
from ..jobs.repository import before_external_call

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
