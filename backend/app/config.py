from __future__ import annotations

import json
import os
from typing import Any, Literal
from urllib.parse import urlparse
from .errors import BusinessError
from pydantic import BaseModel, Field
from . import constants
from . import db as storage

def _settings_cipher(create: bool = False):
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise BusinessError(503, "缺少密钥加密依赖，请重新安装 backend 依赖") from exc
    path = storage.DATA_DIR / ".secrets" / "provider.key"
    if create and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = Fernet.generate_key()
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as stream:
                stream.write(key)
    try:
        return Fernet(path.read_bytes())
    except OSError as exc:
        raise BusinessError(503, "本地密钥文件不可用") from exc

def _stored_setting(key: str, default: str = "") -> str:
    with storage.connect() as db:
        row = db.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default

def _redact_secrets(value: str) -> str:
    secrets = [os.getenv("AGENT_API_KEY", ""), os.getenv("VISION_API_KEY", ""), os.getenv("AUDIT_API_KEY", "")]
    for kind in ("agent", "vision", "audit"):
        try:
            secret = _profile(kind)["api_key"]
            if secret: secrets.append(secret)
        except Exception:
            pass
    for secret in sorted(set(filter(None, secrets)), key=len, reverse=True):
        value = value.replace(secret, "[REDACTED]")
    return value

COLLECTOR_POLICIES = {"open", "strict"}
ReasoningEffort = Literal["minimal", "low", "medium", "high", "xhigh"]
AGENT_REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh"}

def _agent_reasoning_effort() -> str:
    value = _stored_setting("agent.reasoning_effort", "high").strip().lower()
    return value if value in AGENT_REASONING_EFFORTS else "high"

def _vision_reasoning_effort() -> str:
    value = _stored_setting("vision.reasoning_effort", "high").strip().lower()
    return value if value in AGENT_REASONING_EFFORTS else "high"

def _audit_reasoning_effort() -> str:
    value = _stored_setting("audit.reasoning_effort", "").strip().lower()
    return value if value in AGENT_REASONING_EFFORTS else ""

def _collector_policy() -> str:
    """open: 任意来源都尝试采集，许可判断后移到导出闸门；strict: 保留旧的关键词拦截。"""
    value = _stored_setting("collector.policy", "open").strip().lower()
    return value if value in COLLECTOR_POLICIES else "open"

def _collector_options() -> dict[str, Any]:
    with storage.connect() as db:
        settings = {key.removeprefix("collector."): value for key, value in db.execute(
            "SELECT key,value FROM app_settings WHERE key LIKE 'collector.%'"
        )}

    def number(key: str, default: int, maximum: int) -> int:
        try:
            return min(max(int(settings.get(key, default)), 1), maximum)
        except ValueError:
            return default

    policy = settings.get("policy", "open").strip().lower()
    mode = settings.get("resolution_mode", "any")
    if mode not in {"any", "custom", *constants.RESOLUTION_PRESETS}:
        mode = "any"
    long_edge = number("custom_long_edge", 1280, constants.MAX_RESOLUTION_EDGE)
    short_edge = min(number("custom_short_edge", 720, constants.MAX_RESOLUTION_EDGE), long_edge)
    return {
        "policy": policy if policy in COLLECTOR_POLICIES else "open",
        "allow_private_hosts": settings.get("allow_private_hosts", "0").strip().lower() in {"1", "true", "yes", "on"},
        "max_image_mib": number("max_image_mib", constants.DEFAULT_IMAGE_DOWNLOAD_MIB, constants.MAX_IMAGE_DOWNLOAD_MIB),
        "resolution_mode": mode,
        "custom_long_edge": long_edge,
        "custom_short_edge": short_edge,
    }

def _source_credentials(source_id: str) -> dict[str, Any]:
    token = _stored_setting(f"collector.creds.{source_id}")
    if not token:
        return {}
    try:
        value = json.loads(_settings_cipher().decrypt(token.encode()).decode())
    except Exception:
        return {}
    return value if isinstance(value, dict) else {}

def _profile(kind: str) -> dict[str, str]:
    defaults = {
        "agent": {
            "base_url": os.getenv("AGENT_API_BASE_URL", "https://api.openai.com/v1"),
            "main_agent_model": os.getenv("AGENT_MAIN_MODEL", ""),
            "sub_agent_model": os.getenv("AGENT_SUB_MODEL", ""),
        },
        "vision": {
            "base_url": os.getenv("VISION_API_BASE_URL", "https://api.openai.com/v1"),
            "model": os.getenv("VISION_MODEL", ""),
        },
        "audit": {
            "base_url": os.getenv("AUDIT_API_BASE_URL", ""),
            "model": os.getenv("AUDIT_MODEL", ""),
        },
    }
    result = defaults[kind].copy()
    for key in result:
        result[key] = _stored_setting(f"{kind}.{key}", result[key])
    overridden = _stored_setting(f"{kind}.key_override") == "1"
    encrypted = _stored_setting(f"{kind}.api_key_ciphertext")
    env_key = {"agent": "AGENT_API_KEY", "vision": "VISION_API_KEY", "audit": "AUDIT_API_KEY"}[kind]
    if encrypted:
        try:
            result["api_key"] = _settings_cipher().decrypt(encrypted.encode()).decode()
        except Exception:
            result["api_key"] = ""
    elif not overridden:
        result["api_key"] = os.getenv(env_key, "")
    else:
        result["api_key"] = ""
    return result

def _effective_audit_profile() -> dict[str, Any]:
    raw = _profile("audit")
    vision = _profile("vision")
    raw_base = raw["base_url"].strip()
    raw_model = raw["model"].strip()
    raw_key = raw["api_key"]
    raw_effort = _audit_reasoning_effort()
    using_vision_model = not bool(raw_model)
    effective_base = raw_base or vision["base_url"]
    effective_model = vision["model"] if using_vision_model else raw_model
    overridden = _stored_setting("audit.key_override") == "1"
    if raw_key:
        effective_key = raw_key
    elif using_vision_model and not raw_base:
        effective_key = vision["api_key"]
    elif not overridden and _same_provider(effective_base, vision["base_url"]):
        effective_key = vision["api_key"]
    else:
        effective_key = ""
    return {
        "base_url": raw_base,
        "model": raw_model,
        "reasoning_effort": raw_effort,
        "api_key_configured": bool(raw_key),
        "using_vision_fallback": using_vision_model,
        "effective_base_url": effective_base,
        "effective_model": effective_model,
        "effective_reasoning_effort": raw_effort or _vision_reasoning_effort(),
        "configured": bool(effective_key and effective_model),
        "_api_key": effective_key,
    }

def _public_profile(kind: str) -> dict[str, Any]:
    if kind == "audit":
        effective = _effective_audit_profile()
        return {k: v for k, v in effective.items() if k != "_api_key"}
    value = _profile(kind)
    model_key = "main_agent_model" if kind == "agent" else "model"
    profile = {
        "base_url": value["base_url"],
        "main_agent_model": value.get("main_agent_model", ""),
        "sub_agent_model": value.get("sub_agent_model", ""),
        "model": value.get("model", ""),
        "api_key_configured": bool(value["api_key"]),
        "configured": bool(value["api_key"] and value.get(model_key)),
    }
    if kind == "agent":
        profile["reasoning_effort"] = _agent_reasoning_effort()
    elif kind == "vision":
        profile["reasoning_effort"] = _vision_reasoning_effort()
    return profile

def _provider_base_url(value: str) -> str:
    base_url = value.strip().rstrip("/")
    try:
        url = urlparse(base_url)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.query or url.fragment or url.params or any(char.isspace() for char in base_url)):
            raise ValueError
        _ = url.port
    except ValueError as exc:
        raise BusinessError(422, "Base URL 必须是有效的 HTTP(S) API 地址，不能包含凭据、查询参数或片段") from exc
    for endpoint in ("/chat/completions", "/responses", "/models"):
        if url.path.endswith(endpoint):
            return base_url.removesuffix(endpoint).rstrip("/")
    return base_url

def _save_profile(kind: str, payload: AgentSettingsInput | VisionSettingsInput) -> dict[str, Any]:
    current = _profile(kind)
    base_url = _provider_base_url(payload.base_url)
    if current["api_key"] and not payload.api_key.strip() and not payload.clear_api_key and not _same_provider(base_url, current["base_url"]):
        raise BusinessError(422, "更换 Base URL 时请重新输入 API Key，避免向新地址发送旧密钥")
    pairs = {"base_url": base_url}
    if kind == "agent":
        pairs.update(main_agent_model=payload.main_agent_model.strip(), sub_agent_model=payload.sub_agent_model.strip(),
                     reasoning_effort=payload.reasoning_effort or _agent_reasoning_effort())
    else:
        pairs["model"] = payload.model.strip()
        pairs["reasoning_effort"] = payload.reasoning_effort or _vision_reasoning_effort()
    with storage.connect() as db:
        for key, value in pairs.items():
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (f"{kind}.{key}", value))
        if payload.api_key.strip():
            token = _settings_cipher(create=True).encrypt(payload.api_key.strip().encode()).decode()
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (f"{kind}.api_key_ciphertext", token))
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value='1'", (f"{kind}.key_override", "1"))
        elif payload.clear_api_key:
            db.execute("DELETE FROM app_settings WHERE key=?", (f"{kind}.api_key_ciphertext",))
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value='1'", (f"{kind}.key_override", "1"))
        db.commit()
    return _public_profile(kind)

def _same_provider(base_url: str, saved_url: str) -> bool:
    try:
        return base_url == _provider_base_url(saved_url)
    except BusinessError:
        return False

class AgentSettingsInput(BaseModel):
    base_url: str = Field(min_length=8, max_length=2000)
    api_key: str = Field(default="", max_length=8192)
    clear_api_key: bool = False
    main_agent_model: str = Field(min_length=1, max_length=200)
    sub_agent_model: str = Field(min_length=1, max_length=200)
    reasoning_effort: ReasoningEffort | None = None

class VisionSettingsInput(BaseModel):
    base_url: str = Field(min_length=8, max_length=2000)
    api_key: str = Field(default="", max_length=8192)
    clear_api_key: bool = False
    model: str = Field(min_length=1, max_length=200)
    reasoning_effort: ReasoningEffort | None = None

class AuditSettingsInput(BaseModel):
    base_url: str = Field(default="", max_length=2000)
    api_key: str = Field(default="", max_length=8192)
    clear_api_key: bool = False
    model: str = Field(default="", max_length=200)
    reasoning_effort: ReasoningEffort | Literal[""] | None = None

class CollectorInput(BaseModel):
    policy: str = Field(default="open", pattern="^(open|strict)$")
    allow_private_hosts: bool = False
    max_image_mib: int = Field(default=constants.DEFAULT_IMAGE_DOWNLOAD_MIB, ge=1, le=constants.MAX_IMAGE_DOWNLOAD_MIB)
    resolution_mode: Literal["any", "720p", "1080p", "custom"] = "any"
    custom_long_edge: int = Field(default=1280, ge=1, le=constants.MAX_RESOLUTION_EDGE)
    custom_short_edge: int = Field(default=720, ge=1, le=constants.MAX_RESOLUTION_EDGE)

def get_collector_config():
    return _collector_options()

def save_collector_config(payload: CollectorInput):
    if payload.custom_short_edge > payload.custom_long_edge:
        raise BusinessError(422, "自定义分辨率的短边不能大于长边")
    pairs = {key: str(value) for key, value in payload.model_dump().items()}
    pairs["allow_private_hosts"] = "1" if payload.allow_private_hosts else "0"
    with storage.connect() as db:
        for key, value in pairs.items():
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (f"collector.{key}", value))
        db.commit()
    return _collector_options()

def save_agent_config(payload: AgentSettingsInput):
    return _save_profile("agent", payload)

def save_vision_config(payload: VisionSettingsInput):
    return _save_profile("vision", payload)

def save_audit_config(payload: AuditSettingsInput):
    current = _profile("audit")
    raw_base = payload.base_url.strip()
    base_url = _provider_base_url(raw_base) if raw_base else ""
    if current["api_key"] and not payload.api_key.strip() and not payload.clear_api_key and base_url and current["base_url"] and not _same_provider(base_url, current["base_url"]):
        raise BusinessError(422, "更换 Base URL 时请重新输入 API Key，避免向新地址发送旧密钥")
    effort = _audit_reasoning_effort() if payload.reasoning_effort is None else payload.reasoning_effort
    pairs = {
        "base_url": base_url,
        "model": payload.model.strip(),
        "reasoning_effort": effort,
    }
    with storage.connect() as db:
        for key, value in pairs.items():
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (f"audit.{key}", value))
        if payload.api_key.strip():
            token = _settings_cipher(create=True).encrypt(payload.api_key.strip().encode()).decode()
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("audit.api_key_ciphertext", token))
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value='1'", ("audit.key_override", "1"))
        elif payload.clear_api_key:
            db.execute("DELETE FROM app_settings WHERE key=?", ("audit.api_key_ciphertext",))
            if not base_url and not pairs["model"]:
                db.execute("DELETE FROM app_settings WHERE key=?", ("audit.key_override",))
            else:
                db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value='1'", ("audit.key_override", "1"))
        db.commit()
    return _public_profile("audit")

def _event(batch_id: str, source_id: str | None, stage: str, status: str, detail: str = "", *, source_status: str | None = None):
    detail = _redact_secrets(detail)
    with storage.connect() as db:
        db.execute("INSERT INTO batch_events(batch_id,source_id,stage,status,detail,created_at) VALUES(?,?,?,?,?,?)",
                   (batch_id, source_id, stage, status, detail[:2000], storage.now()))
        if source_id:
            progress = {"adapter": 5, "validation": 20, "collect": 60, "vision": 85, "complete": 100}.get(stage, 0)
            db.execute("UPDATE batch_sources SET stage=?,status=?,error=?,progress=GREATEST(progress,?),updated_at=? WHERE batch_id=? AND source_id=?",
                       (stage, source_status or status, detail[:2000] if status in {"failed", "partial", "no_images", "skipped", "succeeded"} else "", progress, storage.now(), batch_id, source_id))
        db.commit()
