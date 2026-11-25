from __future__ import annotations

import hashlib
import io
import json
import re
from openpyxl import load_workbook
from ..errors import BusinessError
from pydantic import BaseModel, Field
from .. import db as storage
from ..repositories import gallery as gallery_store
from .. import config as config_store

class SourcePatchInput(BaseModel):
    extra_hosts: str = Field(default="", max_length=1000)
    access_policy: str = Field(default="auto", pattern="^(auto|credentials|manual)$")

class SourceCredentialsInput(BaseModel):
    headers: dict[str, str] = Field(default_factory=dict)
    cookies: str = Field(default="", max_length=8000)
    clear: bool = False

_COLLECTED_SOURCE = """EXISTS (SELECT 1 FROM records r JOIN provenance p ON p.record_id=r.id
    WHERE p.source_id=s.id OR (p.source_id='' AND p.source_name=s.name))"""

_GALLERY_FILTERS = {"ready", "validated", "testing", "failed", "legacy", "alias", "none"}
_URL = re.compile(r"https?://[^\s<>\[\]，、；。]+", re.I)
_DOMAIN = re.compile(r"(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[^\s<>]*)?", re.I)

def _entry_keys(q: str) -> list[str]:
    from ..collection.search import normalized_url

    probes = [match.group(0).rstrip(".,;。；，、）】") for match in _URL.finditer(q)]
    bare = q.strip()
    if _DOMAIN.fullmatch(bare):
        probes.append("https://" + bare)
    keys = []
    for probe in probes:
        try:
            key = normalized_url(probe)
        except (ValueError, UnicodeError):
            continue
        keys.append(key)
        if key.endswith("/") and key.count("/") > 2:
            keys.append(key.rstrip("/"))
        elif not key.endswith("/"):
            keys.append(key + "/")
    return list(dict.fromkeys(keys))

def _contains(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"

def source_filters(q="", category="", gallery="", collected="", manual_available=False):
    if gallery and gallery not in _GALLERY_FILTERS:
        raise BusinessError(422, "未知的图库状态")
    if collected and collected not in {"yes", "no"}:
        raise BusinessError(422, "未知的采集状态")
    clauses, args = ["s.deleted_at=''"], []
    if q:
        parts = ["s.name LIKE ?", "s.disciplines LIKE ?", "s.image_types LIKE ?", "s.license LIKE ?", "s.url ILIKE ?"]
        args.extend([f"%{q}%"] * 4)
        args.append(_contains(q))
        keys = _entry_keys(q)
        if keys:
            marks = ",".join("?" * len(keys))
            parts.append(f"""EXISTS (SELECT 1 FROM gallery_sources g WHERE g.source_id=s.id AND g.canonical_url IN ({marks}))""")
            parts.append(f"""EXISTS (SELECT 1 FROM gallery_aliases a WHERE a.source_id=s.id AND a.url IN ({marks}))""")
            args.extend([*keys, *keys])
            parts.extend(["s.url ILIKE ?"] * len(keys))
            args.extend(_contains(key) for key in keys)
        clauses.append("(" + " OR ".join(parts) + ")")
    if category:
        clauses.append("s.category=?"); args.append(category)
    if gallery == "none":
        clauses.append("NOT EXISTS (SELECT 1 FROM gallery_sources g WHERE g.source_id=s.id)")
    elif gallery:
        clauses.append("EXISTS (SELECT 1 FROM gallery_sources g WHERE g.source_id=s.id AND g.state=?)")
        args.append(gallery)
    if collected == "yes":
        clauses.append(_COLLECTED_SOURCE)
    elif collected == "no":
        clauses.append(f"NOT {_COLLECTED_SOURCE}")
    if manual_available:
        clauses.append("""NOT EXISTS (SELECT 1 FROM gallery_sources g WHERE g.source_id=s.id AND g.state NOT IN ('legacy','failed'))""")
    return " WHERE " + " AND ".join(clauses), args


def list_sources(q: str = "", category: str = "", limit: int = 100, offset: int = 0,
                 manual_available: bool = False, gallery: str = "", collected: str = ""):
    limit = min(max(limit, 1), 500)
    where, args = source_filters(q, category, gallery, collected, manual_available)
    with storage.connect() as db:
        total = db.execute("SELECT COUNT(*) FROM sources s" + where, args).fetchone()[0]
        rows = db.execute("""SELECT s.*,
            (SELECT COUNT(*) FROM records r JOIN provenance p ON p.record_id=r.id
             WHERE p.source_id=s.id OR (p.source_id='' AND p.source_name=s.name)) AS collected_count,
            (SELECT COUNT(*) FROM image_observations o WHERE o.source_id=s.id AND o.outcome='duplicate') AS duplicate_count,
            (SELECT MAX(r.created_at) FROM records r JOIN provenance p ON p.record_id=r.id
             WHERE p.source_id=s.id OR (p.source_id='' AND p.source_name=s.name)) AS last_collected_at
            FROM sources s""" + where + " ORDER BY s.category,s.name,s.id LIMIT ? OFFSET ?", [*args, limit, max(offset, 0)]).fetchall()
        categories = [r[0] for r in db.execute("SELECT DISTINCT category FROM sources WHERE deleted_at='' AND category!='' ORDER BY category")]
        items = [storage.row_dict(r) for r in rows]
        galleries = gallery_store.source_summaries(db, [item["id"] for item in items])
    for item in items:
        item["gallery"] = galleries.get(item["id"])
        item["has_been_collected"] = item["collected_count"] > 0
    return {"items": items, "total": total, "categories": categories}

def source_duplicates(source_id: str, limit: int = 100, offset: int = 0):
    limit = min(max(limit, 1), 500)
    with storage.connect() as db:
        if not db.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone():
            raise BusinessError(404, "来源不存在")
        rows = db.execute("""SELECT o.sha256,o.batch_id,o.image_url,o.created_at,o.first_record_id,
            r.batch_id AS first_batch_id,p.source_name AS first_source_name
            FROM image_observations o LEFT JOIN records r ON r.id=o.first_record_id
            LEFT JOIN provenance p ON p.record_id=o.first_record_id
            WHERE o.source_id=? AND o.outcome='duplicate'
            ORDER BY o.created_at DESC,o.id DESC LIMIT ? OFFSET ?""", (source_id,limit,offset)).fetchall()
        total = db.execute("SELECT COUNT(*) FROM image_observations WHERE source_id=? AND outcome='duplicate'", (source_id,)).fetchone()[0]
    return {"items":[storage.row_dict(r) for r in rows],"total":total}

def patch_source(source_id: str, payload: SourcePatchInput):
    with storage.connect() as db:
        db.lock(f"source:{source_id}")
        if not db.execute("SELECT 1 FROM sources WHERE id=? AND deleted_at=''", (source_id,)).fetchone():
            raise BusinessError(404, "来源不存在")
        db.execute("UPDATE sources SET extra_hosts=?,access_policy=?,updated_at=? WHERE id=?",
                   (payload.extra_hosts.strip(), payload.access_policy, storage.now(), source_id))
        db.commit()
    return {"ok": True, "extra_hosts": payload.extra_hosts.strip(), "access_policy": payload.access_policy}

def save_source_credentials(source_id: str, payload: SourceCredentialsInput):
    with storage.connect() as db:
        if not db.execute("SELECT 1 FROM sources WHERE id=? AND deleted_at=''", (source_id,)).fetchone():
            raise BusinessError(404, "来源不存在")
    key = f"collector.creds.{source_id}"
    if payload.clear:
        with storage.connect() as db:
            db.execute("DELETE FROM app_settings WHERE key=?", (key,)); db.commit()
        return {"configured": False}
    clean = {str(k).strip(): str(v) for k, v in payload.headers.items() if str(k).strip()}
    blob = json.dumps({"headers": clean, "cookies": payload.cookies.strip()}, ensure_ascii=False)
    token = config_store._settings_cipher(create=True).encrypt(blob.encode()).decode()
    with storage.connect() as db:
        db.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, token))
        db.commit()
    return {"configured": bool(clean or payload.cookies.strip())}

async def import_sources(file):
    filename = file.filename or "sources.xlsx"
    if not filename.lower().endswith(".xlsx"):
        raise BusinessError(400, "请选择 .xlsx 来源表")
    data = await file.read(20 * 1024 * 1024 + 1)
    if len(data) > 20 * 1024 * 1024:
        raise BusinessError(413, "来源表超过 20 MB")
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise BusinessError(400, f"无法读取 Excel 文件：{exc}")
    if "图源总表" not in workbook.sheetnames:
        raise BusinessError(400, "来源表需要包含“图源总表”工作表")
    sheet = workbook["图源总表"]
    values = sheet.iter_rows(values_only=True)
    headers = [str(x or "").strip() for x in next(values, ())]
    required = ["类别", "来源名称", "网址/入口", "覆盖大类", "主要学科", "图像类型", "预估规模", "许可/授权", "获取方式", "优先级", "备注"]
    if not all(name in headers for name in required):
        raise BusinessError(400, "图源总表缺少必要列")
    indexes = {name: headers.index(name) for name in required}
    inserted = 0
    with storage.connect() as db:
        db.lock("gallery-catalog")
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
               cell("优先级"), cell("备注"), storage.now(), storage.now()))
            inserted += 1
    workbook.close()
    return {"imported": inserted, "sources": list_sources(limit=1)["total"], "filename": filename}
