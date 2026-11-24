#!/usr/bin/env python3
"""Collect original PNG illustrations from NIH NIAID BioArt Source.

The public catalog (https://bioart.niaid.nih.gov/discover) is a Next.js app.
Each entry page /bioart/{id} server-renders title, license, and a filemapping
of PNG/SVG/EPS/AI downloads served at /api/bioarts/{id}/files/{fileId}.

Images are free for any use (Public Domain or CC-BY). This script downloads
one primary PNG per entry, writes metadata, and optionally records them in
the local workbench database.
"""
from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import re
import ssl
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

import certifi

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import app  # noqa: E402
from app import db as storage
from app.records import image_quality, log_event

BASE = "https://bioart.niaid.nih.gov"
SOURCE_ID = "6a494889-170f-43b4-bc7e-0f30546f8abb"
USER_AGENT = "VisualKnowledgeCollector/1.0 (research; NIH BioArt public domain)"
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())

H4_RE = re.compile(r'<h4 class="MuiTypography-root MuiTypography-h4[^"]*">([^<]+)</h4>')
LICENSE_RE = re.compile(r">(Public Domain|CC-BY(?:-SA)?(?:\s*4\.0)?)</a>", re.I)
CATEGORY_RE = re.compile(r">Category:</h6><h6[^>]*>([^<]+)</h6>")
DESC_RE = re.compile(r">Description</h6>.*?<div class=\"MuiCardContent-root[^\"]*\">(.*?)</div>", re.S)
FIELD_RE = re.compile(
    r">(Creator|Credit|Keywords|Collection|Image Type|Image Style)</h6>\s*<p[^>]*>(.*?)</p>",
    re.S | re.I,
)
FILEMAP_RE = re.compile(r'\\"filemapping\\":(\{(?:\\.|[^\\])*?\})(?=\}\],\[)')
PNG_ID_RE = re.compile(r'"PNG"\s*:\s*(\d+)')
TAG_RE = re.compile(r"<[^>]+>")
NON_WORD_RE = re.compile(r"[^\w.-]+", re.UNICODE)
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"

_rate_lock = threading.Lock()
_last_request = 0.0
_db_lock = threading.Lock()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fetch(url: str, timeout: int = 60, retries: int = 6, min_interval: float = 0.35) -> tuple[int, bytes, str]:
    global _last_request
    last_error: Exception | None = None
    for attempt in range(retries):
        while True:
            with _rate_lock:
                wait = min_interval - (time.monotonic() - _last_request)
                if wait <= 0:
                    _last_request = time.monotonic()
                    break
            time.sleep(wait)
        req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        try:
            with urlopen(req, timeout=timeout, context=SSL_CONTEXT) as response:
                return response.status, response.read(), response.headers.get("Content-Type", "")
        except HTTPError as exc:
            body = exc.read() if exc.fp else b""
            if exc.code in {404, 410, 500}:
                return exc.code, body, exc.headers.get("Content-Type", "") if exc.headers else ""
            last_error = exc
        except (URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            last_error = exc
        time.sleep(1.5 * (attempt + 1))
    return 0, b"", str(last_error or "network error")


def unescape_rsc(text: str) -> str:
    return text.replace('\\"', '"').replace("\\\\", "\\")


def strip_tags(value: str) -> str:
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", html_lib.unescape(value))).strip()


def slug(value: str, fallback: str) -> str:
    cleaned = NON_WORD_RE.sub("_", value.strip())[:80].strip("._")
    return cleaned or fallback


def parse_entry(bioart_id: int, html: str) -> dict | None:
    title_match = H4_RE.search(html)
    if not title_match:
        return None
    title = html_lib.unescape(title_match.group(1)).strip()
    license_match = LICENSE_RE.search(html)
    category_match = CATEGORY_RE.search(html)
    desc_match = DESC_RE.search(html)
    fields = {key.lower(): strip_tags(value) for key, value in FIELD_RE.findall(html)}
    png_ids: list[int] = []
    mapping_match = FILEMAP_RE.search(html)
    if mapping_match:
        png_ids = [int(item) for item in PNG_ID_RE.findall(unescape_rsc(mapping_match.group(1)))]
    if not png_ids:
        png_ids = [int(item) for item in re.findall(r"/api/bioarts/%s/files/(\d+)" % bioart_id, html)]
    png_ids = list(dict.fromkeys(png_ids))
    if not png_ids:
        return None
    description = strip_tags(desc_match.group(1)) if desc_match else ""
    return {
        "id": bioart_id,
        "accession": f"BIOART-{bioart_id:06d}",
        "url": f"{BASE}/bioart/{bioart_id}",
        "title": title,
        "description": description,
        "license": (license_match.group(1).strip() if license_match else "Public Domain"),
        "category": html_lib.unescape(category_match.group(1)).strip() if category_match else "",
        "creator": fields.get("creator", ""),
        "credit": fields.get("credit", ""),
        "keywords": fields.get("keywords", ""),
        "collection": fields.get("collection", ""),
        "image_type": fields.get("image type", ""),
        "image_style": fields.get("image style", ""),
        "png_ids": png_ids,
        "png_url": f"{BASE}/api/bioarts/{bioart_id}/files/{png_ids[0]}",
    }


def discover_ids(start: int, end: int, stop_after: int) -> list[int]:
    found: list[int] = []
    streak = 0
    for bioart_id in range(start, end + 1):
        status, body, _ = fetch(f"{BASE}/bioart/{bioart_id}")
        if status == 200 and H4_RE.search(body.decode("utf-8", "replace")):
            found.append(bioart_id)
            streak = 0
        else:
            streak += 1
            if streak >= stop_after and found:
                break
        if bioart_id % 25 == 0:
            print(f"探测进度 id={bioart_id} 有效={len(found)} 连续无效={streak}", flush=True)
    return found


def caption(record: dict) -> str:
    parts = [
        f"NIH BioArt Source 插图「{record['title']}」（{record['accession']}）。",
        record["description"] or "条目页未提供补充说明。",
    ]
    if record["category"]:
        parts.append(f"分类：{record['category']}。")
    if record["keywords"]:
        parts.append(f"关键词：{record['keywords']}。")
    text = " ".join(parts)
    if len(text) < 40:
        text += " 图片来自 NIAID 公开生物医学插图库，知识点待生成。"
    return text[:9000]


def attribution(record: dict) -> str:
    creator = record["creator"] or "NIAID Visual & Medical Arts"
    credit = record["credit"] or "Courtesy of NIAID"
    return f"{record['title']} by {creator}, NIAID NIH BioArt Source ({record['url']}), {record['license']}. {credit}"


def ensure_source(db) -> None:
    row = db.execute("SELECT id FROM sources WHERE id=?", (SOURCE_ID,)).fetchone()
    if row:
        return
    db.execute(
        """INSERT INTO sources(id,name,url,category,disciplines,image_types,license,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            SOURCE_ID,
            "NIH BioArt Source（生物医学专业插图）",
            f"{BASE}/",
            "健康与医学",
            "基础医学",
            "示意图",
            "Public Domain / CC-BY",
            now(),
            now(),
        ),
    )


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    tmp.replace(path)


def ingest_png(batch_id: str, record: dict, blob: bytes) -> str:
    digest, quality, note = image_quality(blob)
    ext = detect_ext(blob, "") or ".png"
    filename = f"{record['accession'].lower()}_{slug(record['title'], str(record['id']))}{ext}"
    record_id = hashlib.sha256(f"{batch_id}:{SOURCE_ID}:{record['png_url']}".encode()).hexdigest()[:32]
    stored = f"{batch_id}_{record_id}_{filename}"
    stored_path = storage.IMAGE_DIR / stored
    with _db_lock:
        with storage.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            ensure_source(db)
            if db.execute("SELECT 1 FROM provenance WHERE source_url=?", (record["png_url"],)).fetchone():
                return "known"
            prior = db.execute("SELECT record_id FROM image_hashes WHERE sha256=?", (digest,)).fetchone()
            if prior:
                db.execute(
                    """INSERT INTO image_observations(sha256,batch_id,source_id,image_url,outcome,first_record_id,created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (digest, batch_id, SOURCE_ID, record["png_url"], "duplicate", prior[0], now()),
                )
                db.execute(
                    "UPDATE batch_sources SET duplicate_count=duplicate_count+1 WHERE batch_id=? AND source_id=?",
                    (batch_id, SOURCE_ID),
                )
                db.commit()
                return "duplicate"
            stored_path.write_bytes(blob)
            try:
                db.execute(
                    """INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,
                       knowledge_point,description,image_sha256,status,quality,quality_note,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,'待生成',?,?,'pending',?,?,?,?)""",
                    (
                        record_id,
                        batch_id,
                        filename,
                        stored,
                        "健康与医学",
                        "基础医学",
                        "示意图",
                        caption(record),
                        digest,
                        quality,
                        note,
                        now(),
                        now(),
                    ),
                )
                db.execute(
                    """INSERT INTO provenance(record_id,source_url,source_name,source_id,license,attribution,usage_scope,verified)
                       VALUES(?,?,?,?,?,?,?,0)""",
                    (
                        record_id,
                        record["png_url"],
                        "NIH BioArt Source",
                        SOURCE_ID,
                        record["license"],
                        attribution(record),
                        "internal_research",
                    ),
                )
                db.execute(
                    """INSERT INTO record_vision(record_id,automatic,relevance,generation,subject,image_type)
                       VALUES(?,1,'pending','pending','基础医学','示意图')""",
                    (record_id,),
                )
                db.execute(
                    "INSERT INTO image_hashes(sha256,record_id,first_batch_id,first_source_id,first_source_url,created_at) VALUES(?,?,?,?,?,?)",
                    (digest, record_id, batch_id, SOURCE_ID, record["png_url"], now()),
                )
                db.execute(
                    """INSERT INTO image_observations(sha256,batch_id,source_id,image_url,outcome,record_id,created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (digest, batch_id, SOURCE_ID, record["png_url"], "collected", record_id, now()),
                )
                db.execute(
                    """UPDATE batch_sources SET collected_count=collected_count+1,collected_bytes=collected_bytes+?,
                       progress=MIN(99,progress+1),updated_at=? WHERE batch_id=? AND source_id=?""",
                    (len(blob), now(), batch_id, SOURCE_ID),
                )
                log_event(db, record_id, "collected", f"NIH BioArt {record['accession']}")
                db.commit()
            except Exception:
                stored_path.unlink(missing_ok=True)
                raise
    return "collected"


def detect_ext(blob: bytes, mime: str) -> str:
    lowered = mime.lower()
    if blob.startswith(PNG_MAGIC) or "png" in lowered:
        return ".png"
    if blob.startswith(JPEG_MAGIC) or "jpeg" in lowered or "jpg" in lowered:
        return ".jpg"
    return ""


def local_image_path(out: Path, bioart_id: int) -> Path | None:
    for ext in (".png", ".jpg"):
        path = out / "files" / f"{bioart_id}{ext}"
        if path.exists() and path.stat().st_size > 0:
            return path
    return None


def process_id(bioart_id: int, out: Path, batch_id: str | None) -> tuple[int, str, dict | None]:
    try:
        return _process_id(bioart_id, out, batch_id)
    except Exception as exc:
        return bioart_id, f"error:{type(exc).__name__}:{exc}"[:180], None


def _process_id(bioart_id: int, out: Path, batch_id: str | None) -> tuple[int, str, dict | None]:
    meta_path = out / "meta" / f"{bioart_id}.json"
    existing = local_image_path(out, bioart_id)
    if meta_path.exists() and existing is not None:
        record = json.loads(meta_path.read_text())
        if batch_id:
            status = ingest_png(batch_id, record, existing.read_bytes())
            return bioart_id, status, record
        return bioart_id, "cached", record
    status, body, err = fetch(f"{BASE}/bioart/{bioart_id}")
    if status == 0:
        return bioart_id, f"net:{err[:80]}", None
    if status != 200:
        return bioart_id, f"http-{status}", None
    record = parse_entry(bioart_id, body.decode("utf-8", "replace"))
    if not record:
        return bioart_id, "noparse", None
    code, blob, mime = fetch(record["png_url"])
    if code == 0:
        return bioart_id, f"png-net:{mime[:80]}", record
    if code != 200 or not blob:
        return bioart_id, f"png-http-{code}", record
    ext = detect_ext(blob, mime)
    if not ext:
        return bioart_id, f"not-image:{mime}", record
    image_path = out / "files" / f"{bioart_id}{ext}"
    image_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = image_path.with_suffix(image_path.suffix + ".part")
    tmp.write_bytes(blob)
    tmp.replace(image_path)
    record["file_ext"] = ext.lstrip(".")
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(record, ensure_ascii=False, indent=2))
    if batch_id:
        return bioart_id, ingest_png(batch_id, record, blob), record
    return bioart_id, "ok", record


def start_batch(existing_id: str | None = None) -> str:
    batch_id = existing_id or str(uuid4())
    with storage.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        ensure_source(db)
        known = db.execute("SELECT id FROM batches WHERE id=?", (batch_id,)).fetchone()
        if known:
            db.execute("UPDATE batches SET status='running' WHERE id=?", (batch_id,))
            db.execute(
                """UPDATE batch_sources SET status='running',stage='collect',error='',updated_at=?
                   WHERE batch_id=? AND source_id=?""",
                (now(), batch_id, SOURCE_ID),
            )
        else:
            db.execute(
                "INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                (batch_id, f"NIH BioArt 采集 {datetime.now().strftime('%Y%m%d-%H%M%S')}", now(), "NIH BioArt Source", "running"),
            )
            db.execute(
                """INSERT INTO batch_sources(id,batch_id,source_id,status,stage,progress,updated_at)
                   VALUES(?,?,?,'running','collect',5,?)""",
                (str(uuid4()), batch_id, SOURCE_ID, now()),
            )
        db.execute(
            "INSERT INTO batch_events(batch_id,source_id,stage,status,detail,created_at) VALUES(?,?,?,?,?,?)",
            (batch_id, SOURCE_ID, "collect", "running", "开始采集 NIH BioArt Source 原图 PNG", now()),
        )
        db.commit()
    return batch_id


def finish_batch(batch_id: str, detail: str, *, failed: bool = False) -> None:
    with storage.connect() as db:
        db.execute(
            """UPDATE batch_sources SET status=?,stage='complete',progress=100,error=?,updated_at=?
               WHERE batch_id=? AND source_id=?""",
            ("failed" if failed else "succeeded", detail[:2000] if failed else "", now(), batch_id, SOURCE_ID),
        )
        db.execute(
            "UPDATE batches SET status=? WHERE id=?",
            ("completed_with_errors" if failed else "completed", batch_id),
        )
        db.execute(
            "INSERT INTO batch_events(batch_id,source_id,stage,status,detail,created_at) VALUES(?,?,?,?,?,?)",
            (batch_id, SOURCE_ID, "complete", "failed" if failed else "succeeded", detail[:2000], now()),
        )
        db.commit()


def main() -> None:
    parser = argparse.ArgumentParser(description="采集 NIH BioArt Source 原图 PNG")
    parser.add_argument("--out", default=str(ROOT / "data" / "bioart"))
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=1200)
    parser.add_argument("--stop-after", type=int, default=40)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--ids", default="", help="逗号分隔的指定 id，设置后不再按范围探测")
    parser.add_argument("--no-ingest", action="store_true", help="只下载文件，不写入工作台数据库")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    state_path = out / "run.json"
    state = load_state(state_path)

    if args.ids:
        ids = [int(item) for item in args.ids.split(",") if item.strip()]
    else:
        ids = list(range(args.start, args.end + 1))

    batch_id = None if args.no_ingest else start_batch(state.get("batch_id"))
    if batch_id:
        state["batch_id"] = batch_id
        save_state(state_path, state)

    counts: dict[str, int] = {}
    records: list[dict] = []
    started = time.time()
    consecutive_bad = 0
    print(f"开始采集 NIH BioArt，目标 id {ids[0]}-{ids[-1]}，写入批次 {batch_id or '（仅文件）'}", flush=True)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        window = max(args.workers * 4, 8)
        for offset in range(0, len(ids), window):
            batch_ids = ids[offset : offset + window]
            futures = {pool.submit(process_id, item, out, batch_id): item for item in batch_ids}
            window_bad = 0
            for future in as_completed(futures):
                bioart_id, status, record = future.result()
                if record:
                    records.append(record)
                    consecutive_bad = 0
                    window_bad = 0
                else:
                    consecutive_bad += 1
                    window_bad += 1
                counts[status] = counts.get(status, 0) + 1
                print(f"[{time.time()-started:6.0f}s] {bioart_id:>4} {status}", flush=True)
            if not args.ids and window_bad == len(batch_ids) and consecutive_bad >= args.stop_after:
                print(f"连续 {consecutive_bad} 个无效 id，停止探测", flush=True)
                break

    jsonl = out / "bioart.jsonl"
    with jsonl.open("w") as handle:
        for record in sorted((out / "meta").glob("*.json"), key=lambda path: int(path.stem)):
            handle.write(record.read_text().replace("\n", " ").strip() + "\n")

    stored = sum(counts.get(key, 0) for key in ("collected", "cached", "known", "duplicate", "ok"))
    failed = sum(n for key, n in counts.items() if key not in {"collected", "cached", "known", "duplicate", "ok"})
    detail = (
        f"新增入库 {counts.get('collected', 0)} 张，缓存续传 {counts.get('cached', 0)} 张，"
        f"已存在 {counts.get('known', 0)} 张，内容重复 {counts.get('duplicate', 0)} 张，"
        f"其他 {failed} 项。状态 {counts}。元数据 {jsonl}"
    )
    if batch_id:
        finish_batch(batch_id, detail, failed=stored == 0)
    print(detail, flush=True)
    print(f"用时 {time.time()-started:.0f}s，入库相关 {stored} 条", flush=True)


if __name__ == "__main__":
    main()
