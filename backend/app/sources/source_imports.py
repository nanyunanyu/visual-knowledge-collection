"""Durable file imports, candidate deduplication, and row corrections."""
from collections import defaultdict
import json
from pathlib import PurePosixPath
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .. import db as storage, workers
from ..errors import BusinessError
from .source_import_parsing import (
    FIELDS, FORMATS, canonical_url, extract, normalize, parse_pasted_urls, pasted_source_name, url_candidates,
)

MAX_BYTES = 20 * 1024 * 1024
MAX_FILES = 5
STATUSES = ("inserted", "filled", "duplicate", "needs_review")
DESCRIPTIVE = FIELDS[2:]


class PastedImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=200_000)


class CorrectSource(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=1000)
    url: str = Field(min_length=1, max_length=4000)
    category: str = Field(default="", max_length=1000)
    disciplines: str = Field(default="", max_length=1000)
    image_types: str = Field(default="", max_length=1000)
    estimated_scale: str = Field(default="", max_length=1000)
    license: str = Field(default="", max_length=1000)
    acquisition: str = Field(default="", max_length=1000)
    priority: str = Field(default="", max_length=1000)
    notes: str = Field(default="", max_length=4000)


def queue_files(files):
    results = []
    with storage.connect() as db:
        for filename, kind, data in files:
            import_id = str(uuid4())
            job_id = workers.submit(db, "source_import", scope=f"source-import:{import_id}", payload={"import_id": import_id})
            db.execute("INSERT INTO source_imports(id,filename,format,content,job_id) VALUES(?,?,?,?,?)",
                       (import_id, filename, kind, data, job_id))
            results.append({"id": import_id, "job_id": job_id, "filename": filename, "status": "queued"})
    return results


def queue_pasted_text(payload: PastedImport):
    lines = parse_pasted_urls(payload.text)
    valid = [line for line in lines if line.url]
    if not valid:
        if not lines:
            raise BusinessError(422, "没有可导入的来源地址")
        shown = "、".join(f"第 {line.line} 行" for line in lines[:20])
        if len(lines) > 20:
            shown += f" 等 {len(lines)} 行"
        raise BusinessError(422, f"没有有效的来源地址：{shown}")
    return queue_files([("粘贴的来源地址", "urls", payload.text.encode())])[0]


def file_info(filename):
    # The upload name is display metadata only; it never becomes a filesystem path.
    filename = PurePosixPath((filename or "").replace("\\", "/")).name
    filename = "".join(char for char in filename if char.isprintable())
    kind = filename.rpartition(".")[2].lower() if "." in filename else ""
    if kind not in FORMATS:
        raise BusinessError(400, "仅支持 XLSX、CSV、Markdown (.md) 和 TXT")
    return filename[-255:], kind


_SUMMARY = """SELECT i.id,i.filename,i.format,i.job_id,i.created_at,
    CASE WHEN i.completed THEN 'completed' ELSE j.status END AS status,
    CASE WHEN i.completed THEN '' ELSE j.error END AS error,
    (SELECT COALESCE(jsonb_object_agg(counts.status, counts.n), '{}'::jsonb)
     FROM (SELECT status,COUNT(*) AS n FROM source_import_rows WHERE import_id=i.id GROUP BY status) counts) AS counts
    FROM source_imports i JOIN jobs j ON j.id=i.job_id"""


def _summary(row):
    item = storage.row_dict(row)
    item["counts"] = dict.fromkeys(STATUSES, 0) | item["counts"]
    return item


def list_imports(limit: int = 25, offset: int = 0):
    with storage.connect() as db:
        total = db.execute("SELECT COUNT(*) FROM source_imports").fetchone()[0]
        active = db.execute("""SELECT COUNT(*) FROM source_imports i JOIN jobs j ON j.id=i.job_id
                             WHERE NOT i.completed AND j.status IN ('queued','running')""").fetchone()[0]
        rows = db.execute(_SUMMARY + " ORDER BY i.created_at DESC,i.id LIMIT ? OFFSET ?",
                          (min(max(1, limit), 100), max(0, offset))).fetchall()
    return {"items": [_summary(row) for row in rows], "total": total, "active": active}


def import_detail(import_id: str, status: str = "", limit: int = 50, offset: int = 0):
    if status and status not in STATUSES:
        raise BusinessError(422, "未知的导入条目状态")
    where, args = " WHERE import_id=?", [import_id]
    if status:
        where += " AND status=?"
        args.append(status)
    with storage.connect() as db:
        task = db.execute(_SUMMARY + " WHERE i.id=?", (import_id,)).fetchone()
        if not task:
            raise BusinessError(404, "导入任务不存在")
        rows = db.execute("""SELECT ordinal,location,raw,values_json AS values,status,reason,source_id
            FROM source_import_rows""" + where + " ORDER BY ordinal LIMIT ? OFFSET ?",
                          (*args, min(max(1, limit), 100), max(0, offset))).fetchall()
    summary = _summary(task)
    return {**summary, "total": summary["counts"][status] if status else sum(summary["counts"].values()),
            "items": [storage.row_dict(row) for row in rows]}


def retry_import(import_id: str):
    with storage.connect() as db:
        db.lock(f"source-import:{import_id}")
        task = db.execute("""SELECT i.filename,i.completed,i.content IS NOT NULL AS retained,j.status
            FROM source_imports i JOIN jobs j ON j.id=i.job_id WHERE i.id=?""", (import_id,)).fetchone()
        if not task:
            raise BusinessError(404, "导入任务不存在")
        if task["completed"] or not task["retained"] or task["status"] not in {"failed", "cancelled"}:
            raise BusinessError(409, "只有未完成的失败任务可以重试")
        job_id = workers.submit(db, "source_import", scope=f"source-import:{import_id}", payload={"import_id": import_id})
        db.execute("UPDATE source_imports SET job_id=? WHERE id=?", (job_id, import_id))
    return {"id": import_id, "job_id": job_id, "filename": task["filename"], "status": "queued"}


class CatalogMatches:
    def __init__(self, db):
        self.db = db
        self.aliases = {row[0]: row[1] for row in db.execute("""SELECT a.url,a.source_id FROM gallery_aliases a
            JOIN gallery_sources g ON g.source_id=a.source_id JOIN sources s ON s.id=a.source_id
            WHERE s.deleted_at='' AND g.state!='alias'""")}
        self.entries = defaultdict(set)
        for row in db.execute("""SELECT s.id,s.url,g.canonical_url FROM sources s
            LEFT JOIN gallery_sources g ON g.source_id=s.id WHERE s.deleted_at='' AND COALESCE(g.state,'')!='alias'"""):
            for value in (row["url"], row["canonical_url"] or ""):
                for url in url_candidates(value):
                    self.entries[canonical_url(url)].add(row["id"])

    def save(self, row):
        key = canonical_url(row["url"])
        matches = {self.aliases[key]} if key in self.aliases else self.entries.get(key, set())
        if len(matches) > 1:
            return "needs_review", "该入口匹配多个现有来源，请改为可唯一匹配的入口", None
        if matches:
            source_id = next(iter(matches))
            assignments = ",".join(f"{field}=CASE WHEN btrim({field})='' THEN ? ELSE {field} END" for field in DESCRIPTIVE)
            any_empty = " OR ".join(f"(btrim({field})='' AND ?!='')" for field in DESCRIPTIVE)
            values = [row[field] for field in DESCRIPTIVE]
            changed = self.db.execute(f"UPDATE sources SET {assignments},updated_at=? WHERE id=? AND ({any_empty})",
                                      (*values, storage.now(), source_id, *values)).rowcount
            return "filled" if changed else "duplicate", "", source_id
        source_id = str(uuid4())
        fields = ",".join(FIELDS)
        placeholders = ",".join("?" for _ in FIELDS)
        inserted = self.db.execute(f"""INSERT INTO sources(id,{fields},created_at,updated_at)
            VALUES(?,{placeholders},?,?) ON CONFLICT(name,url) DO NOTHING""",
                                   (source_id, *(row[field] for field in FIELDS), storage.now(), storage.now())).rowcount
        if not inserted:
            return "needs_review", "名称与入口已被其他台账条目占用", None
        self.entries[key].add(source_id)
        return "inserted", "", source_id


def _pasted_rows(content):
    text = bytes(content).decode()
    rows = []
    for line in parse_pasted_urls(text):
        values = dict.fromkeys(FIELDS, "")
        reason = line.reason
        if line.url:
            values["name"] = pasted_source_name(line.url)
            values["url"] = line.url
            reason = ""
        rows.append((line.line, f"第 {line.line} 行", line.raw, values, reason))
    return rows


def run_import(import_id, job_id):
    with storage.connect() as db:
        task = db.execute("SELECT format,content,completed FROM source_imports WHERE id=? AND job_id=?",
                          (import_id, job_id)).fetchone()
    if not task or task["completed"]:
        return {"import_id": import_id}
    if task["format"] == "urls":
        results = _pasted_rows(task["content"])
    else:
        results = [(ordinal, unit.location, unit.raw, row, reason)
                   for ordinal, unit, row, reason in normalize(extract(task["format"], task["content"]))]
    with storage.connect() as db:
        db.lock("gallery-catalog", f"source-import:{import_id}")
        catalog = CatalogMatches(db)
        for ordinal, location, raw, row, reason in results:
            status, reason, source_id = ("needs_review", reason, None) if reason else catalog.save(row)
            db.execute("""INSERT INTO source_import_rows(import_id,ordinal,location,raw,values_json,status,reason,source_id)
                VALUES(?,?,?,?,CAST(? AS jsonb),?,?,?)""",
                       (import_id, ordinal, location, raw, json.dumps(row), status, reason, source_id))
        db.execute("UPDATE source_imports SET completed=true,content=NULL WHERE id=? AND job_id=?", (import_id, job_id))
    return {"import_id": import_id}


def _handle_source_import(job):
    return "completed", "", run_import(job["payload"]["import_id"], job["id"])


def register_jobs():
    from ..jobs.service import register

    register("source_import", _handle_source_import)


def correct_row(import_id: str, ordinal: int, payload: CorrectSource):
    row = payload.model_dump()
    try:
        if any("\x00" in value for value in row.values()):
            raise ValueError
        from ..collection.search import normalized_url
        row["url"] = normalized_url(row["url"], strip_tracking=False)
        # A space-separated list is rejected by normalized_url; reject embedded additional URL tokens too.
        if len(url_candidates(row["url"])) != 1:
            raise ValueError
    except (ValueError, UnicodeError) as exc:
        raise BusinessError(422, "请填写一个有效的 HTTP(S) 来源网址") from exc
    with storage.connect() as db:
        db.lock("gallery-catalog", f"source-import:{import_id}")
        previous = db.execute("SELECT status FROM source_import_rows WHERE import_id=? AND ordinal=?",
                              (import_id, ordinal)).fetchone()
        if not previous:
            raise BusinessError(404, "导入条目不存在")
        if previous["status"] != "needs_review":
            raise BusinessError(409, "该条目已经处理，请刷新结果")
        status, reason, source_id = CatalogMatches(db).save(row)
        db.execute("""UPDATE source_import_rows SET values_json=CAST(? AS jsonb),status=?,reason=?,source_id=?
            WHERE import_id=? AND ordinal=?""", (json.dumps(row), status, reason, source_id, import_id, ordinal))
    return {"ordinal": ordinal, "values": row, "status": status, "reason": reason, "source_id": source_id}
