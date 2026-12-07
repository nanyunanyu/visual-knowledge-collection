from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from pathlib import Path, PurePosixPath
from typing import Literal
from uuid import uuid4
from PIL import Image, ImageFilter, UnidentifiedImageError
from ..errors import BusinessError
from pydantic import BaseModel, Field
from .. import constants
from .. import db as storage
from ..infrastructure import images

def log_event(db: storage.Transaction, record_id: str, action: str, detail: str = "") -> None:
    db.execute("INSERT INTO events(record_id,action,detail,created_at) VALUES(?,?,?,?)",
               (record_id, action, detail, storage.now()))

def safe_image_name(name: str) -> str:
    normalized = name.replace("\\", "/")
    base = PurePosixPath(normalized).name
    if base != normalized:
        raise ValueError(f"CSV 图片字段必须是文件名，不能包含目录：{name}")
    if not base or Path(base).suffix.lower() not in constants.ALLOWED_IMAGES:
        raise ValueError(f"不支持的图片文件：{name}")
    return base

def image_quality(blob: bytes, *, minimum_resolution: tuple[int, int] | None = None) -> tuple[str, str, str]:
    digest = hashlib.sha256(blob).hexdigest()
    try:
        with Image.open(io.BytesIO(blob)) as image:
            width, height = image.size
            if minimum_resolution:
                long_edge, short_edge = minimum_resolution
                if max(width, height) < long_edge or min(width, height) < short_edge:
                    return digest, "below_resolution", f"原图 {width}×{height} 低于采集门槛 {long_edge}×{short_edge}"
            image.verify()
        with Image.open(io.BytesIO(blob)) as image:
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
    license_verified: bool = False
    quality_override_confirmed: bool = False

class RecordEdit(BaseModel):
    discipline: str = Field(min_length=1, max_length=100)
    subfield: str = Field(min_length=1, max_length=100)
    image_type: str = Field(min_length=1, max_length=100)
    knowledge_point: str = Field(min_length=1, max_length=300)
    description: str = Field(min_length=30, max_length=10000)

def get_record(db: storage.Transaction, record_id: str) -> storage.Row:
    row = db.execute("""SELECT r.*, p.source_url,p.source_name,p.license,p.attribution,
        p.usage_scope,p.verified AS license_verified FROM records r
        LEFT JOIN provenance p ON p.record_id=r.id WHERE r.id=?""", (record_id,)).fetchone()
    if row is None:
        raise BusinessError(404, "未找到该记录")
    return row

async def import_archive(file):
    filename = file.filename or "样例.zip"
    if not filename.lower().endswith(".zip"):
        raise BusinessError(400, "请选择 ZIP 压缩包")
    archive = await file.read(constants.MAX_ARCHIVE_BYTES + 1)
    if len(archive) > constants.MAX_ARCHIVE_BYTES:
        raise BusinessError(413, "ZIP 超过 100 MB 上限")
    try:
        zf = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile:
        raise BusinessError(400, "ZIP 文件无法读取")
    names = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        base = PurePosixPath(info.filename.replace("\\", "/")).name
        if base in names:
            raise BusinessError(400, f"ZIP 中存在重名文件，无法可靠配对：{base}")
        names[base] = info
    csv_items = [info for info in names.values() if info.filename.lower().endswith(".csv")]
    if len(csv_items) != 1:
        raise BusinessError(400, "ZIP 必须且只能包含一份 CSV")
    csv_info = csv_items[0]
    try:
        decoded = zf.read(csv_info).decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(decoded))
        if reader.fieldnames != constants.CSV_FIELDS:
            raise BusinessError(400, f"CSV 列必须严格为：{', '.join(constants.CSV_FIELDS)}")
        rows = list(reader)
    except UnicodeDecodeError:
        raise BusinessError(400, "CSV 必须使用 UTF-8 编码")
    if not rows:
        raise BusinessError(400, "CSV 没有数据行")
    if len(rows) > 5000:
        raise BusinessError(400, "单次导入最多 5000 条记录")
    if sum(item.file_size for item in zf.infolist()) > 500 * 1024 * 1024:
        raise BusinessError(413, "ZIP 解压后总大小超过 500 MB")
    seen: set[str] = set()
    seen_files: set[str] = set()
    parsed: list[tuple[dict[str, str], str, bytes, str, str, str]] = []
    for line, row in enumerate(rows, 2):
        if not all((row.get(k) or "").strip() for k in constants.CSV_FIELDS):
            raise BusinessError(400, f"CSV 第 {line} 行存在空字段")
        record_id = row["id"].strip()
        if record_id in seen:
            raise BusinessError(400, f"CSV 中 id 重复：{record_id}")
        seen.add(record_id)
        try:
            image_name = safe_image_name(row["file"].strip())
        except ValueError as exc:
            raise BusinessError(400, str(exc))
        if image_name.casefold() in seen_files:
            raise BusinessError(400, f"CSV 图片文件名重复：{image_name}")
        seen_files.add(image_name.casefold())
        info = names.get(image_name)
        if info is None:
            raise BusinessError(400, f"找不到图片文件：{image_name}")
        if info.file_size > 30 * 1024 * 1024:
            raise BusinessError(400, f"图片超过 30 MB：{image_name}")
        blob = zf.read(info)
        digest, quality, note = image_quality(blob)
        parsed.append((row, image_name, blob, digest, quality, note))
    with storage.connect() as db:
        db.lock(*(f"record:{record_id}" for record_id in seen), *(f"digest:{item[3]}" for item in parsed))
        existing = {r[0] for r in db.execute("SELECT id FROM records WHERE id IN (%s)" % ",".join("?" * len(seen)), tuple(seen))} if seen else set()
        if existing:
            raise BusinessError(409, "以下 id 已存在：" + ", ".join(sorted(existing)[:10]))
        batch_id = str(uuid4())
        batch_name = Path(filename).stem
        db.execute("INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                   (batch_id, batch_name, storage.now(), filename, "imported"))
        hashes: set[str] = set()
        digest_slots = ",".join("?" * len(parsed))
        known_hashes = {r[0] for r in db.execute(
            f"SELECT image_sha256 FROM records WHERE image_sha256 IN ({digest_slots})",
            tuple(item[3] for item in parsed),
        ) if r[0]} if parsed else set()
        for row, image_name, blob, digest, quality, note in parsed:
            record_id = row["id"].strip()
            stored_file = f"{batch_id}_{record_id}_{image_name}"
            images.store(db, storage.IMAGE_DIR / stored_file, blob)
            if digest in hashes or digest in known_hashes:
                quality, note = "review", "工作区内存在完全相同的图片文件，请确认是否重复。"
            hashes.add(digest)
            db.execute("""INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,
                knowledge_point,description,image_sha256,status,quality,quality_note,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (record_id, batch_id, image_name, stored_file, *(row[k].strip() for k in constants.CSV_FIELDS[2:]),
                 digest, "pending", quality, note, storage.now(), storage.now()))
            db.execute("INSERT INTO provenance(record_id) VALUES(?)", (record_id,))
            db.execute("INSERT INTO image_hashes(sha256,record_id,first_batch_id,created_at) VALUES(?,?,?,?) ON CONFLICT DO NOTHING",(digest,record_id,batch_id,storage.now()))
            log_event(db, record_id, "imported", f"来自 {filename}")
    return {"id": batch_id, "name": batch_name, "records": len(parsed), "status": "imported"}

class RecordFilters(BaseModel):
    batch_id: str = ""
    status: str = ""
    discipline: str = ""
    subfield: str = ""
    quality: str = ""
    q: str = ""
    vision_state: constants.VisionFilter = ""
    audit_status: constants.AuditFilter = ""

class ReviewVisionInput(BaseModel):
    record_ids: list[str] | None = Field(default=None, min_length=1, max_length=500)
    filters: RecordFilters | None = None
    max_count: int | None = Field(default=None, ge=1)
    mode: Literal["generate", "audit"] = "generate"

def _record_filters(filters: RecordFilters) -> tuple[list[str], list[str]]:
    clauses, args = [], []
    for col in ("batch_id", "status", "discipline", "subfield", "quality"):
        val = getattr(filters, col)
        if val:
            clauses.append(f"r.{col}=?")
            args.append(val)
    if filters.q:
        clauses.append("(r.id LIKE ? OR r.knowledge_point LIKE ? OR r.description LIKE ? OR r.file LIKE ?)")
        args.extend([f"%{filters.q}%"] * 4)
    if filters.vision_state:
        states = {"retryable": constants.VISION_RETRYABLE_STATES, "failed": ("recognition_failed", "generation_failed", "audit_failed")}.get(
            filters.vision_state, (filters.vision_state,))
        clauses.append(f"({constants.VISION_STATE}) IN ({','.join('?' for _ in states)})")
        args.extend(states)
    if filters.audit_status:
        clauses.append(f"({constants.AUDIT_STATUS})=?")
        args.append(filters.audit_status)
    return clauses, args

def list_records(batch_id: str = "", status: str = "", discipline: str = "", subfield: str = "", quality: str = "",
                 q: str = "", limit: int = 200, offset: int = 0, vision_state: constants.VisionFilter = "",
                 audit_status: constants.AuditFilter = ""):
    from ..repositories import vision as vision_store
    limit = min(max(limit, 1), 500)
    clauses, args = _record_filters(RecordFilters(batch_id=batch_id, status=status, discipline=discipline,
                                                 subfield=subfield, quality=quality, q=q, vision_state=vision_state,
                                                 audit_status=audit_status))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with storage.connect() as db:

        total, eligible, audit_eligible = db.execute(f"""SELECT COUNT(*),
            COALESCE(SUM(CASE WHEN {constants.REVIEW_VISION_ELIGIBLE} THEN 1 ELSE 0 END),0),
            COALESCE(SUM(CASE WHEN {constants.REVIEW_AUDIT_ELIGIBLE} THEN 1 ELSE 0 END),0)
            FROM records r LEFT JOIN record_vision v ON v.record_id=r.id""" + where, args).fetchone()
        rows = db.execute(f"""SELECT r.*,p.source_url,p.source_name,p.license,p.attribution,p.usage_scope,
            p.verified AS license_verified,{constants.VISION_STATE} AS vision_state,v.reason AS vision_note,v.error AS vision_error,
            {constants.AUDIT_STATUS} AS audit_status,
            CASE WHEN ({constants.AUDIT_STATUS}) IN ('passed','blocked') THEN COALESCE(v.audit_summary,'') ELSE '' END AS audit_summary,
            CASE WHEN ({constants.AUDIT_STATUS}) IN ('passed','blocked') THEN COALESCE(v.audit_issues_json,'[]') ELSE '[]' END AS audit_issues_json,
            COALESCE(v.image_issue,'') AS image_issue,
            CASE WHEN {constants.REVIEW_VISION_ELIGIBLE} THEN 1 ELSE 0 END AS vision_batch_eligible,
            CASE WHEN {constants.REVIEW_AUDIT_ELIGIBLE} THEN 1 ELSE 0 END AS audit_batch_eligible
            FROM records r LEFT JOIN provenance p ON p.record_id=r.id LEFT JOIN record_vision v ON v.record_id=r.id"""
            + where + " ORDER BY r.created_at DESC,r.id LIMIT ? OFFSET ?", [*args, limit, max(offset, 0)]).fetchall()
    items = []
    for row in rows:
        item = storage.row_dict(row)
        item["audit_issues"] = vision_store.decode_issues(item.pop("audit_issues_json", "[]"))
        items.append(item)
    return {"items": items, "total": total, "vision_eligible": eligible, "audit_eligible": audit_eligible}

def adjacent_record(record_id: str, batch_id: str = "", status: str = "", discipline: str = "", subfield: str = "",
                     quality: str = "", q: str = "", vision_state: constants.VisionFilter = "",
                     audit_status: constants.AuditFilter = ""):
    """Neighbors follow the review list order: newest first, then id ascending."""
    filters = RecordFilters(batch_id=batch_id, status=status, discipline=discipline, subfield=subfield,
                            quality=quality, q=q, vision_state=vision_state, audit_status=audit_status)
    clauses, args = _record_filters(filters)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    source = "FROM records r LEFT JOIN record_vision v ON v.record_id=r.id"
    before = "(r.created_at>? OR (r.created_at=? AND r.id<?))"
    after = "(r.created_at<? OR (r.created_at=? AND r.id>?))"
    with storage.connect() as db:
        current = db.execute("SELECT created_at FROM records WHERE id=?", (record_id,)).fetchone()
        if current is None:
            raise BusinessError(404, "未找到该记录")
        created_at = current["created_at"]
        link = " AND " if clauses else " WHERE "
        key = (created_at, created_at, record_id)
        prev_row = db.execute(
            f"SELECT r.id {source}{where}{link}{before} ORDER BY r.created_at ASC, r.id DESC LIMIT 1",
            (*args, *key)).fetchone()
        next_row = db.execute(
            f"SELECT r.id {source}{where}{link}{after} ORDER BY r.created_at DESC, r.id ASC LIMIT 1",
            (*args, *key)).fetchone()
        total = db.execute(f"SELECT COUNT(*) {source}{where}", args).fetchone()[0]
        included = db.execute(f"SELECT 1 {source}{where}{link}r.id=? LIMIT 1", (*args, record_id)).fetchone()
        before_count = db.execute(f"SELECT COUNT(*) {source}{where}{link}{before}", (*args, *key)).fetchone()[0]
    return {"prev_id": prev_row["id"] if prev_row else None, "next_id": next_row["id"] if next_row else None,
            "index": before_count + 1 if included else None, "total": total}

def _record_detail_in(db: storage.Transaction, record_id: str) -> dict:
    from ..repositories import vision as vision_store
    row = get_record(db, record_id)
    screened = vision_store.get(db, record_id)
    events = db.execute("SELECT action,detail,created_at FROM events WHERE record_id=? ORDER BY id DESC LIMIT 30", (record_id,)).fetchall()
    audit_status = screened["effective_audit_status"] if screened else "pending"
    show_record_audit = bool(screened and audit_status in {"passed", "blocked"})
    suggestion = None
    if screened and screened["suggestion_json"] and screened["audit_target"] == "suggestion":
        try:
            raw_sug = json.loads(screened["suggestion_json"])
        except ValueError:
            raw_sug = None
        if isinstance(raw_sug, dict):
            suggestion = {k: raw_sug[k] for k in ("discipline", "subfield", "image_type", "knowledge_point", "description") if k in raw_sug}
    return {
        **storage.row_dict(row),
        "events": [storage.row_dict(r) for r in events],
        "vision_state": screened["vision_state"] if screened else "not_applicable",
        "vision_note": screened["reason"] if screened else "",
        "vision_error": screened["error"] if screened else "",
        "image_issue": screened["image_issue"] if screened else "",
        "audit_status": audit_status,
        "audit_summary": screened["audit_summary"] if show_record_audit else "",
        "audit_issues": vision_store.decode_issues(screened["audit_issues_json"]) if show_record_audit else [],
        "audit_fix_instruction": screened["audit_fix_instruction"] if (screened and audit_status == "blocked") else "",
        "audit_model": screened["audit_model"] if show_record_audit else "",
        "audit_attempts": screened["audit_attempts"] if show_record_audit else 0,
        "audited_at": screened["audited_at"] if show_record_audit else "",
        "audit_target": screened["audit_target"] if screened else "record",
        "suggestion": suggestion,
        "suggestion_audit_status": screened["audit_status"] if suggestion else "pending",
        "suggestion_audit_summary": screened["audit_summary"] if suggestion else "",
        "suggestion_audit_issues": vision_store.decode_issues(screened["audit_issues_json"]) if suggestion else [],
        "suggestion_audit_fix_instruction": screened["audit_fix_instruction"] if suggestion else "",
    }


def record_detail(record_id: str):
    with storage.connect() as db:
        return _record_detail_in(db, record_id)

def get_image(record_id: str):
    with storage.connect() as db:
        row = db.execute("SELECT stored_file,file FROM records WHERE id=?", (record_id,)).fetchone()
    if row is None:
        raise BusinessError(404, "未找到图片")
    path = storage.IMAGE_DIR / row["stored_file"]
    if not path.is_file():
        raise BusinessError(404, "图片文件缺失")
    return path, row["file"]

def edit_record(record_id: str, payload: RecordEdit):
    from ..repositories import vision as vision_store
    content_hash = vision_store.annotation_hash(
        payload.discipline, payload.subfield, payload.image_type, payload.knowledge_point, payload.description
    )
    with storage.connect() as db:
        db.lock(f"record:{record_id}")
        get_record(db, record_id)
        db.execute("UPDATE records SET discipline=?,subfield=?,image_type=?,knowledge_point=?,description=?,updated_at=? WHERE id=?",
                   (*payload.model_dump().values(), storage.now(), record_id))
        vision = db.execute("SELECT audit_status,audited_content_hash FROM record_vision WHERE record_id=?", (record_id,)).fetchone()
        if vision:
            if vision["audited_content_hash"] == content_hash and vision["audit_status"] in ("passed", "blocked"):
                db.execute("UPDATE record_vision SET audit_target='record' WHERE record_id=?", (record_id,))
            else:
                db.execute("""UPDATE record_vision SET audit_status='pending',audit_target='record',audit_summary='',
                    audit_issues_json='[]',audit_fix_instruction='',audit_model='',audit_attempts=0,
                    audited_at='',audited_content_hash='' WHERE record_id=?""", (record_id,))
        log_event(db, record_id, "edited", "更新图文标注")
        return _record_detail_in(db, record_id)

def review_record(record_id: str, payload: ReviewInput):
    if payload.status == "approved" and not (payload.source_name.strip() or payload.source_url.strip()):
        raise BusinessError(422, "通过发布前请填写来源名称或来源 URL")
    with storage.connect() as db:
        db.lock(f"record:{record_id}")
        current = get_record(db, record_id)
        if payload.status == "approved" and current["quality"] == "reject" and ("无法解码" in current["quality_note"] or "文件已损坏" in current["quality_note"]):
            raise BusinessError(422, "损坏或不可读取的图片不能通过审核")
        if payload.status == "approved" and current["quality"] != "pass" and not payload.quality_override_confirmed:
            raise BusinessError(422, "图片质量检查需人工确认；确认图片内容可辨后勾选人工覆盖")
        db.execute("""UPDATE provenance SET source_url=?,source_name=?,license=?,attribution=?,
          verified=? WHERE record_id=?""",
          (payload.source_url, payload.source_name, payload.license, payload.attribution,
           int(payload.license_verified), record_id))
        db.execute("UPDATE records SET status=?,reviewer=?,review_note=?,updated_at=? WHERE id=?",
                   (payload.status, payload.reviewer, payload.note, storage.now(), record_id))
        if payload.status == "approved" and current["quality"] != "pass" and payload.quality_override_confirmed:
            db.execute("UPDATE records SET quality='pass',quality_note=quality_note || '；经人工确认可用',updated_at=? WHERE id=?",
                       (storage.now(), record_id))
        log_event(db, record_id, "reviewed", f"{payload.status}: {payload.note}")
        return storage.row_dict(get_record(db, record_id))

def export_batch(batch_id: str):
    with storage.connect() as db:
        batch = db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise BusinessError(404, "未找到批次")
        rows = db.execute("""SELECT r.* FROM records r
          WHERE r.batch_id=? AND r.status='approved' AND r.quality='pass'
          ORDER BY r.id""", (batch_id,)).fetchall()
    if not rows:
        raise BusinessError(409, "没有已通过审核的记录可导出")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        csv_buf = io.StringIO(newline="")
        writer = csv.DictWriter(csv_buf, fieldnames=constants.CSV_FIELDS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row[key] for key in constants.CSV_FIELDS})
            path = storage.IMAGE_DIR / row["stored_file"]
            if not path.is_file():
                raise BusinessError(409, f"图片文件缺失：{row['file']}")
            zf.write(path, row["file"])
        zf.writestr("knowledge_points.csv", csv_buf.getvalue())
    out.seek(0)
    return out
