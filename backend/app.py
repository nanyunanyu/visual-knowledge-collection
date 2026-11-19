from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import ssl
import socket
import subprocess
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urljoin, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

import certifi
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from PIL import Image, ImageFilter, UnidentifiedImageError
from openpyxl import load_workbook
from pydantic import BaseModel, Field
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / "backend" / ".env")
DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data")).resolve()
IMAGE_DIR = DATA_DIR / "images"
DB_PATH = DATA_DIR / "app.db"
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
CSV_FIELDS = ["id", "file", "discipline", "subfield", "image_type", "knowledge_point", "description"]
ALLOWED_IMAGES = {".jpg", ".jpeg", ".png"}

DATA_DIR.mkdir(parents=True, exist_ok=True)
IMAGE_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="多学科视觉知识生产工作台", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def init_db() -> None:
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS batches (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL,
            source_name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'imported'
        );
        CREATE TABLE IF NOT EXISTS records (
            id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
            file TEXT NOT NULL, stored_file TEXT NOT NULL, discipline TEXT NOT NULL,
            subfield TEXT NOT NULL, image_type TEXT NOT NULL, knowledge_point TEXT NOT NULL,
            description TEXT NOT NULL, image_sha256 TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
            quality TEXT NOT NULL DEFAULT 'unchecked', quality_note TEXT NOT NULL DEFAULT '',
            reviewer TEXT NOT NULL DEFAULT '', review_note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS provenance (
            record_id TEXT PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
            source_url TEXT NOT NULL DEFAULT '', source_name TEXT NOT NULL DEFAULT '', source_id TEXT NOT NULL DEFAULT '',
            license TEXT NOT NULL DEFAULT '', attribution TEXT NOT NULL DEFAULT '',
            usage_scope TEXT NOT NULL DEFAULT 'internal_research', verified INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, record_id TEXT NOT NULL,
            action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sources (
            id TEXT PRIMARY KEY, category TEXT NOT NULL DEFAULT '', name TEXT NOT NULL,
            url TEXT NOT NULL DEFAULT '', disciplines TEXT NOT NULL DEFAULT '',
            image_types TEXT NOT NULL DEFAULT '', estimated_scale TEXT NOT NULL DEFAULT '',
            license TEXT NOT NULL DEFAULT '', acquisition TEXT NOT NULL DEFAULT '',
            priority TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
            extra_hosts TEXT NOT NULL DEFAULT '', access_policy TEXT NOT NULL DEFAULT 'auto',
            deleted_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(name,url)
        );
        CREATE TABLE IF NOT EXISTS model_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT, record_id TEXT NOT NULL, model TEXT NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS batch_sources (
            id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
            source_id TEXT NOT NULL REFERENCES sources(id), status TEXT NOT NULL DEFAULT 'queued',
            stage TEXT NOT NULL DEFAULT 'queued', progress INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '', adapter_json TEXT NOT NULL DEFAULT '', collected_bytes INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0, collected_count INTEGER NOT NULL DEFAULT 0, duplicate_count INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
            UNIQUE(batch_id, source_id)
        );
        CREATE TABLE IF NOT EXISTS batch_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL, source_id TEXT,
            stage TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS image_hashes (
            sha256 TEXT PRIMARY KEY, record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
            first_batch_id TEXT NOT NULL, first_source_id TEXT NOT NULL DEFAULT '', first_source_url TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS image_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT NOT NULL, batch_id TEXT NOT NULL,
            source_id TEXT NOT NULL DEFAULT '', image_url TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL,
            record_id TEXT NOT NULL DEFAULT '', first_record_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS image_observations_source ON image_observations(source_id, outcome);
        CREATE INDEX IF NOT EXISTS records_batch_status ON records(batch_id, status);
        CREATE INDEX IF NOT EXISTS records_discipline ON records(discipline, subfield);
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(records)")}
        if "image_sha256" not in columns:
            db.execute("ALTER TABLE records ADD COLUMN image_sha256 TEXT NOT NULL DEFAULT ''")
        source_columns = {row[1] for row in db.execute("PRAGMA table_info(batch_sources)")}
        if "collected_bytes" not in source_columns:
            db.execute("ALTER TABLE batch_sources ADD COLUMN collected_bytes INTEGER NOT NULL DEFAULT 0")
        for column in ("collected_count", "duplicate_count"):
            if column not in source_columns:
                db.execute(f"ALTER TABLE batch_sources ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        source_table_columns = {row[1] for row in db.execute("PRAGMA table_info(sources)")}
        for column, ddl in (("extra_hosts", "TEXT NOT NULL DEFAULT ''"), ("access_policy", "TEXT NOT NULL DEFAULT 'auto'"), ("deleted_at", "TEXT NOT NULL DEFAULT ''")):
            if column not in source_table_columns:
                db.execute(f"ALTER TABLE sources ADD COLUMN {column} {ddl}")
        provenance_columns = {row[1] for row in db.execute("PRAGMA table_info(provenance)")}
        if "source_id" not in provenance_columns:
            db.execute("ALTER TABLE provenance ADD COLUMN source_id TEXT NOT NULL DEFAULT ''")
        # Register hashes already present so new batches deduplicate against imported and earlier records.
        db.execute("""INSERT OR IGNORE INTO image_hashes(sha256,record_id,first_batch_id,first_source_id,first_source_url,created_at)
            SELECT r.image_sha256,r.id,r.batch_id,COALESCE(p.source_id,''),COALESCE(p.source_url,''),r.created_at
            FROM records r LEFT JOIN provenance p ON p.record_id=r.id
            WHERE r.image_sha256!='' ORDER BY r.created_at,r.id""")


init_db()


def row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _settings_cipher(create: bool = False):
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise HTTPException(503, "缺少密钥加密依赖，请重新安装 backend 依赖") from exc
    path = DATA_DIR / ".secrets" / "provider.key"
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
        raise HTTPException(503, "本地密钥文件不可用") from exc


def _stored_setting(key: str, default: str = "") -> str:
    with connect() as db:
        row = db.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def _redact_secrets(value: str) -> str:
    secrets = [os.getenv("AGENT_API_KEY", ""), os.getenv("VISION_API_KEY", "")]
    for kind in ("agent", "vision"):
        try:
            secret = _profile(kind)["api_key"]
            if secret: secrets.append(secret)
        except Exception:
            pass
    for secret in sorted(set(filter(None, secrets)), key=len, reverse=True):
        value = value.replace(secret, "[REDACTED]")
    return value


COLLECTOR_POLICIES = {"open", "strict"}
COLLECTOR_DEFAULTS = {"policy": "open", "allow_private_hosts": "0", "max_pages": "3"}


def _collector_policy() -> str:
    """open: 任意来源都尝试采集，许可判断后移到导出闸门；strict: 保留旧的关键词拦截。"""
    value = _stored_setting("collector.policy", COLLECTOR_DEFAULTS["policy"]).strip().lower()
    return value if value in COLLECTOR_POLICIES else "open"


def _collector_options() -> dict[str, Any]:
    trust = {"1", "true", "yes", "on"}
    try:
        pages = int(_stored_setting("collector.max_pages", COLLECTOR_DEFAULTS["max_pages"]))
    except ValueError:
        pages = 3
    return {
        "policy": _collector_policy(),
        "allow_private_hosts": _stored_setting("collector.allow_private_hosts", "0").strip().lower() in trust,
        "max_pages": min(max(pages, 1), 10),
    }


def _host_allowed(url_or_host: str, allowed_hosts: set[str], extra_hosts: set[str] | None = None) -> bool:
    target = (url_or_host or "").strip()
    if not target:
        return False
    parsed = urlparse(target if "//" in target else f"//{target}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    for item in (extra_hosts or set()):
        if host == (item or "").lower().rstrip("."):
            return True
    for raw in allowed_hosts:
        allowed = (raw or "").lower().rstrip(".")
        if not allowed:
            continue
        if host == allowed or host.endswith("." + allowed):
            return True
        # 同站兄弟子域（如来源 www.example.org，图片在 static.example.org）
        if allowed.count(".") >= 2 and host.count(".") >= 2 and host.split(".")[-2:] == allowed.split(".")[-2:]:
            return True
    return False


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
    }
    result = defaults[kind].copy()
    for key in result:
        result[key] = _stored_setting(f"{kind}.{key}", result[key])
    overridden = _stored_setting(f"{kind}.key_override") == "1"
    encrypted = _stored_setting(f"{kind}.api_key_ciphertext")
    if encrypted:
        try:
            result["api_key"] = _settings_cipher().decrypt(encrypted.encode()).decode()
        except Exception:
            result["api_key"] = ""
    elif not overridden:
        result["api_key"] = os.getenv("AGENT_API_KEY" if kind == "agent" else "VISION_API_KEY", "")
    else:
        result["api_key"] = ""
    return result


def _public_profile(kind: str) -> dict[str, Any]:
    value = _profile(kind)
    model_key = "main_agent_model" if kind == "agent" else "model"
    return {
        "base_url": value["base_url"],
        "main_agent_model": value.get("main_agent_model", ""),
        "sub_agent_model": value.get("sub_agent_model", ""),
        "model": value.get("model", ""),
        "api_key_configured": bool(value["api_key"]),
        "configured": bool(value["api_key"] and value.get(model_key)),
    }


def _provider_base_url(value: str) -> str:
    base_url = value.strip().rstrip("/")
    try:
        url = urlparse(base_url)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.query or url.fragment or url.params or any(char.isspace() for char in base_url)):
            raise ValueError
        _ = url.port
    except ValueError as exc:
        raise HTTPException(422, "Base URL 必须是有效的 HTTP(S) API 地址，不能包含凭据、查询参数或片段") from exc
    for endpoint in ("/chat/completions", "/responses", "/models"):
        if url.path.endswith(endpoint):
            return base_url.removesuffix(endpoint).rstrip("/")
    return base_url


def _save_profile(kind: str, payload: AgentSettingsInput | VisionSettingsInput) -> dict[str, Any]:
    current = _profile(kind)
    base_url = _provider_base_url(payload.base_url)
    if current["api_key"] and not payload.api_key.strip() and not payload.clear_api_key and not _same_provider(base_url, current["base_url"]):
        raise HTTPException(422, "更换 Base URL 时请重新输入 API Key，避免向新地址发送旧密钥")
    pairs = {"base_url": base_url}
    if kind == "agent":
        pairs.update(main_agent_model=payload.main_agent_model.strip(), sub_agent_model=payload.sub_agent_model.strip())
    else:
        pairs["model"] = payload.model.strip()
    with connect() as db:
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
    except HTTPException:
        return False


def _open_provider(request: Request, timeout: int):
    request.add_header("User-Agent", f"VisualKnowledgeWorkbench/{app.version}")
    if request.type != "https":
        return urlopen(request, timeout=timeout)
    context = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if not (paths.cafile or paths.capath or os.getenv("SSL_CERT_FILE") or os.getenv("SSL_CERT_DIR")):
        # Python.org macOS installs may not have a default CA bundle configured.
        context.load_verify_locations(cafile=certifi.where())
    return urlopen(request, timeout=timeout, context=context)


def _provider_connection_error(action: str, exc: OSError) -> HTTPException:
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        detail = "TLS 证书验证失败，请检查服务证书或代理的根证书配置"
    elif isinstance(reason, (TimeoutError, socket.timeout)):
        detail = "连接模型服务超时，请检查网络或代理"
    elif isinstance(reason, socket.gaierror):
        detail = "无法解析模型服务域名，请检查 Base URL 和 DNS"
    else:
        detail = "无法连接模型服务，请检查 Base URL、网络或代理"
    return HTTPException(502, f"{action}失败：{detail}")


def _provider_request(url: str, api_key: str, action: str, body: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        request = Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
        with _open_provider(request, timeout=20 if body is None else 40) as response:
            result = json.loads(response.read(2_000_000))
    except HTTPError as exc:
        hint = {401: "，请检查 API Key", 403: "，服务拒绝访问，请检查 API Key 权限或网关访问规则",
                404: "，请检查 Base URL 或模型 ID", 429: "，请检查服务额度或稍后重试"}.get(exc.code, "")
        raise HTTPException(502, f"{action}失败（HTTP {exc.code}）{hint}") from exc
    except OSError as exc:
        raise _provider_connection_error(action, exc) from exc
    except ValueError as exc:
        raise HTTPException(502, f"{action}失败：模型服务未返回有效 JSON，请检查 Base URL") from exc
    if not isinstance(result, dict) or result.get("error"):
        raise HTTPException(502, f"{action}失败：模型服务返回错误或格式不兼容")
    return result


def _model_ids(base_url: str, api_key: str) -> list[str]:
    result = _provider_request(base_url + "/models", api_key, "获取模型列表")
    data = result.get("data")
    if not isinstance(data, list):
        raise HTTPException(502, "服务未返回兼容的模型列表，可手动输入模型 ID 后检查连接")
    return sorted({item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]})


def log_event(db: sqlite3.Connection, record_id: str, action: str, detail: str = "") -> None:
    db.execute("INSERT INTO events(record_id,action,detail,created_at) VALUES(?,?,?,?)",
               (record_id, action, detail, now()))


def safe_image_name(name: str) -> str:
    normalized = name.replace("\\", "/")
    base = PurePosixPath(normalized).name
    if base != normalized:
        raise ValueError(f"CSV 图片字段必须是文件名，不能包含目录：{name}")
    if not base or Path(base).suffix.lower() not in ALLOWED_IMAGES:
        raise ValueError(f"不支持的图片文件：{name}")
    return base


def image_quality(blob: bytes) -> tuple[str, str, str]:
    digest = hashlib.sha256(blob).hexdigest()
    try:
        with Image.open(io.BytesIO(blob)) as image:
            image.verify()
        with Image.open(io.BytesIO(blob)) as image:
            width, height = image.size
            if min(width, height) < 320:
                return digest, "review", f"图片分辨率偏低：{width}×{height}，建议人工确认细节是否可辨。"
            gray = image.convert("L").resize((256, 256))
            edges = gray.filter(ImageFilter.FIND_EDGES)
            pixels = list(edges.get_flattened_data())
            average = sum(pixels) / len(pixels)
            variance = sum((p - average) ** 2 for p in pixels) / len(pixels)
            if variance < 12:
                return digest, "review", "图像边缘细节较少，可能模糊或内容过于空白，请人工确认。"
            return digest, "pass", f"图片可读取，分辨率 {width}×{height}。"
    except (UnidentifiedImageError, OSError, ValueError):
        return digest, "reject", "图片无法解码或文件已损坏。"


class ReviewInput(BaseModel):
    status: str = Field(pattern="^(approved|rejected|pending)$")
    reviewer: str = Field(default="", max_length=120)
    note: str = Field(default="", max_length=2000)
    source_url: str = Field(default="", max_length=2000)
    source_name: str = Field(default="", max_length=300)
    license: str = Field(default="", max_length=300)
    attribution: str = Field(default="", max_length=1000)
    usage_scope: str = Field(default="internal_research", max_length=80)
    license_verified: bool = False
    quality_override_confirmed: bool = False


class RecordEdit(BaseModel):
    discipline: str = Field(min_length=1, max_length=100)
    subfield: str = Field(min_length=1, max_length=100)
    image_type: str = Field(min_length=1, max_length=100)
    knowledge_point: str = Field(min_length=1, max_length=300)
    description: str = Field(min_length=30, max_length=10000)


class AgentSettingsInput(BaseModel):
    base_url: str = Field(min_length=8, max_length=2000)
    api_key: str = Field(default="", max_length=8192)
    clear_api_key: bool = False
    main_agent_model: str = Field(min_length=1, max_length=200)
    sub_agent_model: str = Field(min_length=1, max_length=200)


class VisionSettingsInput(BaseModel):
    base_url: str = Field(min_length=8, max_length=2000)
    api_key: str = Field(default="", max_length=8192)
    clear_api_key: bool = False
    model: str = Field(min_length=1, max_length=200)


class ProviderConnectionInput(BaseModel):
    base_url: str = ""
    api_key: str = ""
    clear_api_key: bool = False


class ProviderTestInput(ProviderConnectionInput):
    model: str = Field(default="", max_length=200)
    sub_agent_model: str = Field(default="", max_length=200)


class SourceBatchInput(BaseModel):
    name: str = Field(default="", max_length=200)
    source_ids: list[str] = Field(min_length=1, max_length=1000)
    max_per_source: int = Field(default=20, ge=1, le=50)


class CollectorInput(BaseModel):
    policy: str = Field(default="open", pattern="^(open|strict)$")
    allow_private_hosts: bool = False
    max_pages: int = Field(default=3, ge=1, le=10)


class SourcePatchInput(BaseModel):
    extra_hosts: str = Field(default="", max_length=1000)
    access_policy: str = Field(default="auto", pattern="^(auto|credentials|manual)$")


class SourceCredentialsInput(BaseModel):
    headers: dict[str, str] = Field(default_factory=dict)
    cookies: str = Field(default="", max_length=8000)
    clear: bool = False


def get_record(db: sqlite3.Connection, record_id: str) -> sqlite3.Row:
    row = db.execute("""SELECT r.*, p.source_url,p.source_name,p.license,p.attribution,
        p.usage_scope,p.verified AS license_verified FROM records r
        LEFT JOIN provenance p ON p.record_id=r.id WHERE r.id=?""", (record_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "未找到该记录")
    return row


@app.get("/api/health")
def health():
    return {"ok": True, "model_configured": _public_profile("vision")["configured"],
            "agent_configured": _public_profile("agent")["configured"]}


@app.get("/api/config")
def config():
    return {"agent": _public_profile("agent"), "vision": _public_profile("vision"),
            "codex_cli_available": __import__("shutil").which("codex") is not None,
            "collector": _collector_options()}


@app.get("/api/config/collector")
def get_collector_config():
    return _collector_options()


@app.post("/api/config/collector")
def save_collector_config(payload: CollectorInput):
    pairs = {
        "policy": payload.policy,
        "allow_private_hosts": "1" if payload.allow_private_hosts else "0",
        "max_pages": str(payload.max_pages),
    }
    with connect() as db:
        for key, value in pairs.items():
            db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (f"collector.{key}", value))
        db.commit()
    return _collector_options()


@app.post("/api/config/agent")
def save_agent_config(payload: AgentSettingsInput):
    return _save_profile("agent", payload)


@app.post("/api/config/vision")
def save_vision_config(payload: VisionSettingsInput):
    return _save_profile("vision", payload)


def _connection_settings(kind: str, payload: ProviderConnectionInput) -> tuple[str, str]:
    if kind not in {"agent", "vision"}:
        raise HTTPException(404, "未知模型类型")
    base = _provider_base_url(payload.base_url)
    key = payload.api_key.strip()
    if not key and not payload.clear_api_key:
        saved = _profile(kind)
        if saved["api_key"] and not _same_provider(base, saved["base_url"]):
            raise HTTPException(422, "更换 Base URL 时请重新输入 API Key，避免向新地址发送旧密钥")
        key = saved["api_key"]
    if not key:
        raise HTTPException(422, "请填写此服务的 API Key")
    return base, key


@app.post("/api/config/{kind}/models")
def list_models(kind: str, payload: ProviderConnectionInput):
    base, key = _connection_settings(kind, payload)
    return {"models": [{"id": item} for item in _model_ids(base, key)]}


@app.post("/api/config/{kind}/test")
def test_model_config(kind: str, payload: ProviderTestInput):
    base, key = _connection_settings(kind, payload)
    model = payload.model.strip()
    if not model:
        raise HTTPException(422, "请填写模型 ID")
    if kind == "agent":
        sub_model = payload.sub_agent_model.strip()
        checks = [("主 Agent", model)]
        if sub_model and sub_model != model:
            checks.append(("子 Agent", sub_model))
        for role, model_id in checks:
            action = f"{role} Responses 连接检查"
            result = _provider_request(base + "/responses", key, action, {
                "model": model_id, "input": "Reply OK.", "max_output_tokens": 32, "store": False,
            })
            if not isinstance(result.get("output"), list) or result.get("status") not in ("completed", "incomplete"):
                raise HTTPException(502, f"{action}失败：服务未返回兼容的 Responses 结果")
        return {"ok": True, "message": "Agent 模型 Responses API 连接正常。"}

    image = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(image, format="PNG")
    encoded = base64.b64encode(image.getvalue()).decode("ascii")
    result = _provider_request(base + "/chat/completions", key, "视觉模型连接检查", {
        "model": model, "messages": [{"role": "user", "content": [
            {"type": "text", "text": "Name the color in one word."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}},
        ]}],
    })
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict) or not isinstance(choices[0].get("message"), dict):
        raise HTTPException(502, "视觉模型连接检查失败：服务未返回兼容的 Chat Completions 结果")
    return {"ok": True, "message": "视觉模型连接正常，已接受测试图片。"}


@app.get("/api/dashboard")
def dashboard():
    with connect() as db:
        total = db.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        batches = db.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
        statuses = {r[0]: r[1] for r in db.execute("SELECT status,COUNT(*) FROM records GROUP BY status")}
        quality_review = db.execute("SELECT COUNT(*) FROM records WHERE quality='review'").fetchone()[0]
        missing_license = db.execute("SELECT COUNT(*) FROM provenance WHERE verified=0 OR license=''").fetchone()[0]
        disciplines = db.execute("SELECT COUNT(DISTINCT discipline) FROM records").fetchone()[0]
        recent = db.execute("SELECT id,name,status,created_at,source_name FROM batches ORDER BY created_at DESC LIMIT 8").fetchall()
        distribution = db.execute("SELECT discipline,COUNT(*) AS count FROM records GROUP BY discipline ORDER BY count DESC LIMIT 8").fetchall()
        model_calls, model_tokens = db.execute("SELECT COUNT(*),COALESCE(SUM(input_tokens+output_tokens),0) FROM model_usage WHERE status='succeeded'").fetchone()
    return {"records": total, "batches": batches, "statuses": statuses,
            "quality_review": quality_review, "missing_license": missing_license,
            "model_calls": model_calls, "model_tokens": model_tokens,
            "disciplines": disciplines, "recent": [row_dict(r) for r in recent],
            "distribution": [row_dict(r) for r in distribution]}


@app.get("/api/batches")
def list_batches():
    with connect() as db:
        rows = db.execute("""SELECT b.*,COUNT(r.id) AS total,
          SUM(CASE WHEN r.status='approved' THEN 1 ELSE 0 END) AS approved,
          SUM(CASE WHEN r.status='pending' THEN 1 ELSE 0 END) AS pending,
          SUM(CASE WHEN r.status='rejected' THEN 1 ELSE 0 END) AS rejected
          FROM batches b LEFT JOIN records r ON r.batch_id=b.id
          GROUP BY b.id ORDER BY b.created_at DESC""").fetchall()
    return [row_dict(r) for r in rows]


@app.get("/api/sources")
def list_sources(q: str = "", category: str = "", limit: int = 500, offset: int = 0):
    limit = min(max(limit, 1), 1000)
    clauses, args = ["deleted_at=''"], []
    if q:
        clauses.append("(name LIKE ? OR disciplines LIKE ? OR image_types LIKE ? OR license LIKE ?)")
        args.extend([f"%{q}%"] * 4)
    if category:
        clauses.append("category=?"); args.append(category)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with connect() as db:
        total = db.execute("SELECT COUNT(*) FROM sources" + where, args).fetchone()[0]
        rows = db.execute("""SELECT s.*,
            (SELECT COUNT(*) FROM records r JOIN provenance p ON p.record_id=r.id
             WHERE p.source_id=s.id OR (p.source_id='' AND p.source_name=s.name)) AS collected_count,
            (SELECT COUNT(*) FROM image_observations o WHERE o.source_id=s.id AND o.outcome='duplicate') AS duplicate_count,
            (SELECT MAX(r.created_at) FROM records r JOIN provenance p ON p.record_id=r.id
             WHERE p.source_id=s.id OR (p.source_id='' AND p.source_name=s.name)) AS last_collected_at
            FROM sources s""" + where.replace("name LIKE", "s.name LIKE").replace("disciplines LIKE", "s.disciplines LIKE").replace("image_types LIKE", "s.image_types LIKE").replace("license LIKE", "s.license LIKE").replace("category=?", "s.category=?") + " ORDER BY s.category,s.name LIMIT ? OFFSET ?", [*args, limit, offset]).fetchall()
        categories = [r[0] for r in db.execute("SELECT DISTINCT category FROM sources WHERE deleted_at='' AND category!='' ORDER BY category")]
    items = [row_dict(r) for r in rows]
    for item in items:
        item["has_been_collected"] = item["collected_count"] > 0
    return {"items": items, "total": total, "categories": categories}


@app.get("/api/sources/{source_id}/duplicates")
def source_duplicates(source_id: str, limit: int = 100, offset: int = 0):
    limit = min(max(limit, 1), 500)
    with connect() as db:
        if not db.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone():
            raise HTTPException(404, "来源不存在")
        rows = db.execute("""SELECT o.sha256,o.batch_id,o.image_url,o.created_at,o.first_record_id,
            r.batch_id AS first_batch_id,p.source_name AS first_source_name
            FROM image_observations o LEFT JOIN records r ON r.id=o.first_record_id
            LEFT JOIN provenance p ON p.record_id=o.first_record_id
            WHERE o.source_id=? AND o.outcome='duplicate'
            ORDER BY o.created_at DESC,o.id DESC LIMIT ? OFFSET ?""", (source_id,limit,offset)).fetchall()
        total = db.execute("SELECT COUNT(*) FROM image_observations WHERE source_id=? AND outcome='duplicate'", (source_id,)).fetchone()[0]
    return {"items":[row_dict(r) for r in rows],"total":total}


@app.patch("/api/sources/{source_id}")
def patch_source(source_id: str, payload: SourcePatchInput):
    with connect() as db:
        if not db.execute("SELECT 1 FROM sources WHERE id=? AND deleted_at=''", (source_id,)).fetchone():
            raise HTTPException(404, "来源不存在")
        db.execute("UPDATE sources SET extra_hosts=?,access_policy=?,updated_at=? WHERE id=?",
                   (payload.extra_hosts.strip(), payload.access_policy, now(), source_id))
        db.commit()
    return {"ok": True, "extra_hosts": payload.extra_hosts.strip(), "access_policy": payload.access_policy}


@app.post("/api/sources/{source_id}/credentials")
def save_source_credentials(source_id: str, payload: SourceCredentialsInput):
    with connect() as db:
        if not db.execute("SELECT 1 FROM sources WHERE id=? AND deleted_at=''", (source_id,)).fetchone():
            raise HTTPException(404, "来源不存在")
    key = f"collector.creds.{source_id}"
    if payload.clear:
        with connect() as db:
            db.execute("DELETE FROM app_settings WHERE key=?", (key,)); db.commit()
        return {"configured": False}
    clean = {str(k).strip(): str(v) for k, v in payload.headers.items() if str(k).strip()}
    blob = json.dumps({"headers": clean, "cookies": payload.cookies.strip()}, ensure_ascii=False)
    token = _settings_cipher(create=True).encrypt(blob.encode()).decode()
    with connect() as db:
        db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, token))
        db.commit()
    return {"configured": bool(clean or payload.cookies.strip())}


@app.post("/api/sources/import")
async def import_sources(file: UploadFile = File(...)):
    filename = file.filename or "sources.xlsx"
    if not filename.lower().endswith(".xlsx"):
        raise HTTPException(400, "请选择 .xlsx 来源表")
    data = await file.read(20 * 1024 * 1024 + 1)
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(413, "来源表超过 20 MB")
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise HTTPException(400, f"无法读取 Excel 文件：{exc}")
    if "图源总表" not in workbook.sheetnames:
        raise HTTPException(400, "来源表需要包含“图源总表”工作表")
    sheet = workbook["图源总表"]
    values = sheet.iter_rows(values_only=True)
    headers = [str(x or "").strip() for x in next(values, ())]
    required = ["类别", "来源名称", "网址/入口", "覆盖大类", "主要学科", "图像类型", "预估规模", "许可/授权", "获取方式", "优先级", "备注"]
    if not all(name in headers for name in required):
        raise HTTPException(400, "图源总表缺少必要列")
    indexes = {name: headers.index(name) for name in required}
    inserted = 0
    with connect() as db:
        for row in values:
            name = str(row[indexes["来源名称"]] or "").strip() if len(row) > indexes["来源名称"] else ""
            if not name:
                continue
            def cell(label: str) -> str:
                i = indexes[label]
                return str(row[i] or "").strip() if i < len(row) else ""
            source_id = hashlib.sha256((cell("来源名称") + "\0" + cell("网址/入口")).encode()).hexdigest()[:24]
            db.execute("""INSERT INTO sources(id,category,name,url,disciplines,image_types,estimated_scale,
              license,acquisition,priority,notes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(name,url) DO UPDATE SET category=excluded.category,disciplines=excluded.disciplines,
              image_types=excluded.image_types,estimated_scale=excluded.estimated_scale,license=excluded.license,
              acquisition=excluded.acquisition,priority=excluded.priority,notes=excluded.notes,updated_at=excluded.updated_at""",
              (source_id, cell("类别"), name, cell("网址/入口"), cell("主要学科") or cell("覆盖大类"),
               cell("图像类型"), cell("预估规模"), cell("许可/授权"), cell("获取方式"),
               cell("优先级"), cell("备注"), now(), now()))
            inserted += 1
    workbook.close()
    return {"imported": inserted, "sources": len(list_sources(limit=1000)["items"]), "filename": filename}


@app.post("/api/import")
async def import_archive(file: UploadFile = File(...)):
    filename = file.filename or "样例.zip"
    if not filename.lower().endswith(".zip"):
        raise HTTPException(400, "请选择 ZIP 压缩包")
    archive = await file.read(MAX_ARCHIVE_BYTES + 1)
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise HTTPException(413, "ZIP 超过 100 MB 上限")
    try:
        zf = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile:
        raise HTTPException(400, "ZIP 文件无法读取")
    names = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        base = PurePosixPath(info.filename.replace("\\", "/")).name
        if base in names:
            raise HTTPException(400, f"ZIP 中存在重名文件，无法可靠配对：{base}")
        names[base] = info
    csv_items = [info for info in names.values() if info.filename.lower().endswith(".csv")]
    if len(csv_items) != 1:
        raise HTTPException(400, "ZIP 必须且只能包含一份 CSV")
    csv_info = csv_items[0]
    try:
        decoded = zf.read(csv_info).decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(decoded))
        if reader.fieldnames != CSV_FIELDS:
            raise HTTPException(400, f"CSV 列必须严格为：{', '.join(CSV_FIELDS)}")
        rows = list(reader)
    except UnicodeDecodeError:
        raise HTTPException(400, "CSV 必须使用 UTF-8 编码")
    if not rows:
        raise HTTPException(400, "CSV 没有数据行")
    if len(rows) > 5000:
        raise HTTPException(400, "单次导入最多 5000 条记录")
    if sum(item.file_size for item in zf.infolist()) > 500 * 1024 * 1024:
        raise HTTPException(413, "ZIP 解压后总大小超过 500 MB")
    seen: set[str] = set()
    seen_files: set[str] = set()
    parsed: list[tuple[dict[str, str], str, bytes, str, str, str]] = []
    for line, row in enumerate(rows, 2):
        if not all((row.get(k) or "").strip() for k in CSV_FIELDS):
            raise HTTPException(400, f"CSV 第 {line} 行存在空字段")
        record_id = row["id"].strip()
        if record_id in seen:
            raise HTTPException(400, f"CSV 中 id 重复：{record_id}")
        seen.add(record_id)
        try:
            image_name = safe_image_name(row["file"].strip())
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if image_name.casefold() in seen_files:
            raise HTTPException(400, f"CSV 图片文件名重复：{image_name}")
        seen_files.add(image_name.casefold())
        info = names.get(image_name)
        if info is None:
            raise HTTPException(400, f"找不到图片文件：{image_name}")
        if info.file_size > 30 * 1024 * 1024:
            raise HTTPException(400, f"图片超过 30 MB：{image_name}")
        blob = zf.read(info)
        digest, quality, note = image_quality(blob)
        parsed.append((row, image_name, blob, digest, quality, note))
    with connect() as db:
        existing = {r[0] for r in db.execute("SELECT id FROM records WHERE id IN (%s)" % ",".join("?" * len(seen)), tuple(seen))} if seen else set()
        if existing:
            raise HTTPException(409, "以下 id 已存在：" + ", ".join(sorted(existing)[:10]))
        batch_id = str(uuid4())
        batch_name = Path(filename).stem
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id, batch_name, now(), filename, "imported"))
        hashes: set[str] = set()
        digest_slots = ",".join("?" * len(parsed))
        known_hashes = {r[0] for r in db.execute(
            f"SELECT image_sha256 FROM records WHERE image_sha256 IN ({digest_slots})",
            tuple(item[3] for item in parsed),
        ) if r[0]} if parsed else set()
        for row, image_name, blob, digest, quality, note in parsed:
            record_id = row["id"].strip()
            stored_file = f"{batch_id}_{record_id}_{image_name}"
            (IMAGE_DIR / stored_file).write_bytes(blob)
            if digest in hashes or digest in known_hashes:
                quality, note = "review", "工作区内存在完全相同的图片文件，请确认是否重复。"
            hashes.add(digest)
            db.execute("""INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,
                knowledge_point,description,image_sha256,status,quality,quality_note,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (record_id, batch_id, image_name, stored_file, *(row[k].strip() for k in CSV_FIELDS[2:]),
                 digest, "pending", quality, note, now(), now()))
            db.execute("INSERT INTO provenance(record_id) VALUES(?)", (record_id,))
            db.execute("INSERT OR IGNORE INTO image_hashes(sha256,record_id,first_batch_id,created_at) VALUES(?,?,?,?)",(digest,record_id,batch_id,now()))
            log_event(db, record_id, "imported", f"来自 {filename}")
    return {"id": batch_id, "name": batch_name, "records": len(parsed), "status": "imported"}


@app.get("/api/records")
def list_records(batch_id: str = "", status: str = "", discipline: str = "", quality: str = "", q: str = "", limit: int = 200, offset: int = 0):
    limit = min(max(limit, 1), 500)
    clauses, args = [], []
    for col, val in (("batch_id", batch_id), ("status", status), ("discipline", discipline), ("quality", quality)):
        if val:
            clauses.append(f"r.{col}=?"); args.append(val)
    if q:
        clauses.append("(r.id LIKE ? OR r.knowledge_point LIKE ? OR r.description LIKE ? OR r.file LIKE ?)")
        args.extend([f"%{q}%"] * 4)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with connect() as db:
        total = db.execute("SELECT COUNT(*) FROM records r" + where, args).fetchone()[0]
        rows = db.execute("SELECT r.*,p.source_url,p.source_name,p.license,p.attribution,p.usage_scope,p.verified AS license_verified FROM records r LEFT JOIN provenance p ON p.record_id=r.id" + where + " ORDER BY r.created_at DESC,r.id LIMIT ? OFFSET ?", [*args, limit, offset]).fetchall()
    return {"items": [row_dict(r) for r in rows], "total": total}


@app.get("/api/records/{record_id}")
def record_detail(record_id: str):
    with connect() as db:
        row = get_record(db, record_id)
        events = db.execute("SELECT action,detail,created_at FROM events WHERE record_id=? ORDER BY id DESC LIMIT 30", (record_id,)).fetchall()
    return {**row_dict(row), "events": [row_dict(r) for r in events]}


@app.get("/api/images/{record_id}")
def get_image(record_id: str):
    with connect() as db:
        row = db.execute("SELECT stored_file,file FROM records WHERE id=?", (record_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "未找到图片")
    path = IMAGE_DIR / row["stored_file"]
    if not path.is_file():
        raise HTTPException(404, "图片文件缺失")
    return FileResponse(path, filename=row["file"])


@app.patch("/api/records/{record_id}")
def edit_record(record_id: str, payload: RecordEdit):
    with connect() as db:
        get_record(db, record_id)
        db.execute("UPDATE records SET discipline=?,subfield=?,image_type=?,knowledge_point=?,description=?,updated_at=? WHERE id=?",
                   (*payload.model_dump().values(), now(), record_id))
        log_event(db, record_id, "edited", "更新图文标注")
        return row_dict(get_record(db, record_id))


@app.post("/api/records/{record_id}/review")
def review_record(record_id: str, payload: ReviewInput):
    if payload.status == "approved" and (not payload.license.strip() or not payload.license_verified):
        raise HTTPException(422, "通过发布前需填写许可并确认已核验；内部样例可以先填写“内部测试样例许可待核”。")
    if payload.status == "approved" and not (payload.source_name.strip() or payload.source_url.strip()):
        raise HTTPException(422, "通过发布前请填写来源名称或来源 URL")
    with connect() as db:
        current = get_record(db, record_id)
        if payload.status == "approved" and current["quality"] == "reject" and ("无法解码" in current["quality_note"] or "文件已损坏" in current["quality_note"]):
            raise HTTPException(422, "损坏或不可读取的图片不能通过审核")
        if payload.status == "approved" and current["quality"] != "pass" and not payload.quality_override_confirmed:
            raise HTTPException(422, "图片质量检查需人工确认；确认图片内容可辨后勾选人工覆盖")
        db.execute("""UPDATE provenance SET source_url=?,source_name=?,license=?,attribution=?,
          usage_scope=?,verified=? WHERE record_id=?""",
          (payload.source_url, payload.source_name, payload.license, payload.attribution,
           payload.usage_scope, int(payload.license_verified), record_id))
        db.execute("UPDATE records SET status=?,reviewer=?,review_note=?,updated_at=? WHERE id=?",
                   (payload.status, payload.reviewer, payload.note, now(), record_id))
        if payload.status == "approved" and current["quality"] != "pass" and payload.quality_override_confirmed:
            db.execute("UPDATE records SET quality='pass',quality_note=quality_note || '；经人工确认可用',updated_at=? WHERE id=?",
                       (now(), record_id))
        log_event(db, record_id, "reviewed", f"{payload.status}: {payload.note}")
        return row_dict(get_record(db, record_id))


def model_settings() -> tuple[str, str, str]:
    profile = _profile("vision")
    api_key, model = profile["api_key"], profile["model"]
    if not api_key or not model:
        raise HTTPException(503, "尚未配置视觉模型，请前往设置页填写视觉模型连接。")
    return _provider_base_url(profile["base_url"]), api_key, model


def generate_text(record: sqlite3.Row) -> dict[str, Any]:
    base, api_key, model = model_settings()
    path = IMAGE_DIR / record["stored_file"]
    with Image.open(path) as image:
        image.thumbnail((1600, 1600))
        out = io.BytesIO()
        image.convert("RGB").save(out, format="JPEG", quality=88)
    encoded = base64.b64encode(out.getvalue()).decode("ascii")
    mime = "image/jpeg"
    prompt = f"""你是大学学科视觉数据审核员。先审核图像是否清晰可读、是否与学科和知识点相关，再用中文给出一个知识点及解析。只返回严格 JSON 对象。
image_decision 只能取 pass、review 或 reject：pass 表示文字符号可读且内容相关；review 表示存在不确定性、局部模糊或证据不足；reject 表示图片明显无关、关键内容不可辨或有严重问题。quality_note 说明判断依据。
只解释图像能支持的一个具体主知识点。description 必须指出图中的位置、结构、符号、数值或关系作为证据，并解释它们如何体现该知识点；不要泛泛描述图片，不要猜测图外信息。若原知识点有误，以图像证据为准并修正。
现有学科：{record['discipline']} / {record['subfield']}
现有图像类型：{record['image_type']}
现有知识点：{record['knowledge_point']}
现有说明：{record['description']}
返回 JSON：{{"image_decision":"pass|review|reject","quality_note":"...","knowledge_point":"...","description":"..."}}"""
    body = json.dumps({"model": model, "temperature": 0.2, "response_format": {"type": "json_object"},
                       "messages": [{"role": "user", "content": [
                           {"type": "text", "text": prompt},
                           {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
                       ]}]}, ensure_ascii=False).encode()
    request = Request(base + "/chat/completions", data=body,
                      headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, method="POST")
    try:
        with _open_provider(request, timeout=90) as response:
            result = json.loads(response.read())
        content = result["choices"][0]["message"]["content"]
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.I)
        parsed = json.loads(text)
        if not parsed.get("knowledge_point") or not parsed.get("description"):
            raise ValueError("模型返回缺少字段")
        decision = parsed.get("image_decision", "review")
        if decision not in {"pass", "review", "reject"}:
            decision = "review"
        usage = result.get("usage") or {}
        return {
            "knowledge_point": str(parsed["knowledge_point"]).strip(),
            "description": str(parsed["description"]).strip(),
            "image_decision": decision,
            "quality_note": str(parsed.get("quality_note", "模型未提供质量说明"))[:2000],
            "input_tokens": int(usage.get("prompt_tokens", 0) or 0),
            "output_tokens": int(usage.get("completion_tokens", 0) or 0),
        }
    except HTTPError as exc:
        raise HTTPException(502, f"视觉模型请求失败（HTTP {exc.code}）")
    except OSError as exc:
        raise _provider_connection_error("视觉模型请求", exc) from exc
    except (KeyError, IndexError, TypeError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(502, f"模型未返回有效 JSON 标注：{exc}")


@app.post("/api/records/{record_id}/generate")
def generate_record(record_id: str):
    with connect() as db:
        row = get_record(db, record_id)
        result = generate_text(row)
        db.execute("UPDATE records SET knowledge_point=?,description=?,quality=?,quality_note=?,status='pending',updated_at=? WHERE id=?",
                   (result["knowledge_point"], result["description"], result["image_decision"], result["quality_note"], now(), record_id))
        model = _profile("vision")["model"]
        db.execute("INSERT INTO model_usage(record_id,model,input_tokens,output_tokens,status,created_at) VALUES(?,?,?,?,?,?)",
                   (record_id, model, result["input_tokens"], result["output_tokens"], "succeeded", now()))
        log_event(db, record_id, "model_generated", model)
        return {**result, "status": "pending"}


def _event(batch_id: str, source_id: str | None, stage: str, status: str, detail: str = ""):
    detail = _redact_secrets(detail)
    with connect() as db:
        db.execute("INSERT INTO batch_events(batch_id,source_id,stage,status,detail,created_at) VALUES(?,?,?,?,?,?)",
                   (batch_id, source_id, stage, status, detail[:2000], now()))
        if source_id:
            progress = {"adapter": 5, "validation": 20, "collect": 60, "vision": 85, "complete": 100}.get(stage, 0)
            db.execute("UPDATE batch_sources SET stage=?,status=?,error=?,progress=MAX(progress,?),updated_at=? WHERE batch_id=? AND source_id=?",
                       (stage, status, detail[:2000] if status == "failed" else "", progress, now(), batch_id, source_id))
        db.commit()


def _safe_public_host(url: str, allowed_hosts: set[str], extra_hosts: set[str] | None = None) -> str:
    """校验主机属于来源域（含子域/CDN）且解析到公网；授权状态不再作为拦截条件。"""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("只允许 HTTP(S) 公共网页")
    host = parsed.hostname.lower().rstrip(".")
    if not _host_allowed(url, allowed_hosts, extra_hosts):
        raise ValueError("链接跳转至所选来源域名之外，已阻止")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
    except OSError as exc:
        raise ValueError(f"无法解析来源主机：{exc}") from exc
    import ipaddress
    if not _collector_options()["allow_private_hosts"] and (not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses)):
        raise ValueError("来源解析到非公网地址，已阻止访问")
    return host


class _Links(__import__("html.parser", fromlist=["HTMLParser"]).HTMLParser):
    def __init__(self):
        super().__init__(); self.images: list[str] = []; self.links: list[str] = []; self.meta_images: list[str] = []

    def _srcset(self, value: str) -> None:
        for item in value.split(","):
            candidate = item.strip().split(" ")[0]
            if candidate:
                self.images.append(candidate)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "img":
            for key in ("src", "data-src", "data-original", "data-lazy-src"):
                if values.get(key): self.images.append(values[key])
            if values.get("srcset"): self._srcset(values["srcset"])
        elif tag == "source":
            if values.get("srcset"): self._srcset(values["srcset"])
            if values.get("src"): self.images.append(values["src"])
        elif tag == "meta":
            label = (values.get("property") or values.get("name") or "").lower()
            if label in {"og:image", "og:image:url", "twitter:image", "twitter:image:src"} and values.get("content"):
                self.meta_images.append(values["content"])
        elif tag == "a" and values.get("href"):
            self.links.append(values["href"])


def _bounded_fetch(url: str, hosts: set[str], limit: int = 3_000_000, extra_hosts: set[str] | None = None,
                   credentials: dict[str, Any] | None = None, policy: str | None = None) -> tuple[bytes, str, str]:
    policy = policy or _collector_policy()
    current = url
    for attempt in range(4):
        _safe_public_host(current, hosts, extra_hosts)
        headers = {
            "User-Agent": "VisualKnowledgeCollector/0.1 (public educational dataset; contact: local operator)",
            "Accept": "text/html,application/json,application/xml,image/*,application/pdf;q=0.8,*/*;q=0.2",
        }
        if credentials:
            for key, value in (credentials.get("headers") or {}).items():
                if isinstance(key, str) and isinstance(value, str) and key.lower() not in {"host", "content-length"}:
                    headers[key] = value
            if credentials.get("cookies"):
                headers["Cookie"] = str(credentials["cookies"])
        request = Request(current, headers=headers)
        try:
            class NoRedirect(__import__("urllib.request", fromlist=["HTTPRedirectHandler"]).HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl): return None
            response = __import__("urllib.request", fromlist=["build_opener"]).build_opener(NoRedirect()).open(request, timeout=15)
        except HTTPError as exc:
            if exc.code in {301,302,303,307,308}:
                location=exc.headers.get("Location")
                if not location: raise ValueError("来源返回无效重定向") from exc
                current=urljoin(current,location)
                _safe_public_host(current,hosts,extra_hosts)
                continue
            if exc.code == 429 and attempt == 0:
                time.sleep(1.5)
                continue
            if exc.code in {401, 403, 429}:
                if policy == "strict":
                    raise ValueError(f"来源要求授权或限流（HTTP {exc.code}），已停止") from exc
                raise ValueError(f"来源拒绝访问（HTTP {exc.code}）；未提供有效凭据，记录为硬失败") from exc
            raise
        with response:
            final = response.geturl()
            _safe_public_host(final, hosts, extra_hosts)
            content_type = response.headers.get_content_type()
            payload = response.read(limit + 1)
            if len(payload) > limit: raise ValueError("来源响应超过 3 MB 上限")
            return payload, content_type, final
    raise ValueError("来源重定向过多")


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


def _run_codex(prompt: str, model: str, *, schema: dict[str, Any]) -> dict[str, Any]:
    profile = _profile("agent")
    if not profile["api_key"]:
        raise ValueError("Agent 模型未配置 API Key")
    codex = __import__("shutil").which("codex")
    if not codex: raise ValueError("未找到 Codex CLI，请安装 codex 并重启后端")
    base_url = _provider_base_url(profile["base_url"])
    with tempfile.TemporaryDirectory(prefix="source-agent-") as folder:
        codex_home = Path(folder) / "codex-home"
        codex_home.mkdir(mode=0o700)
        schema_path, answer_path = Path(folder)/"schema.json", Path(folder)/"answer.json"
        schema_path.write_text(json.dumps(schema))
        command = [codex,"exec","--ignore-user-config","--ignore-rules","--skip-git-repo-check","--ephemeral","--sandbox","read-only","--output-schema",str(schema_path),"--output-last-message",str(answer_path),"--model",model,"-c",'model_provider="source_factory"',"-c",'model_providers.source_factory.name="OpenAI compatible"',"-c",'model_providers.source_factory.wire_api="responses"',"-c",'model_providers.source_factory.requires_openai_auth=false',"-c",'model_providers.source_factory.supports_websockets=false',"-c",'model_providers.source_factory.base_url='+json.dumps(base_url),"-c",'model_providers.source_factory.env_key="SOURCE_AGENT_API_KEY"',"-"]
        inherited = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR") if key in os.environ}
        env = {**inherited,"SOURCE_AGENT_API_KEY":profile["api_key"],"CODEX_HOME":str(codex_home)}
        result = subprocess.run(command,input=prompt,text=True,capture_output=True,timeout=180,env=env,cwd=folder)
        if result.returncode: raise ValueError("Codex 来源 Agent 失败：" + result.stderr[-1000:])
        return json.loads(answer_path.read_text())


def _json_path(document: Any, path: str) -> Any:
    """极简路径求值：支持 a.b[0].c 与空路径，不引入额外依赖。"""
    if not path or path == ".":
        return document
    parts: list[Any] = []
    token = ""
    index = 0
    while index < len(path):
        char = path[index]
        if char == ".":
            if token:
                parts.append(token); token = ""
        elif char == "[":
            if token:
                parts.append(token); token = ""
            end = path.find("]", index)
            if end == -1:
                raise ValueError(f"无效的 JSON 路径：{path}")
            parts.append(int(path[index + 1:end]))
            index = end
        else:
            token += char
        index += 1
    if token:
        parts.append(token)
    current = document
    for part in parts:
        if isinstance(part, int):
            if not isinstance(current, list) or part >= len(current):
                return None
            current = current[part]
        elif isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and str(part).isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
        if current is None:
            return None
    return current


def _collect_json_images(document: Any, base_url: str, adapter: dict[str, Any], fetch_json,
                         hosts: set[str], extra_hosts: set[str], limit: int, max_pages: int) -> list[str]:
    items_path = adapter.get("items_path") or ""
    image_field = adapter.get("image_field") or ""
    next_path = adapter.get("next_path") or ""
    found: list[str] = []
    data = document
    page = 0
    while data is not None and page < max_pages:
        items = _json_path(data, items_path)
        if isinstance(items, dict):
            items = [items]
        if isinstance(items, list):
            for item in items:
                value = _json_path(item, image_field) if image_field else (item if isinstance(item, str) else None)
                if not isinstance(value, str) or not value.strip():
                    continue
                absolute = urljoin(base_url, value.strip())
                if Path(urlparse(absolute).path).suffix.lower() not in ALLOWED_IMAGES:
                    continue
                if not _host_allowed(absolute, hosts, extra_hosts):
                    continue
                found.append(absolute)
                if len(found) >= limit:
                    break
        page += 1
        if len(found) >= limit:
            break
        token = _json_path(data, next_path) if next_path else None
        if not isinstance(token, str) or not token.strip():
            break
        target = urljoin(base_url, token.strip())
        if not _host_allowed(target, hosts, extra_hosts):
            break
        try:
            data = fetch_json(target)
        except Exception:
            break
    return list(dict.fromkeys(found))


def _collect_sitemap(page: bytes, base_url: str, hosts: set[str], extra_hosts: set[str] | None = None, limit: int = 200) -> list[str]:
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(page)
    except ET.ParseError as exc:
        raise ValueError(f"sitemap 无法解析：{exc}") from exc
    found: list[str] = []
    for element in root.iter():
        tag = element.tag.split("}")[-1].lower()
        if tag not in {"loc", "content"}:
            continue
        value = (element.text or "").strip()
        if not value:
            continue
        absolute = urljoin(base_url, value)
        if Path(urlparse(absolute).path).suffix.lower() not in ALLOWED_IMAGES:
            continue
        if not _host_allowed(absolute, hosts, extra_hosts):
            continue
        found.append(absolute)
        if len(found) >= limit:
            break
    return list(dict.fromkeys(found))


def _collect_html_images(page: bytes, base_url: str, hosts: set[str], extra_hosts: set[str] | None = None, limit: int = 60) -> list[str]:
    parser = _Links()
    parser.feed(page.decode("utf-8", errors="replace"))
    candidates: list[str] = []
    for item in (parser.images + parser.meta_images + parser.links)[:400]:
        absolute = urljoin(base_url, item)
        if Path(urlparse(absolute).path).suffix.lower() not in ALLOWED_IMAGES:
            continue
        if not _host_allowed(absolute, hosts, extra_hosts):
            continue
        candidates.append(absolute)
        if len(candidates) >= limit:
            break
    return list(dict.fromkeys(candidates))


def _source_task(batch_id: str, source_id: str, max_per_source: int):
    try:
        options = _collector_options()
        policy = options["policy"]
        with connect() as db:
            source = db.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        if not source: raise ValueError("来源已不存在")
        url = (source["url"] or "").strip()
        acquisition = source["acquisition"] or ""
        extra_hosts = {item.strip().lower() for item in (source["extra_hosts"] or "").split(",") if item.strip()}
        access_policy = (source["access_policy"] or "auto").strip().lower()
        if not url or not urlparse(url).hostname: raise ValueError("来源没有可访问的网址，需人工接入")
        if access_policy == "manual":
            raise ValueError("该来源已标记为仅人工接入；把采集策略改为 auto 或 credentials 后可自动尝试")
        hints = [term for term in ("申请", "采购", "商务", "登录", "授权", "洽谈") if term in acquisition.lower()]
        if hints and policy == "strict":
            raise ValueError("该来源需要申请、采购或授权，已标记为待人工接入")
        host = urlparse(url).hostname.lower().rstrip(".")
        credentials = _source_credentials(source_id)
        detail = "主 Agent 分派单来源适配子任务"
        if hints:
            detail = f"获取方式提示：{acquisition}；按开放策略继续尝试采集。" + detail
        _event(batch_id, source_id, "adapter", "running", detail)
        prompt = (
            f"为来源制作图片采集适配策略。只返回 JSON，不生成或执行代码。"
            f"来源：{source['name']}；入口：{url}；获取提示：{acquisition or '无'}；学科：{source['disciplines']}；图像类型：{source['image_types']}。"
            f"优先选 html_images；入口是公开 JSON/API 列表时选 json_list，并在 items_path 给出条目数组路径、image_field 给出图片 URL 字段、next_path 给出翻页字段；"
            f"入口是 sitemap.xml 或 XML 索引时选 sitemap；确知是 JSON/API 但无法确定字段时选 api_images。"
            f"只有当目标必须交互登录、验证码或付费且没有提供会话凭据时，才选 manual，并在 notes 写明具体硬门槛类型。"
            f"不得因为许可或授权状态选择 manual；许可核验在导出阶段处理。"
            f"entry_url 必须保持在这个来源同域或同站子域：{host}；跨域图片主机写入 media_hosts。"
            f"不适用的路径字段填空字符串，没有额外图片主机时 media_hosts 填空数组。"
        )
        model = _profile("agent")["sub_agent_model"]
        answer = _run_codex(prompt, model, schema=ADAPTER_SCHEMA)
        adapter = answer["adapter"]
        kind = adapter["kind"]
        if kind not in ADAPTER_KINDS: raise ValueError("适配器类型未通过校验")
        entry = (adapter.get("entry_url") or url).strip()
        if not _host_allowed(entry, {host}, extra_hosts): raise ValueError("适配器入口超出来源域名")
        media_hosts = {item.strip().lower() for item in (adapter.get("media_hosts") or []) if isinstance(item, str) and item.strip()}
        media_hosts = {item for item in media_hosts if _host_allowed(item, {host}, extra_hosts)}
        media_scope = {host} | extra_hosts | media_hosts
        with connect() as db:
            db.execute("UPDATE batch_sources SET adapter_json=?,progress=20,updated_at=? WHERE batch_id=? AND source_id=?", (json.dumps({**adapter,"version":2,"agent_summary":answer["summary"]},ensure_ascii=False),now(),batch_id,source_id)); db.commit()
        if kind == "manual":
            raise ValueError(f"该来源需人工或凭据接入：{adapter.get('notes') or '模型未能给出自动适配方案'}")
        _event(batch_id, source_id, "validation", "running", "正在执行同域小样本验证")
        page, content_type, final_url = _bounded_fetch(entry, {host}, extra_hosts=extra_hosts, credentials=credentials, policy=policy)

        def fetch_document(target: str) -> tuple[bytes, str, str]:
            return _bounded_fetch(target, {host}, extra_hosts=extra_hosts, credentials=credentials, policy=policy)

        def fetch_json(target: str) -> Any:
            blob, _, _ = fetch_document(target)
            return json.loads(blob.decode("utf-8", errors="replace") or "null")

        window = min(max_per_source, 60)
        if kind == "json_list" or content_type in {"application/json", "application/ld+json", "text/json"}:
            if kind != "json_list":
                raise ValueError("该来源返回 JSON，但模型未给出 json_list 字段映射；需人工适配")
            document = json.loads(page.decode("utf-8", errors="replace") or "null")
            candidates = _collect_json_images(document, final_url, adapter, fetch_json, media_scope, extra_hosts, window, options["max_pages"])
        elif kind == "sitemap" or content_type in {"application/xml", "text/xml", "application/rss+xml", "application/atom+xml"}:
            candidates = _collect_sitemap(page, final_url, media_scope, extra_hosts)[:window]
        elif content_type in {"text/html", "application/xhtml+xml"}:
            candidates = _collect_html_images(page, final_url, media_scope, extra_hosts)[:window]
        else:
            _event(batch_id, source_id, "collect", "partial", f"来源内容类型暂不支持自动抽取：{content_type}；已记录，可人工适配")
            return
        if not candidates: raise ValueError("样本验证没有找到 JPEG/PNG 图片；当前需扩展专用适配器")
        _event(batch_id, source_id, "validation", "succeeded", f"发现 {len(candidates)} 个同域图片候选")
        accepted = 0
        denied = 0
        skipped = 0
        for index, image_url in enumerate(candidates):
            with connect() as db: batch_state=db.execute("SELECT status FROM batches WHERE id=?",(batch_id,)).fetchone()
            if not batch_state or batch_state[0]=="cancelled":
                _event(batch_id,source_id,"cancel","cancelled","批次已取消，停止当前来源采集")
                return
            with connect() as db: used=db.execute("SELECT COALESCE(SUM(collected_bytes),0) FROM batch_sources WHERE batch_id=?",(batch_id,)).fetchone()[0]
            if used >= 250*1024*1024:
                _event(batch_id,source_id,"collect","failed","批次图片总量已达到 250 MB 上限")
                break
            time.sleep(0.4)
            try:
                blob, mime, resolved = _bounded_fetch(image_url, media_scope, min(10*1024*1024,250*1024*1024-used),
                                                      extra_hosts=extra_hosts, credentials=credentials, policy=policy)
                if mime not in {"image/jpeg","image/png"}:
                    skipped += 1
                    continue
                digest, quality, note = image_quality(blob)
                if quality == "reject":
                    skipped += 1
                    continue
                filename = Path(urlparse(resolved).path).name or f"source-{index+1}.jpg"
                ext = Path(filename).suffix.lower()
                if ext not in ALLOWED_IMAGES: ext = ".jpg" if mime == "image/jpeg" else ".png"
                filename = re.sub(r"[^\w.-]", "_", filename)[:100] or f"image-{index+1}{ext}"
                record_id = hashlib.sha256(f"{batch_id}:{source_id}:{resolved}".encode()).hexdigest()[:32]
                stored = f"{batch_id}_{record_id}_{filename}"
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    prior = db.execute("SELECT record_id FROM image_hashes WHERE sha256=?", (digest,)).fetchone()
                    if prior:
                        db.execute("INSERT INTO image_observations(sha256,batch_id,source_id,image_url,outcome,first_record_id,created_at) VALUES(?,?,?,?,?,?,?)",
                                   (digest,batch_id,source_id,resolved,"duplicate",prior["record_id"],now()))
                        db.execute("UPDATE batch_sources SET duplicate_count=duplicate_count+1 WHERE batch_id=? AND source_id=?",(batch_id,source_id))
                        db.commit()
                        continue
                    (IMAGE_DIR/stored).write_bytes(blob)
                    discipline = (source["disciplines"].split(",")[0].split("、")[0] or "待分类")[:100]
                    db.execute("INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,knowledge_point,description,image_sha256,status,quality,quality_note,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (record_id,batch_id,filename,stored,discipline,"待分类",source["image_types"][:100] or "待识别","待生成","由公开来源采集，知识点待模型生成与人工审核。",digest,"pending",quality,note,now(),now()))
                    db.execute("INSERT INTO provenance(record_id,source_url,source_name,source_id,license,usage_scope,verified) VALUES(?,?,?,?,?,?,0)",(record_id,resolved,source["name"],source_id,source["license"],"internal_research"))
                    db.execute("INSERT INTO image_hashes(sha256,record_id,first_batch_id,first_source_id,first_source_url,created_at) VALUES(?,?,?,?,?,?)",(digest,record_id,batch_id,source_id,resolved,now()))
                    db.execute("INSERT INTO image_observations(sha256,batch_id,source_id,image_url,outcome,record_id,created_at) VALUES(?,?,?,?,?,?,?)",(digest,batch_id,source_id,resolved,"collected",record_id,now()))
                    db.execute("UPDATE batch_sources SET collected_bytes=collected_bytes+?,collected_count=collected_count+1 WHERE batch_id=? AND source_id=?",(len(blob),batch_id,source_id))
                    log_event(db,record_id,"collected",f"适配器版本 2；来源 {source['name']}")
                    db.commit()
                    accepted += 1
            except Exception as exc:
                message = str(exc)
                if "HTTP 401" in message or "HTTP 403" in message:
                    denied += 1
                    if policy == "strict":
                        raise ValueError("来源拒绝访问；停止采集，不尝试绕过访问控制") from exc
                    continue
                skipped += 1
                continue
        with connect() as db:
            duplicate_total = db.execute("SELECT duplicate_count FROM batch_sources WHERE batch_id=? AND source_id=?",(batch_id,source_id)).fetchone()[0]
        if accepted == 0 and duplicate_total == 0:
            raise ValueError(f"小样本未通过图片格式与质量检查（下载失败 {skipped}，拒绝访问 {denied}）")
        _event(batch_id,source_id,"collect","succeeded",f"新增 {accepted} 张，重复跳过 {duplicate_total} 张，跳过 {skipped} 张，拒绝访问 {denied} 张；许可核验状态保留为待审核")
        # AI suggestions are generated after collection only when the vision profile is configured.
        if _public_profile("vision")["configured"]:
            with connect() as db: record_rows=db.execute("SELECT * FROM records WHERE batch_id=? AND id IN (SELECT record_id FROM provenance WHERE source_name=?) AND knowledge_point='待生成'",(batch_id,source["name"])).fetchall()
            for record in record_rows:
                try:
                    result=generate_text(record)
                    with connect() as db:
                        db.execute("UPDATE records SET knowledge_point=?,description=?,quality=?,quality_note=?,updated_at=? WHERE id=?",(result["knowledge_point"],result["description"],result["image_decision"],result["quality_note"],now(),record["id"]))
                        db.execute("INSERT INTO model_usage(record_id,model,input_tokens,output_tokens,status,created_at) VALUES(?,?,?,?,?,?)",(record["id"],_profile("vision")["model"],result["input_tokens"],result["output_tokens"],"succeeded",now())); db.commit()
                except Exception as exc: _event(batch_id,source_id,"vision","failed",f"记录 {record['id']} 的视觉处理失败：{exc}")
        _event(batch_id,source_id,"complete","succeeded",f"子 Agent 完成：{answer['summary']}")
        with connect() as db: db.execute("UPDATE batch_sources SET progress=100,updated_at=? WHERE batch_id=? AND source_id=?",(now(),batch_id,source_id)); db.commit()
    except Exception as exc:
        _event(batch_id,source_id,"failed","failed",str(exc))
    finally:
        with connect() as db:
            pending=db.execute("SELECT COUNT(*) FROM batch_sources WHERE batch_id=? AND status IN ('queued','running')",(batch_id,)).fetchone()[0]
            failures=db.execute("SELECT COUNT(*) FROM batch_sources WHERE batch_id=? AND status='failed'",(batch_id,)).fetchone()[0]
            db.execute("UPDATE batches SET status=CASE WHEN status='cancelled' THEN status ELSE ? END WHERE id=?",("running" if pending else ("completed_with_errors" if failures else "completed"),batch_id)); db.commit()


@app.post("/api/batches/from-sources")
def create_source_batch(payload: SourceBatchInput):
    if not _public_profile("agent")["configured"]:
        raise HTTPException(503,"请先在设置页配置主 Agent 和子 Agent 模型")
    with connect() as db:
        ids=sorted(set(payload.source_ids))
        placeholders=",".join("?" for _ in ids)
        sources=db.execute(f"SELECT id,name FROM sources WHERE deleted_at='' AND id IN ({placeholders})",ids).fetchall()
        if len(sources)!=len(ids): raise HTTPException(422,"所选来源中包含已删除或未知条目")
        batch_id=str(uuid4()); name=payload.name.strip() or f"采集批次 {datetime.now().strftime('%Y%m%d-%H%M%S')}"
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",(batch_id,name,now(),"、".join(s["name"] for s in sources),"queued"))
        for source_id in ids: db.execute("INSERT INTO batch_sources(id,batch_id,source_id,updated_at) VALUES(?,?,?,?)",(str(uuid4()),batch_id,source_id,now()))
        db.commit()
    threading.Thread(target=_dispatch_batch,args=(batch_id,payload.max_per_source),daemon=True).start()
    return {"id":batch_id,"name":name,"status":"queued","sources":len(ids)}


def _dispatch_batch(batch_id: str,max_per_source: int):
    _event(batch_id,None,"dispatch","running","主 Agent 开始调度所选来源")
    with connect() as db:
        rows=db.execute("SELECT bs.source_id,s.name,s.url,s.acquisition FROM batch_sources bs JOIN sources s ON s.id=bs.source_id WHERE bs.batch_id=? ORDER BY s.name",(batch_id,)).fetchall()
    with connect() as db: db.execute("UPDATE batches SET status='running' WHERE id=?",(batch_id,)); db.commit()
    try:
        plan = _run_codex(
            "你是本批次主 Agent。只能调度用户已选择的来源，不得新增来源。"
            "按公开可访问、低风险、适配成本低的顺序安排子 Agent。"
            "source_order 仅填写以下列表中的 source_id，每个 ID 只填一次。\n"
            + json.dumps([dict(r) for r in rows], ensure_ascii=False),
            _profile("agent")["main_agent_model"], schema=DISPATCH_SCHEMA,
        )
        order=plan.get("source_order",[]); allowed={r["source_id"] for r in rows}
        if isinstance(order,list) and set(order).issubset(allowed):
            by_id = {r["source_id"]: r for r in rows}
            rows = [by_id[sid] for sid in dict.fromkeys([*order, *by_id])]
        _event(batch_id,None,"dispatch","succeeded",plan.get("summary","主 Agent 已安排来源子任务"))
    except Exception as exc:
        detail=f"主 Agent 调度失败：{exc}"
        _event(batch_id,None,"dispatch","failed",detail)
        with connect() as db:
            db.execute("UPDATE batch_sources SET status='failed',stage='dispatch',error=?,updated_at=? WHERE batch_id=? AND status='queued'",(detail[:2000],now(),batch_id))
            db.execute("UPDATE batches SET status='completed_with_errors' WHERE id=?",(batch_id,)); db.commit()
        return
    for row in rows:
        with connect() as db: current=db.execute("SELECT status FROM batches WHERE id=?",(batch_id,)).fetchone()
        if not current or current[0]=="cancelled": break
        _source_task(batch_id,row["source_id"],max_per_source)


@app.post("/api/batches/{batch_id}/cancel")
def cancel_batch(batch_id: str):
    with connect() as db:
        row=db.execute("SELECT id FROM batches WHERE id=?",(batch_id,)).fetchone()
        if not row: raise HTTPException(404,"未找到该批次")
        db.execute("UPDATE batches SET status='cancelled' WHERE id=?",(batch_id,))
        db.execute("UPDATE batch_sources SET status='cancelled',stage='cancelled',updated_at=? WHERE batch_id=? AND status='queued'",(now(),batch_id)); db.commit()
    _event(batch_id,None,"cancel","cancelled","用户取消批次；当前来源请求结束后停止后续调度")
    return {"ok":True,"status":"cancelled"}


@app.get("/api/batches/{batch_id}/sources")
def batch_source_status(batch_id: str):
    with connect() as db:
        rows=db.execute("SELECT bs.*,s.name,s.url,s.license FROM batch_sources bs JOIN sources s ON s.id=bs.source_id WHERE bs.batch_id=? ORDER BY s.name",(batch_id,)).fetchall()
        events=db.execute("SELECT * FROM batch_events WHERE batch_id=? ORDER BY id DESC LIMIT 200",(batch_id,)).fetchall()
    return {"sources":[row_dict(row) for row in rows],"events":[row_dict(row) for row in events]}


@app.post("/api/batches/{batch_id}/sources/{source_id}/retry")
def retry_source(batch_id: str,source_id: str):
    with connect() as db:
        row=db.execute("SELECT status FROM batch_sources WHERE batch_id=? AND source_id=?",(batch_id,source_id)).fetchone()
        if not row: raise HTTPException(404,"未找到该批次来源")
        if row["status"]!="failed": raise HTTPException(409,"只有失败的来源任务可以重试")
        if not db.execute("SELECT 1 FROM sources WHERE id=? AND deleted_at=''", (source_id,)).fetchone():
            raise HTTPException(409,"该来源已从目录删除，无法重试")
        db.execute("UPDATE batch_sources SET status='queued',stage='queued',error='',attempts=attempts+1,updated_at=? WHERE batch_id=? AND source_id=?",(now(),batch_id,source_id)); db.execute("UPDATE batches SET status='running' WHERE id=?",(batch_id,)); db.commit()
    threading.Thread(target=_source_task,args=(batch_id,source_id,20),daemon=True).start()
    return {"ok":True,"status":"queued"}


@app.get("/api/export/{batch_id}")
def export_batch(batch_id: str):
    with connect() as db:
        batch = db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise HTTPException(404, "未找到批次")
        rows = db.execute("""SELECT r.* FROM records r JOIN provenance p ON p.record_id=r.id
          WHERE r.batch_id=? AND r.status='approved' AND r.quality='pass' AND p.verified=1
          AND p.license!='' AND p.usage_scope='internal_research'
          ORDER BY r.id""", (batch_id,)).fetchall()
    if not rows:
        raise HTTPException(409, "没有已通过审核且许可已核验的记录可导出")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        csv_buf = io.StringIO(newline="")
        writer = csv.DictWriter(csv_buf, fieldnames=CSV_FIELDS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row[key] for key in CSV_FIELDS})
            path = IMAGE_DIR / row["stored_file"]
            if not path.is_file():
                raise HTTPException(409, f"图片文件缺失：{row['file']}")
            zf.write(path, row["file"])
        zf.writestr("knowledge_points.csv", csv_buf.getvalue())
    out.seek(0)
    return StreamingResponse(out, media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="dataset-{batch_id[:8]}.zip"'})


@app.get("/api/batches/{batch_id}/events")
def batch_events(batch_id: str):
    with connect() as db:
        rows = db.execute("""SELECT e.*,r.file,r.knowledge_point FROM events e JOIN records r ON r.id=e.record_id
          WHERE r.batch_id=? ORDER BY e.id DESC LIMIT 100""", (batch_id,)).fetchall()
    return [row_dict(r) for r in rows]
