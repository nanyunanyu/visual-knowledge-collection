from __future__ import annotations

import base64
import io
import json
import os
import socket
import ssl
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import certifi
from PIL import Image
from ..errors import BusinessError
from pydantic import BaseModel, Field
from .. import constants
from .. import config as config_store
from ..jobs.repository import before_external_call

def _verified_tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if not (paths.cafile or paths.capath or os.getenv("SSL_CERT_FILE") or os.getenv("SSL_CERT_DIR")):
        # Python.org macOS installs may not have a default CA bundle configured.
        context.load_verify_locations(cafile=certifi.where())
    return context

def _open_provider(request: Request, timeout: int):
    request.add_header("User-Agent", f"VisualKnowledgeWorkbench/{constants.APP_VERSION}")
    if request.type != "https":
        return urlopen(request, timeout=timeout)
    return urlopen(request, timeout=timeout, context=_verified_tls_context())

def connection_dropped(reason: BaseException) -> bool:
    """True when the peer closed the TLS or TCP connection before a response finished."""
    return isinstance(reason, (ssl.SSLEOFError, ConnectionResetError, BrokenPipeError, ConnectionAbortedError))

def _provider_connection_error(action: str, exc: OSError) -> BusinessError:
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        detail = "TLS 证书验证失败，请检查服务证书或代理的根证书配置"
    elif isinstance(reason, (TimeoutError, socket.timeout)):
        detail = "连接模型服务超时，请检查网络或代理"
    elif isinstance(reason, socket.gaierror):
        detail = "无法解析模型服务域名，请检查 Base URL 和 DNS"
    elif connection_dropped(reason):
        detail = "模型连接中断"
    else:
        detail = "无法连接模型服务，请检查 Base URL、网络或代理"
    return BusinessError(502, f"{action}失败：{detail}")

def _json_object_text(text: str) -> str:
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return text[start:end + 1].strip()
    return ""

def _choice_fragments(choice: dict) -> tuple[str, str, str]:
    """Return final message content, a streamed content piece, and any reasoning text."""
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
    final = message.get("content") if isinstance(message.get("content"), str) else ""
    piece = delta.get("content") if isinstance(delta.get("content"), str) else ""
    reasoning = ""
    for source in (message, delta):
        for key in ("reasoning_content", "reasoning"):
            value = source.get(key)
            if isinstance(value, str) and value:
                reasoning += value
    return final, piece, reasoning

def _completion_from_event_stream(raw: str, action: str) -> dict:
    """Assemble a streaming chat response into one completion object."""
    content: list[str] = []
    reasoning: list[str] = []
    usage = None
    saw_event = False
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line.removeprefix("data:").strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        saw_event = True
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        choices = event.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            continue
        final, piece, thought = _choice_fragments(choices[0])
        if final and len(final) >= len("".join(content)):
            content = [final]
        if piece:
            content.append(piece)
        if thought:
            reasoning.append(thought)
    text = "".join(content).strip()
    reasoned = _json_object_text("".join(reasoning))
    if not text:
        text = reasoned
    elif reasoned and not _json_object_text(text):
        try:
            parsed = json.loads(reasoned)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and "explanation" in parsed:
            text = reasoned
    if not saw_event or not text:
        raise BusinessError(502, f"{action}失败：模型返回的事件流没有可用内容")
    return {"choices": [{"message": {"content": text}}], "usage": usage or {}}

def _output_texts(output) -> tuple[str, str]:
    """Return message text and reasoning text from a Responses output list."""
    messages: list[str] = []
    reasoning: list[str] = []
    if not isinstance(output, list):
        return "", ""
    for item in output:
        if not isinstance(item, dict):
            continue
        parts = item.get("content") if isinstance(item.get("content"), list) else []
        if item.get("type") == "reasoning" and isinstance(item.get("summary"), list):
            parts = [*item["summary"], *parts]
        for part in parts:
            if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                continue
            if item.get("type") == "reasoning":
                reasoning.append(part["text"])
            elif part.get("type") in {None, "output_text", "text"}:
                messages.append(part["text"])
    return "".join(messages).strip(), "".join(reasoning).strip()


def _choose_answer(text: str, reasoning: str) -> str:
    reasoned = _json_object_text(reasoning)
    if not text:
        return reasoned
    if _json_object_text(text) or not reasoned:
        return text
    try:
        parsed = json.loads(reasoned)
    except ValueError:
        return text
    return reasoned if isinstance(parsed, dict) else text


def response_answer(result: dict) -> str:
    text, reasoning = _output_texts(result.get("output"))
    return _choose_answer(text, reasoning)


def normalized_usage(reported) -> dict:
    if not isinstance(reported, dict):
        return {}
    usage = dict(reported)
    prompt = reported.get("prompt_tokens", reported.get("input_tokens"))
    completion = reported.get("completion_tokens", reported.get("output_tokens"))
    if type(prompt) is int:
        usage["prompt_tokens"] = prompt
    if type(completion) is int:
        usage["completion_tokens"] = completion
    return usage


def _event_payloads(raw: str) -> list[dict]:
    events = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line.removeprefix("data:").strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _responses_stream(events: list[dict]) -> bool:
    for event in events:
        kind = event.get("type")
        if isinstance(kind, str) and kind.startswith("response."):
            return True
        if isinstance(event.get("output"), list):
            return True
    return False


def _responses_from_events(events: list[dict], action: str) -> dict:
    deltas: list[str] = []
    reasoning_deltas: list[str] = []
    output = None
    usage = None
    status = None
    for event in events:
        kind = event.get("type")
        if kind == "response.output_text.delta" and isinstance(event.get("delta"), str):
            deltas.append(event["delta"])
        if kind in {"response.reasoning_text.delta", "response.reasoning_summary_text.delta"} and isinstance(event.get("delta"), str):
            reasoning_deltas.append(event["delta"])
        response = event.get("response") if isinstance(event.get("response"), dict) else event
        if isinstance(response.get("output"), list):
            output = response["output"]
        if isinstance(response.get("usage"), dict):
            usage = response["usage"]
        if isinstance(response.get("status"), str):
            status = response["status"]
    text, reasoning = _output_texts(output)
    streamed = "".join(deltas).strip()
    if streamed and len(streamed) >= len(text):
        text = streamed
    if reasoning_deltas:
        reasoning = f"{reasoning}{''.join(reasoning_deltas)}".strip()
    answer = _choose_answer(text, reasoning)
    if not events or not answer:
        raise BusinessError(502, f"{action}失败：模型返回的事件流没有可用内容")
    return {
        "status": status or "completed",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": answer}]}],
        "usage": normalized_usage(usage),
    }


def _read_provider_body(response, limit: int = 8_000_000) -> bytes:
    """Read until the stream ends or a done marker, so one large event cannot drop the rest."""
    chunks: list[bytes] = []
    total = 0
    while total < limit:
        block = response.read(min(65_536, limit - total))
        if not block:
            break
        chunks.append(block)
        total += len(block)
        if b"[DONE]" in block:
            break
    return b"".join(chunks)

def _provider_request(url: str, api_key: str, action: str, body: dict | None = None, *, timeout: int | None = None) -> dict:
    before_external_call()
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        request = Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
        with _open_provider(request, timeout=timeout or (20 if body is None else 40)) as response:
            raw = _read_provider_body(response)
            header_map = getattr(response, "headers", None)
            content_type = header_map.get("content-type", "") if header_map is not None else ""
            text = raw.decode("utf-8", "replace")
            if "text/event-stream" in content_type.lower() or text.lstrip().startswith("data:"):
                events = _event_payloads(text)
                result = _responses_from_events(events, action) if _responses_stream(events) else _completion_from_event_stream(text, action)
            else:
                result = json.loads(text)
    except BusinessError:
        raise
    except HTTPError as exc:
        hint = {401: "，请检查 API Key", 403: "，服务拒绝访问，请检查 API Key 权限或网关访问规则",
                404: "，请检查 Base URL 或模型 ID", 429: "，请检查服务额度或稍后重试"}.get(exc.code, "")
        raise BusinessError(502, f"{action}失败（HTTP {exc.code}）{hint}") from exc
    except OSError as exc:
        raise _provider_connection_error(action, exc) from exc
    except ValueError as exc:
        raise BusinessError(502, f"{action}失败：模型服务未返回有效 JSON，请检查 Base URL") from exc
    if not isinstance(result, dict) or result.get("error"):
        raise BusinessError(502, f"{action}失败：模型服务返回错误或格式不兼容")
    return result

def _model_ids(base_url: str, api_key: str) -> list[str]:
    result = _provider_request(base_url + "/models", api_key, "获取模型列表")
    data = result.get("data")
    if not isinstance(data, list):
        raise BusinessError(502, "服务未返回兼容的模型列表，可手动输入模型 ID 后检查连接")
    return sorted({item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]})

class ProviderConnectionInput(BaseModel):
    base_url: str = ""
    api_key: str = ""
    clear_api_key: bool = False

class ProviderTestInput(ProviderConnectionInput):
    model: str = Field(default="", max_length=200)
    sub_agent_model: str = Field(default="", max_length=200)
    reasoning_effort: config_store.ReasoningEffort | None = None

def _connection_settings(kind: str, payload: ProviderConnectionInput) -> tuple[str, str]:
    if kind not in {"agent", "vision", "audit"}:
        raise BusinessError(404, "未知模型类型")
    raw_base = payload.base_url.strip()
    vision = config_store._profile("vision") if kind == "audit" else None
    if kind == "audit" and not raw_base:
        base = config_store._provider_base_url(vision["base_url"])
    else:
        base = config_store._provider_base_url(payload.base_url)
    key = payload.api_key.strip()
    if not key and not payload.clear_api_key:
        saved = config_store._profile(kind)
        if kind == "audit" and not raw_base:
            if saved["api_key"] and saved["base_url"] and config_store._same_provider(base, saved["base_url"]):
                key = saved["api_key"]
            elif vision and vision["api_key"]:
                key = vision["api_key"]
        elif saved["api_key"]:
            if saved["base_url"] and not config_store._same_provider(base, saved["base_url"]):
                raise BusinessError(422, "更换 Base URL 时请重新输入 API Key，避免向新地址发送旧密钥")
            key = saved["api_key"]
        elif kind == "audit" and vision and vision["api_key"] and config_store._same_provider(base, vision["base_url"]):
            key = vision["api_key"]
    if not key:
        raise BusinessError(422, "请填写此服务的 API Key")
    return base, key

def list_models(kind: str, payload: ProviderConnectionInput):
    base, key = _connection_settings(kind, payload)
    return {"models": [{"id": item} for item in _model_ids(base, key)]}

def test_model_config(kind: str, payload: ProviderTestInput):
    base, key = _connection_settings(kind, payload)
    model = payload.model.strip()
    if kind == "audit" and not model:
        model = config_store._profile("vision")["model"]
    if not model:
        raise BusinessError(422, "请填写审核模型 ID 或先配置视觉模型" if kind == "audit" else "请填写模型 ID")
    if kind == "agent":
        sub_model = payload.sub_agent_model.strip()
        checks = [("主 Agent", model)]
        if sub_model and sub_model != model:
            checks.append(("子 Agent", sub_model))
        for role, model_id in checks:
            action = f"{role} Responses 连接检查"
            result = _provider_request(base + "/responses", key, action, {
                "model": model_id, "input": "Reply OK.", "max_output_tokens": 32, "store": False,
                "reasoning": {"effort": payload.reasoning_effort or config_store._agent_reasoning_effort()},
            })
            if not isinstance(result.get("output"), list) or result.get("status") not in ("completed", "incomplete"):
                raise BusinessError(502, f"{action}失败：服务未返回兼容的 Responses 结果")
        return {"ok": True, "message": "Agent 模型 Responses API 连接正常。"}

    image = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(image, format="PNG")
    encoded = base64.b64encode(image.getvalue()).decode("ascii")
    if kind == "audit":
        effort = payload.reasoning_effort or config_store._audit_reasoning_effort() or config_store._vision_reasoning_effort()
        action = "审核模型连接检查"
        ok_message = "审核模型连接正常，已接受测试图片。"
    else:
        effort = payload.reasoning_effort or config_store._vision_reasoning_effort()
        action = "视觉模型连接检查"
        ok_message = "视觉模型连接正常，已接受测试图片。"
    result = _provider_request(base + "/responses", key, action, {
        "model": model, "store": False, "max_output_tokens": 32,
        "reasoning": {"effort": effort},
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": "Name the color in one word."},
            {"type": "input_image", "image_url": f"data:image/png;base64,{encoded}"},
        ]}],
    })
    if not isinstance(result.get("output"), list) or result.get("status") not in {"completed", "incomplete"}:
        raise BusinessError(502, f"{action}失败：服务未返回兼容的 Responses 结果")
    return {"ok": True, "message": ok_message}
