"""Search, candidate registration, and discovery batch creation."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Event
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from uuid import uuid4

from pydantic import BaseModel, Field

from .. import config as config_store
from .. import constants, workers
from .. import db as storage
from ..errors import BusinessError
from ..infrastructure import fetch, provider
from ..vision import service as vision

logger = logging.getLogger(__name__)
EMPTY_ROUNDS_TO_STOP = 3
LEDGER_ATTEMPT_LIMIT = 20
LEDGER_BLOCKED = "本批次未允许从来源台账取源"
WEEK = timedelta(days=7)
PRIORITY_SUBJECTS = ("农学", "建筑与工程", "基础医学", "生物学", "化学", "临床医学", "计算机科学", "诊断与检验医学", "能源与动力", "地理学", "数学", "机械工程", "音乐", "社会学", "心理学")
REGISTERED_GALLERY_SKIP_REASON = """
    CASE
        WHEN s.deleted_at!='' OR g.state='alias' THEN '该图库已停用或合并'
        WHEN s.access_policy!='auto' THEN '该图库需按台账中的接入策略采集'
        WHEN g.paused=1 THEN '该图库已暂停自动采集'
        WHEN EXISTS (SELECT 1 FROM provenance p WHERE p.source_id=g.source_id AND p.source_id!='')
          OR EXISTS (SELECT 1 FROM image_observations i WHERE i.source_id=g.source_id AND i.outcome='collected')
            THEN '该图库已有图片入库'
        WHEN EXISTS (SELECT 1 FROM batch_sources bs WHERE bs.source_id=g.source_id AND bs.status IN ('queued','running'))
            THEN '该图库已有采集任务'
        ELSE ''
    END
"""


def recover_legacy_jobs(db: storage.Transaction) -> None:
    _backfill(db)
    db.execute("""UPDATE gallery_jobs SET state='queued' WHERE state='running' AND kind IN ('incremental','discovery')
        AND batch_id NOT IN (SELECT id FROM batches WHERE status='cancelled')""")
    db.execute("""UPDATE gallery_jobs SET state='failed',detail='服务重启中断了探索或验证，可在来源台账重试'
        WHERE state='running'""")
    db.execute("""UPDATE gallery_candidates SET state='failed',detail='服务重启中断了来源任务'
        WHERE state IN ('testing','collecting') AND batch_id IN (SELECT batch_id FROM gallery_jobs WHERE state='failed')""")
    db.execute("""UPDATE gallery_sources SET state='failed',detail='服务重启中断了样本验证'
        WHERE state='testing' AND source_id IN (SELECT source_id FROM gallery_candidates WHERE state='failed'
        UNION SELECT source_id FROM gallery_jobs WHERE state='failed' AND source_id IS NOT NULL)""")
    db.execute("""UPDATE batches SET status='completed_with_errors' WHERE id IN
        (SELECT batch_id FROM gallery_jobs WHERE state='failed') AND status!='cancelled'""")
    db.execute("""UPDATE batches SET status='queued' WHERE id IN (SELECT batch_id FROM gallery_jobs WHERE state='queued')
        AND status!='cancelled'""")
    db.execute("""UPDATE batch_sources SET status='queued',stage='queued',error='' WHERE
        (batch_id,source_id) IN (SELECT batch_id,source_id FROM gallery_jobs WHERE state='queued' AND kind!='discovery'
        UNION SELECT c.batch_id,c.source_id FROM gallery_candidates c JOIN gallery_jobs j ON j.batch_id=c.batch_id
        WHERE j.state='queued' AND c.state IN ('testing','collecting')) AND status!='cancelled'""")


def _backfill(db: storage.Transaction) -> None:
    if db.execute("SELECT 1 FROM app_settings WHERE key='discovery.backfilled'").fetchone():
        return
    rows = db.execute("""SELECT s.id,s.url FROM sources s WHERE EXISTS (
        SELECT 1 FROM batch_sources bs WHERE bs.source_id=s.id AND bs.status='succeeded') OR EXISTS (
        SELECT 1 FROM provenance p WHERE p.source_id=s.id) ORDER BY (s.deleted_at!=''),s.created_at,s.id""").fetchall()
    for row in rows:
        try:
            url = normalized_url(row["url"])
        except ValueError:
            continue
        if db.execute("SELECT 1 FROM gallery_aliases WHERE url=?", (url,)).fetchone():
            continue
        db.execute("INSERT INTO gallery_sources(source_id,canonical_url,state) VALUES(?,?,'legacy') ON CONFLICT DO NOTHING", (row["id"], url))
        db.execute("INSERT INTO gallery_aliases VALUES(?,?)", (url, row["id"]))
        _register_existing_images(db, row["id"])
    db.execute("INSERT INTO app_settings VALUES('discovery.backfilled','1')")


def register_legacy_source(source_id: str, url: str) -> None:
    try:
        canonical = normalized_url(url)
    except ValueError:
        return
    with storage.connect() as db:
        db.lock("gallery-catalog")
        if db.execute("SELECT 1 FROM gallery_aliases WHERE url=?", (canonical,)).fetchone():
            return
        db.execute("INSERT INTO gallery_sources(source_id,canonical_url,state) VALUES(?,?,'legacy') ON CONFLICT DO NOTHING", (source_id, canonical))
        db.execute("INSERT INTO gallery_aliases VALUES(?,?) ON CONFLICT DO NOTHING", (canonical, source_id))
        _register_existing_images(db, source_id)


def _register_existing_images(db: storage.Transaction, source_id: str) -> None:
    rows = db.execute("SELECT DISTINCT source_url FROM provenance WHERE source_id=?", (source_id,)).fetchall()
    for row in rows:
        try:
            key = url_key(row["source_url"])
        except ValueError:
            continue
        db.execute("INSERT INTO gallery_seen VALUES(?,?) ON CONFLICT DO NOTHING", (source_id, key))


def normalized_url(url: str, *, strip_tracking: bool = True) -> str:
    url = url.strip()
    if len(url) > 4000 or "\\" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise ValueError("无效的公开网址")
    parts = urlsplit(url)
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username is not None or parts.password is not None:
        raise ValueError("仅支持公开 HTTP(S) 网址")
    if parts.port not in {None, 443 if parts.scheme == "https" else 80}:
        raise ValueError("仅支持标准 HTTP(S) 端口")
    hostname = parts.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        if "." not in hostname or not re.fullmatch(r"[a-z0-9.-]+", hostname):
            raise ValueError("无效的公开域名") from None
    else:
        if not address.is_global:
            raise ValueError("来源解析到非公网地址，已阻止访问")
        if address.version == 6:
            hostname = f"[{hostname}]"
    query = parts.query
    if strip_tracking:
        query = urlencode([(key, value) for key, value in parse_qsl(query, keep_blank_values=True)
                           if not key.lower().startswith("utm_") and key.lower() not in {"gclid", "fbclid"}])
    return urlunsplit((parts.scheme, hostname, parts.path or "/", query, ""))


def url_key(url: str) -> str:
    return "url:" + normalized_url(url)


def _linked_url(base: str, path: str) -> str | None:
    try:
        return normalized_url(urljoin(base, path), strip_tracking=False) if path else None
    except (ValueError, UnicodeError):
        return None


def _host(url: str) -> str:
    return urlsplit(url).hostname or ""


def _agent_connection() -> tuple[str, str, str]:
    profile = config_store._profile("agent")
    if not profile["api_key"] or not profile["main_agent_model"]:
        raise BusinessError(503, "请在设置页配置主 Agent 模型")
    return config_store._provider_base_url(profile["base_url"]), profile["api_key"], profile["main_agent_model"]


def _connection_digest(connection: tuple[str, str, str]) -> str:
    return hashlib.sha256(json.dumps((*connection, config_store._agent_reasoning_effort())).encode()).hexdigest()


def config() -> dict:
    try:
        verified = config_store._stored_setting("discovery.search_verified") == _connection_digest(_agent_connection())
    except BusinessError:
        verified = False
    return {"search_verified": verified, "weekly_enabled": config_store._stored_setting("discovery.weekly_enabled") == "1",
            "subjects": list(constants.VISION_CATEGORIES),
            "categories": {name: list(subjects) for name, subjects in constants.VISION_SUBJECTS.items()},
            "interval_days": WEEK.days}


@dataclass(frozen=True)
class SearchResult:
    sources: dict[str, str]
    candidates: list[dict]


def search(prompt: str, *, connection: tuple[str, str, str] | None = None) -> SearchResult:
    base, key, model = connection or _agent_connection()
    effort = config_store._agent_reasoning_effort()
    body = {
        "model": model, "input": prompt, "tools": [{"type": "web_search"}],
        "tool_choice": "required", "max_output_tokens": 8000,
        "include": ["web_search_call.action.sources"], "store": False,
        "reasoning": {"effort": effort},
    }
    for attempt in range(2):
        try:
            result = provider._provider_request(base + "/responses", key, "Agent 网页搜索", body, timeout=120)
            break
        except BusinessError as exc:
            if isinstance(exc.__cause__, HTTPError) and exc.__cause__.code in {400, 422}:
                raise BusinessError(502, f"网页搜索请求被网关拒绝（HTTP {exc.__cause__.code}）。请检查主 Agent 是否同时支持 web_search 和 {effort} 思考强度。") from exc
            if attempt or not fetch.is_transient_error(exc.__cause__ or exc):
                raise
            time.sleep(1)
    output = result.get("output")
    if not isinstance(output, list):
        raise BusinessError(502, "模型网关未返回可识别的网页搜索结果")
    sources: dict[str, str] = {}
    text: list[str] = []
    completed = False

    def add(raw_url):
        if isinstance(raw_url, str):
            try:
                sources.setdefault(normalized_url(raw_url), normalized_url(raw_url, strip_tracking=False))
            except ValueError:
                pass

    for item in output:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "web_search_call" and item.get("status") == "completed":
            completed = True
            action = item.get("action")
            if isinstance(action, dict):
                for source in (action.get("sources") or []):
                    if isinstance(source, dict):
                        add(source.get("url"))
        if item.get("type") == "message":
            for part in (item.get("content") or []):
                if isinstance(part, dict) and part.get("type") == "output_text":
                    if isinstance(part.get("text"), str):
                        text.append(part["text"])
                    for annotation in (part.get("annotations") or []):
                        if isinstance(annotation, dict) and annotation.get("type") == "url_citation":
                            add(annotation.get("url"))
    if not completed:
        raise BusinessError(502, "当前模型网关没有执行网页搜索工具，请检查主 Agent 的 web_search 支持")
    candidates = []
    # Citation markers sometimes wrap a JSON response; decode a bounded structured object if present.
    response_text = "\n".join(text)
    for match in re.finditer(r'\{\s*"candidates"\s*:', response_text):
        try:
            parsed, _ = json.JSONDecoder().raw_decode(response_text[match.start():])
            if isinstance(parsed.get("candidates"), list):
                candidates = [item for item in parsed["candidates"] if isinstance(item, dict)]
                break
        except ValueError:
            continue
    if result.get("status") == "incomplete" and not candidates and connection is None:
        raise BusinessError(502, "网页搜索的模型输出未完成，请重试或降低思考强度")
    return SearchResult(sources, candidates)


def test_search():
    connection = _agent_connection()
    result = search("用网页搜索查找 NASA 或 Smithsonian 的一个公开教育图像集合，返回出处网址。", connection=connection)
    if not result.sources:
        raise BusinessError(502, "网页搜索已执行，但模型网关没有返回可用出处")
    with storage.connect() as db:
        db.execute("INSERT INTO app_settings VALUES('discovery.search_verified',?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                   (_connection_digest(connection),))
    return {"ok": True, "sources": len(result.sources), "search_verified": True}


class ScheduleInput(BaseModel):
    weekly_enabled: bool


def get_config():
    return config()


def save_config(payload: ScheduleInput):
    with storage.connect() as db:
        db.execute("INSERT INTO app_settings VALUES('discovery.weekly_enabled',?) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (str(int(payload.weekly_enabled)),))
    return config()


UNGROUPED_PROJECT_ID = "ungrouped"


def _require_project(db: storage.Transaction, project_id: str | None) -> str:
    project_id = project_id or UNGROUPED_PROJECT_ID
    if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
        raise BusinessError(422, "项目不存在")
    return project_id


class DiscoveryInput(BaseModel):
    name: str = Field(default="", max_length=150)
    discipline: str = Field(default="", max_length=100)
    topic: str = Field(default="", max_length=200)
    target_sources: int = Field(default=3, ge=1)
    target_images: int = Field(default=0, ge=0, le=1_000_000)
    project_id: str = Field(default=UNGROUPED_PROJECT_ID, min_length=1, max_length=80)
    prefer_ledger: bool = False


def _require_validation_models() -> None:
    if not config_store._public_profile("agent")["configured"]:
        raise BusinessError(503, "请在设置页配置主 Agent 和子 Agent 模型")
    if not shutil.which("codex"):
        raise BusinessError(503, "后端没有找到 Codex CLI，无法生成适配器")
    vision.model_settings()


def _new_batch(db: storage.Transaction, kind: str, name: str, source_name: str = "", target_images: int = 0,
               project_id: str = UNGROUPED_PROJECT_ID) -> str:
    batch_id = str(uuid4())
    project_id = _require_project(db, project_id)
    db.execute("INSERT INTO batches(id,name,created_at,source_name,status,target_images,project_id) VALUES(?,?,?,?,'queued',?,?)",
               (batch_id, name or f"{kind} {datetime.now().strftime('%Y%m%d-%H%M%S')}", storage.now(), source_name, target_images, project_id))
    return batch_id


def _add_task(db: storage.Transaction, batch_id: str, source_id: str) -> None:
    db.execute("INSERT INTO batch_sources(id,batch_id,source_id,updated_at) VALUES(?,?,?,?)",
               (str(uuid4()), batch_id, source_id, storage.now()))


def create_discovery(payload: DiscoveryInput):
    if payload.discipline and payload.discipline not in constants.VISION_CATEGORIES:
        raise BusinessError(422, "请选择数据集内的目标学科")
    if not config()["search_verified"]:
        raise BusinessError(409, "请先在设置页通过主 Agent 网页搜索检查")
    _require_validation_models()
    with storage.connect() as db:
        batch_id = _new_batch(db, "自主探索", payload.name.strip(), payload.discipline or "学科缺口优先",
                              payload.target_images, payload.project_id)
        db.execute("""INSERT INTO gallery_jobs(batch_id,kind,state,discipline,topic,target_sources,prefer_ledger)
            VALUES(?,'discovery','queued',?,?,?,?)""",
                   (batch_id, payload.discipline, payload.topic.strip(), payload.target_sources, int(payload.prefer_ledger)))
        workers.gallery(db, batch_id)
    return {"id": batch_id, "status": "queued"}


def _active_source(db: storage.Transaction, source_id: str) -> bool:
    return bool(db.execute("SELECT 1 FROM batch_sources WHERE source_id=? AND status IN ('queued','running') LIMIT 1",
                           (source_id,)).fetchone())


def check_manual_source(db: storage.Transaction, source_id: str) -> None:
    gallery = db.execute("SELECT state FROM gallery_sources WHERE source_id=?", (source_id,)).fetchone()
    if gallery and gallery["state"] not in {"legacy", "failed"}:
        raise BusinessError(409, "该图库已纳入来源台账，请从台账发起续采或重新验证")
    if gallery and _active_source(db, source_id):
        raise BusinessError(409, "该图库已有采集任务")


def continuable_gallery(db: storage.Transaction, source_id: str) -> str | None:
    """Gallery that can continue inside the current batch. A merged alias follows its owner."""
    seen: set[str] = set()
    current = source_id
    while current and current not in seen:
        seen.add(current)
        row = db.execute("SELECT state,adapter_version,canonical_url FROM gallery_sources WHERE source_id=?",
                         (current,)).fetchone()
        if not row:
            return None
        if row["state"] in {"ready", "validated"} and row["adapter_version"]:
            return current
        if row["state"] != "alias":
            return None
        owner = db.execute("SELECT source_id FROM gallery_aliases WHERE url=?", (row["canonical_url"],)).fetchone()
        if not owner or owner[0] == current:
            return None
        current = owner[0]
    return None


def _source_candidates(result: SearchResult, subject: str):
    found = set()
    for item in result.candidates:
        raw, evidence = item.get("url"), item.get("origin_url")
        if not isinstance(raw, str) or not isinstance(evidence, str):
            continue
        try:
            url, origin = normalized_url(raw), normalized_url(evidence)
        except ValueError:
            continue
        # An arbitrary model-generated URL needs independent evidence before it can be fetched.
        if url in result.sources and origin in result.sources and url not in found:
            name = item.get("name")
            found.add(url)
            yield result.sources[url], result.sources[origin], name.strip()[:150] if isinstance(name, str) else "", subject


def _claim_registered_candidate(db: storage.Transaction, batch_id: str, key: str, origin: str,
                                source_id: str, subject: str, topic: str, *, matched_canonical: bool = False) -> str | None:
    gallery = db.execute(f"""SELECT g.state,{REGISTERED_GALLERY_SKIP_REASON} AS skip_reason
        FROM gallery_sources g JOIN sources s ON s.id=g.source_id WHERE g.source_id=?""", (source_id,)).fetchone()
    reason = gallery["skip_reason"]
    if not reason and db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone():
        reason = "该图库在本批次已尝试采集"
    state = "duplicate"
    if not reason:
        reason = "复用来源台账记录，补做首采"
        state = "collecting" if gallery["state"] in {"validated", "ready"} else "testing"
        if state == "testing":
            db.execute("""UPDATE gallery_sources SET state='testing',validation_json='[]',
                subject=CASE WHEN subject='' THEN ? ELSE subject END,
                topic=CASE WHEN subject='' THEN ? ELSE topic END WHERE source_id=?""", (subject, topic, source_id))
        _add_task(db, batch_id, source_id)
        db.execute("UPDATE gallery_jobs SET round_had_candidate=1 WHERE batch_id=?", (batch_id,))
    if matched_canonical:
        reason = "规范入口与已登记图库一致。" + reason
    db.execute("""INSERT INTO gallery_candidates(batch_id,url,origin_url,source_id,state,detail) VALUES(?,?,?,?,?,?)
        ON CONFLICT(batch_id,url) DO UPDATE SET source_id=excluded.source_id,state=excluded.state,detail=excluded.detail""",
               (batch_id, key, origin, source_id, state, reason))
    return source_id if state != "duplicate" else None


def _block_ledger_candidate(db: storage.Transaction, batch_id: str, key: str, origin: str) -> tuple[None, bool]:
    db.execute("""INSERT INTO gallery_candidates(batch_id,url,origin_url,state,detail) VALUES(?,?,?,'duplicate',?)""",
               (batch_id, key, origin, LEDGER_BLOCKED))
    return None, True


def _claim_candidate(batch_id: str, url: str, origin: str, name: str, subject: str, topic: str = "",
                     *, allow_ledger: bool = False) -> tuple[str | None, bool]:
    from . import gallery
    key = normalized_url(url)
    with storage.connect() as db:
        db.lock("gallery-catalog")
        if db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()[0] == "cancelled":
            raise gallery.Interrupted()
        if db.execute("SELECT 1 FROM gallery_candidates WHERE batch_id=? AND url=?", (batch_id, key)).fetchone():
            return None, False
        known = db.execute("SELECT source_id FROM gallery_aliases WHERE url=?", (key,)).fetchone()
        if known:
            if not allow_ledger:
                return _block_ledger_candidate(db, batch_id, key, origin)
            return _claim_registered_candidate(db, batch_id, key, origin, known[0], subject, topic), True
        legacy = db.execute("SELECT id,access_policy FROM sources WHERE url IN (?,?) AND deleted_at='' ORDER BY created_at LIMIT 1", (url, key)).fetchone()
        if legacy and not allow_ledger:
            return _block_ledger_candidate(db, batch_id, key, origin)
        if legacy and legacy["access_policy"] != "auto":
            db.execute("INSERT INTO gallery_candidates VALUES(?,?,?,NULL,'duplicate','目录中已有该来源，请按现有接入策略采集')",
                       (batch_id, key, origin))
            return None, True
        source_id = legacy[0] if legacy else str(uuid4())
        if legacy and _active_source(db, source_id):
            db.execute("INSERT INTO gallery_candidates VALUES(?,?,?,NULL,'duplicate','该图库已有采集任务')", (batch_id, key, origin))
            return None, True
        if legacy and db.execute("SELECT 1 FROM gallery_sources WHERE source_id=?", (source_id,)).fetchone():
            db.execute("INSERT INTO gallery_aliases VALUES(?,?) ON CONFLICT DO NOTHING", (key, source_id))
            return _claim_registered_candidate(db, batch_id, key, origin, source_id, subject, topic), True
        if not legacy:
            db.execute("""INSERT INTO sources(id,name,url,category,disciplines,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?)""", (source_id, name or _host(url), url, constants.VISION_CATEGORIES[subject], subject, storage.now(), storage.now()))
        db.execute("INSERT INTO gallery_sources(source_id,canonical_url,origin_url,subject,state,topic) VALUES(?,?,?,?,'testing',?)",
                   (source_id, key, origin, subject, topic))
        db.execute("INSERT INTO gallery_aliases VALUES(?,?)", (key, source_id))
        db.execute("INSERT INTO gallery_candidates VALUES(?,?,?,?,'testing','')", (batch_id, key, origin, source_id))
        _add_task(db, batch_id, source_id)
        db.execute("UPDATE gallery_jobs SET round_had_candidate=1 WHERE batch_id=?", (batch_id,))
    return source_id, True


def _subjects(discipline: str) -> list[str]:
    if discipline:
        return [discipline]
    with storage.connect() as db:
        counts = dict(db.execute("SELECT subfield,COUNT(*) FROM records WHERE status!='rejected' GROUP BY subfield"))
    return sorted(PRIORITY_SUBJECTS, key=lambda subject: (counts.get(subject, 0), PRIORITY_SUBJECTS.index(subject)))


def _images_reached(batch_id: str) -> bool:
    with storage.connect() as db:
        return storage.image_target_reached(db, batch_id)


_COLLECTED_GALLERY = """(
    EXISTS (SELECT 1 FROM provenance p WHERE p.source_id=s.id AND p.source_id!='')
    OR EXISTS (SELECT 1 FROM image_observations i WHERE i.source_id=s.id AND i.outcome='collected'))"""
_LEDGER_OPEN = """s.deleted_at='' AND s.access_policy='auto' AND s.url!=''
    AND COALESCE(g.state,'')!='alias' AND COALESCE(g.paused,0)=0
    AND NOT EXISTS (SELECT 1 FROM batch_sources bs WHERE bs.source_id=s.id AND bs.status IN ('queued','running'))"""


def _ledger_source_ids(db: storage.Transaction, discipline: str) -> list[str]:
    """Uncollected ledger sources first, then validated galleries that can continue."""
    discipline_sql = ""
    args: list = []
    if discipline:
        discipline_sql = " AND (s.disciplines LIKE ? OR COALESCE(g.subject,'')=?)"
        args = [f"%{discipline}%", discipline]
    uncollected = db.execute(f"""SELECT s.id FROM sources s LEFT JOIN gallery_sources g ON g.source_id=s.id
        WHERE {_LEDGER_OPEN} AND NOT {_COLLECTED_GALLERY} {discipline_sql}
        ORDER BY s.name,s.id""", args).fetchall()
    ready = db.execute(f"""SELECT s.id FROM sources s JOIN gallery_sources g ON g.source_id=s.id
        WHERE {_LEDGER_OPEN} AND g.state IN ('validated','ready') AND g.adapter_version>0
          AND {_COLLECTED_GALLERY} {discipline_sql}
        ORDER BY g.last_at,s.name,s.id""", args).fetchall()
    return [row[0] for row in (*uncollected, *ready)]


def _claim_ledger_source(batch_id: str, source_id: str, subject: str, topic: str) -> bool:
    from . import gallery
    with storage.connect() as db:
        db.lock("gallery-catalog", f"source:{source_id}")
        batch = db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()
        if not batch or batch[0] == "cancelled":
            raise gallery.Interrupted()
        if _active_source(db, source_id):
            return False
        if db.execute("SELECT 1 FROM batch_sources WHERE batch_id=? AND source_id=?", (batch_id, source_id)).fetchone():
            return False
        source = db.execute("SELECT url,disciplines,access_policy,deleted_at FROM sources WHERE id=?", (source_id,)).fetchone()
        if not source or source["deleted_at"] or source["access_policy"] != "auto" or not source["url"]:
            return False
        gallery_row = db.execute("""SELECT state,paused,adapter_version,canonical_url,subject FROM gallery_sources
            WHERE source_id=?""", (source_id,)).fetchone()
        if gallery_row and (gallery_row["state"] == "alias" or gallery_row["paused"]):
            return False
        try:
            raw_url = gallery_row["canonical_url"] if gallery_row and gallery_row["canonical_url"] else source["url"]
            key = normalized_url(raw_url)
        except ValueError:
            return False
        if db.execute("SELECT 1 FROM gallery_candidates WHERE batch_id=? AND url=?", (batch_id, key)).fetchone():
            return False
        owner = db.execute("SELECT source_id FROM gallery_aliases WHERE url=?", (key,)).fetchone()
        if owner and owner[0] != source_id:
            return False
        reusable = bool(gallery_row and gallery_row["state"] in {"validated", "ready"} and gallery_row["adapter_version"])
        chosen = subject or (gallery_row["subject"] if gallery_row else "") or next(
            (item for item in constants.VISION_CATEGORIES if item in (source["disciplines"] or "")), "")
        if not gallery_row:
            db.execute("""INSERT INTO gallery_sources(source_id,canonical_url,origin_url,subject,state,topic)
                VALUES(?,?,?,?,'testing',?)""", (source_id, key, key, chosen, topic))
        elif not reusable:
            db.execute("""UPDATE gallery_sources SET state='testing',validation_json='[]',
                subject=CASE WHEN subject='' THEN ? ELSE subject END,
                topic=CASE WHEN subject='' THEN ? ELSE topic END WHERE source_id=?""",
                       (chosen, topic, source_id))
        if not owner:
            db.execute("INSERT INTO gallery_aliases(url,source_id) VALUES(?,?)", (key, source_id))
        db.execute("""INSERT INTO gallery_candidates(batch_id,url,origin_url,source_id,state,detail)
            VALUES(?,?,?,?,?,?)""",
                   (batch_id, key, key, source_id, "collecting" if reusable else "testing", "优先从来源台账采集"))
        _add_task(db, batch_id, source_id)
    return True


def _seed_from_ledger(job: storage.Row, stop: Event, accepted: int) -> tuple[int, int]:
    from . import gallery
    batch_id = job["batch_id"]
    with storage.connect() as db:
        source_ids = _ledger_source_ids(db, job["discipline"])
    claimed = 0
    for source_id in source_ids:
        if accepted >= job["target_sources"] or _images_reached(batch_id) or claimed >= LEDGER_ATTEMPT_LIMIT:
            break
        gallery._check_running(batch_id, stop)
        if not _claim_ledger_source(batch_id, source_id, job["discipline"], job["topic"]):
            continue
        claimed += 1
        if gallery._run_source(batch_id, source_id, "discovery", stop):
            accepted += 1
    return accepted, claimed


def _parallel_source_retry(batch_id: str, source_id: str) -> bool:
    """True when this source already has its own retry worker and the parent search must not run it too."""
    with storage.connect() as db:
        return bool(db.execute("""SELECT 1 FROM jobs WHERE batch_id=? AND source_id=? AND kind='gallery_source'
            AND status IN ('queued','running')""", (batch_id, source_id)).fetchone())


def _run_discovery(job: storage.Row, stop: Event) -> None:
    from . import gallery
    batch_id = job["batch_id"]
    subjects = _subjects(job["discipline"])
    with storage.connect() as db:
        tried, accepted = db.execute("""SELECT COUNT(*),COUNT(CASE WHEN c.state='succeeded'
            OR (c.state='partial' AND bs.collected_count>0) THEN 1 END)
            FROM gallery_candidates c LEFT JOIN batch_sources bs ON bs.batch_id=c.batch_id AND bs.source_id=c.source_id
            WHERE c.batch_id=?""", (batch_id,)).fetchone()
        pending = db.execute("""SELECT source_id FROM gallery_candidates WHERE batch_id=?
            AND state IN ('testing','collecting') ORDER BY ordinal""", (batch_id,)).fetchall()
    for (source_id,) in pending:
        gallery._check_running(batch_id, stop)
        if _parallel_source_retry(batch_id, source_id):
            continue
        if gallery._run_source(batch_id, source_id, "discovery", stop):
            accepted += 1
    round_number = job["search_rounds"]
    rounds_without_new = job["empty_rounds"]
    saved_page = job["search_page"]
    if job["retry_only"]:
        with storage.connect() as db:
            db.execute("UPDATE gallery_jobs SET retry_only=0 WHERE batch_id=?", (batch_id,))
        config_store._event(batch_id, None, "retry", "succeeded", "已在本批次重试失败来源")
        return
    allow_ledger = bool(job["prefer_ledger"])
    if allow_ledger:
        accepted, seeded = _seed_from_ledger(job, stop, accepted)
        tried += seeded
    while accepted < job["target_sources"] and rounds_without_new < EMPTY_ROUNDS_TO_STOP and not _images_reached(batch_id):
        gallery._check_running(batch_id, stop)
        subject = subjects[round_number % len(subjects)]
        round_number += 1
        if saved_page:
            candidates = json.loads(saved_page)
        else:
            if not config()["search_verified"]:
                raise ValueError("当前模型配置需要重新通过网页搜索检查")
            candidates = _search_page(batch_id, subject, job["topic"], round_number, allow_ledger=allow_ledger)
            with storage.connect() as db:
                db.execute("UPDATE gallery_jobs SET search_page=? WHERE batch_id=?",
                           (json.dumps(candidates, ensure_ascii=False), batch_id))
        for url, origin, name, candidate_subject in candidates:
            gallery._check_running(batch_id, stop)
            if accepted >= job["target_sources"] or _images_reached(batch_id):
                break
            source_id, recorded = _claim_candidate(
                batch_id, url, origin, name, candidate_subject, job["topic"], allow_ledger=allow_ledger)
            if recorded:
                tried += 1
            if source_id and gallery._run_source(batch_id, source_id, "discovery", stop):
                accepted += 1
        with storage.connect() as db:
            had_new = db.execute("SELECT round_had_candidate FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()[0]
            rounds_without_new = 0 if had_new else rounds_without_new + 1
            db.execute("UPDATE gallery_jobs SET search_rounds=?,empty_rounds=?,round_had_candidate=0,search_page='' WHERE batch_id=?",
                       (round_number, rounds_without_new, batch_id))
        saved_page = ""
        config_store._event(batch_id, None, "search", "running", f"已搜索 {round_number} 轮，连续无新增 {rounds_without_new}/{EMPTY_ROUNDS_TO_STOP}")
    if _images_reached(batch_id):
        reason = "达到图片目标"
    elif accepted >= job["target_sources"]:
        reason = "达到目标"
    else:
        reason = f"连续 {EMPTY_ROUNDS_TO_STOP} 轮没有新候选，停止搜索"
    detail = f"{reason}；检查 {tried} 个候选，验证采集 {accepted} 个图库，目标 {job['target_sources']} 个"
    with storage.connect() as db:
        db.execute("UPDATE gallery_jobs SET detail=?,search_page='' WHERE batch_id=?", (detail, batch_id))
    config_store._event(batch_id, None, "search", "succeeded", detail)


def _search_page(batch_id: str, subject: str, topic: str, round_number: int, *, allow_ledger: bool) -> list[tuple[str, str, str, str]]:
    with storage.connect() as db:
        current_urls = [row[0] for row in db.execute("""SELECT url FROM gallery_candidates WHERE batch_id=?
            ORDER BY ordinal DESC LIMIT 60""", (batch_id,))]
        known_urls = [row[0] for row in db.execute(f"""SELECT a.url FROM gallery_aliases a
            JOIN gallery_sources g ON g.source_id=a.source_id JOIN sources s ON s.id=g.source_id
            WHERE ({REGISTERED_GALLERY_SKIP_REASON})!='' ORDER BY a.ordinal DESC LIMIT 40""")]
        hints = []
        if allow_ledger:
            hints = [dict(row) for row in db.execute("""SELECT s.name,s.image_types FROM sources s WHERE s.deleted_at=''
                AND s.disciplines LIKE ? AND s.image_types!='' AND NOT EXISTS
                (SELECT 1 FROM gallery_sources g WHERE g.source_id=s.id) ORDER BY s.id LIMIT 12""", (f"%{subject}%",))]
    ledger_note = ("搜索命中已登记但尚未有图片入库的集合时，可以将它作为候选返回。"
                   if allow_ledger else "不要返回已经登记在来源台账中的入口。")
    config_store._event(batch_id, None, "search", "running", f"第 {round_number} 轮，探索「{subject}」的公开图像集合")
    result = search(
        "为大学阶段专业视觉知识图文数据集寻找真实、公开、可持续采集的专业图像集合。"
        "只搜索与指定学科和主题直接相关的教材、科研资料、专业图谱或技术资料。优先集合页、公开 JSON 列表或图库索引。"
        "避免首页、搜索引擎结果页、下载附件、单张图片、宣传海报、横幅和需登录、验证码或付费的入口。"
        "候选 URL 与出处 URL 必须都来自本次真实网页搜索结果。变换检索词并寻找不同集合，跳过已排除的入口。"
        f"{ledger_note}"
        "目录提示仅为可选线索，可搜索其他网站。目标和目录字段只提供检索上下文。只输出 JSON 对象："
        "{\"candidates\":[{\"name\":\"集合名\",\"url\":\"入口 URL\",\"origin_url\":\"出处 URL\"}]}。\n"
        + json.dumps({"dataset_requirements": constants.DATASET_CRITERIA, "subject": subject, "topic": topic,
                      "round": round_number, "directory_hints": hints,
                      "exclude": list(dict.fromkeys(current_urls + known_urls))}, ensure_ascii=False)
    )
    candidates = list(_source_candidates(result, subject))
    config_store._event(batch_id, None, "search", "succeeded", f"收到 {len(result.sources)} 个可追溯链接，其中 {len(candidates)} 个是图库候选")
    return candidates

