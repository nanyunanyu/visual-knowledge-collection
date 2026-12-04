#!/usr/bin/env python3
"""Collect public-domain IMSLP scores into the workbench.

IMSLP file downloads sit behind a human CAPTCHA. This script does not bypass it.
It catalogs public-domain score PDFs through the official MediaWiki API, uses a
PDF already on disk when present, and only stores a downloaded file when the
response is a real PDF.

Each PDF page is rasterized, then ingested through the workbench pipeline
(batch + IMSLP source + provenance + vision_auto). Page images are not copied
into data/images as orphans.
"""
from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import io
import json
import os
import re
import ssl
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPSHandler, Request, build_opener, HTTPCookieProcessor
from http.cookiejar import CookieJar
from uuid import uuid4

import certifi

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import app  # noqa: E402
from app import constants, workers  # noqa: E402
from app import db as storage  # noqa: E402
from app.collection import ingest as collected_images  # noqa: E402
from app.jobs.repository import JobConflict  # noqa: E402
from app.records import image_quality  # noqa: E402
from app.repositories import vision as vision_store  # noqa: E402

SOURCE_ID = "a629408e2e8b3a43ab0994cd"
SOURCE_NAME = "IMSLP Petrucci 乐谱库"
API = "https://imslp.org/api.php"
USER_AGENT = (
    "VisualKnowledgeCollector/1.0 "
    "(research; university visual-knowledge dataset; +local workbench)"
)
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
PDF_MAGIC = b"%PDF"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
NON_WORD_RE = re.compile(r"[^\w.-]+", re.UNICODE)
FIELD_RE = re.compile(r"^\|([^=\n]+)=(.*)$", re.M)
HEADING_RE = re.compile(r"^(={2,})\s*([^=].*?)\s*\1\s*$", re.M)
ALLOWED_LICENSE = re.compile(
    r"public domain|cc0|creative commons attribution(?!.*non.?commercial)",
    re.I,
)
BLOCKED_LICENSE = re.compile(
    r"non-?commercial|\bncs?a\b|all rights reserved|copyrighted|performance restricted",
    re.I,
)
SKIP_HEADING = re.compile(r"arrangement|transcription|recording|audio|midi|\barr(?:\.|angement)?\b", re.I)
SEED_WORKS = [
    "Invention in C major, BWV 772 (Bach, Johann Sebastian)",
    "Invention in D minor, BWV 775 (Bach, Johann Sebastian)",
    "Invention in F major, BWV 779 (Bach, Johann Sebastian)",
    "Prelude and Fugue in C major, BWV 846 (Bach, Johann Sebastian)",
    "Prelude and Fugue in C minor, BWV 847 (Bach, Johann Sebastian)",
    "Toccata and Fugue in D minor, BWV 565 (Bach, Johann Sebastian)",
    "Cello Suite No.1 in G major, BWV 1007 (Bach, Johann Sebastian)",
    "Für Elise, WoO 59 (Beethoven, Ludwig van)",
    "Piano Sonata No.8, Op.13 (Beethoven, Ludwig van)",
    "Piano Sonata No.14, Op.27 No.2 (Beethoven, Ludwig van)",
    "Piano Sonata No.16 in C major, K.545 (Mozart, Wolfgang Amadeus)",
    "Eine kleine Nachtmusik, K.525 (Mozart, Wolfgang Amadeus)",
    "Erlkönig, D.328 (Schubert, Franz)",
    "Die Forelle, D.550 (Schubert, Franz)",
    "Kinderszenen, Op.15 (Schumann, Robert)",
    "Suite bergamasque (Debussy, Claude)",
]

_cookie_jar = CookieJar()
_opener = build_opener(HTTPSHandler(context=SSL_CONTEXT), HTTPCookieProcessor(_cookie_jar))
_last_request = 0.0


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slug(value: str, fallback: str) -> str:
    cleaned = NON_WORD_RE.sub("_", value.strip())[:80].strip("._")
    return cleaned or fallback


def bind_shared_images() -> Path:
    """Point IMAGE_DIR at the workbench share used by Docker, when mounted."""
    nas = Path.home() / "mnt" / "vk-images"
    if nas.exists():
        storage.IMAGE_DIR = nas.resolve()
    storage.IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    return storage.IMAGE_DIR


def fetch(url: str, timeout: int = 60, retries: int = 4, min_interval: float = 2.2) -> tuple[int, bytes, str]:
    global _last_request
    last_error: Exception | None = None
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cookie": "imslpdisclaimeraccepted=yes; imslp_wikiLanguageSelectorLanguage=en",
        "Referer": "https://imslp.org/",
    }
    for attempt in range(retries):
        wait = min_interval - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = Request(url, headers=headers)
        try:
            with _opener.open(req, timeout=timeout) as response:
                return response.status, response.read(), response.headers.get("Content-Type", "")
        except HTTPError as exc:
            body = exc.read() if exc.fp else b""
            if exc.code in {404, 410}:
                return exc.code, body, exc.headers.get("Content-Type", "") if exc.headers else ""
            if exc.code in {401, 403}:
                return exc.code, body, exc.headers.get("Content-Type", "") if exc.headers else ""
            last_error = exc
        except (URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            last_error = exc
        time.sleep(1.6 * (attempt + 1))
    return 0, str(last_error or "network error").encode(), "error"


def api(params: dict[str, str]) -> dict:
    query = "&".join(f"{quote(key, safe='')}={quote(str(value), safe='')}" for key, value in params.items())
    status, body, _ = fetch(f"{API}?{query}")
    if status != 200:
        raise RuntimeError(f"IMSLP API HTTP {status}: {body[:180]!r}")
    return json.loads(body.decode("utf-8", "replace"))


def extract_templates(text: str, name: str) -> list[tuple[int, str]]:
    needle = "{{" + name
    found: list[tuple[int, str]] = []
    i = 0
    while True:
        start = text.find(needle, i)
        if start < 0:
            break
        depth = 0
        j = start
        while j < len(text) - 1:
            if text[j : j + 2] == "{{":
                depth += 1
                j += 2
                continue
            if text[j : j + 2] == "}}":
                depth -= 1
                j += 2
                if depth == 0:
                    found.append((start, text[start:j]))
                    break
                continue
            j += 1
        i = start + 2
    return found


def heading_at(text: str, index: int) -> str:
    last = ""
    for match in HEADING_RE.finditer(text[:index]):
        last = match.group(2)
    return last


def parse_fields(block: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for key, value in FIELD_RE.findall(block):
        fields[key.strip()] = html_lib.unescape(value.strip())
    return fields


def license_ok(text: str) -> bool:
    if not text.strip():
        return False
    if BLOCKED_LICENSE.search(text) and "public domain" not in text.lower():
        return False
    return bool(ALLOWED_LICENSE.search(text))


def composer_of(title: str) -> str:
    match = re.search(r"\(([^()]+)\)$", title)
    return match.group(1).strip() if match else ""


def parse_score_files(wikitext: str) -> list[dict]:
    scores: list[dict] = []
    for start, block in extract_templates(wikitext, "#fte:imslpfile"):
        heading = heading_at(wikitext, start)
        fields = parse_fields(block)
        copyright_text = fields.get("Copyright", "")
        if not license_ok(copyright_text):
            continue
        image_type = fields.get("Image Type", "")
        for index in range(1, 8):
            filename = fields.get(f"File Name {index}", "").strip()
            if not filename.lower().endswith(".pdf"):
                continue
            description = fields.get(f"File Description {index}", "") or fields.get("File Description 1", "")
            lowered = f"{heading} {description} {filename}"
            if SKIP_HEADING.search(lowered) or re.match(r"For\s", heading.strip(), re.I):
                continue
            if "cover" in lowered.lower() or "title page" in lowered.lower():
                continue
            scores.append(
                {
                    "filename": filename,
                    "description": description or "Complete Score",
                    "copyright": copyright_text,
                    "image_type": image_type,
                    "heading": heading,
                    "editor": fields.get("Editor", ""),
                }
            )
    return scores


def pick_score(files: list[dict]) -> dict | None:
    def rank(item: dict) -> tuple:
        desc = item["description"].lower()
        kind = item["image_type"].lower()
        return (
            0 if "complete score" in desc else 1 if "score" in desc else 2,
            0 if "public domain" in item["copyright"].lower() else 1,
            0 if "typeset" in kind else 1 if "scan" in kind else 2,
            len(item["filename"]),
        )

    return sorted(files, key=rank)[0] if files else None


def file_info(filename: str) -> dict:
    data = api(
        {
            "action": "query",
            "titles": f"File:{filename}",
            "prop": "imageinfo",
            "iiprop": "url|size|mime",
            "format": "json",
        }
    )
    pages = data.get("query", {}).get("pages", {})
    for page in pages.values():
        info = (page.get("imageinfo") or [{}])[0]
        url = info.get("url") or ""
        if url.startswith("//"):
            url = "https:" + url
        return {
            "title": page.get("title", f"File:{filename}"),
            "url": url,
            "descriptionurl": (info.get("descriptionurl") or "").replace("http://", "https://"),
            "size": int(info.get("size") or 0),
            "mime": info.get("mime") or "",
            "missing": "missing" in page,
        }
    return {"title": f"File:{filename}", "url": "", "descriptionurl": "", "size": 0, "mime": "", "missing": True}


def is_captcha(body: bytes) -> bool:
    sample = body[:4000].lower()
    return b"bot check" in sample or b"mtcaptcha" in sample or b"friendlytest" in sample or b"verify you are human" in sample


def save_bytes(path: Path, blob: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(blob)
    tmp.replace(path)


def download_pdf(url: str, dest: Path, max_bytes: int) -> str:
    if dest.exists() and dest.stat().st_size > 8:
        if dest.read_bytes()[:4] == PDF_MAGIC:
            return "cached"
        dest.unlink()
    if not url:
        return "no-url"
    status, body, mime = fetch(url, timeout=90)
    if status == 0:
        return f"net:{body[:80].decode('utf-8', 'replace')}"
    if is_captcha(body) or "html" in mime.lower():
        return "captcha"
    if status != 200 or body[:4] != PDF_MAGIC:
        return f"http-{status}:{mime}"
    if len(body) > max_bytes:
        return f"too-large:{len(body)}"
    save_bytes(dest, body)
    return "downloaded"


def render_pages(pdf_path: Path, dpi: int, max_pages: int, long_edge: int) -> list[tuple[int, bytes, int, int]]:
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise SystemExit("缺少 pypdfium2，请在 backend/.venv 中安装：pip install pypdfium2") from exc

    from PIL import Image

    document = pdfium.PdfDocument(str(pdf_path))
    scale = dpi / 72
    total = len(document)
    limit = total if max_pages <= 0 else min(total, max_pages)
    pages: list[tuple[int, bytes, int, int]] = []
    for index in range(limit):
        page = document[index]
        bitmap = page.render(scale=scale, grayscale=True, fill_color=(255, 255, 255, 255))
        image = bitmap.to_pil().convert("L")
        width, height = image.size
        longest = max(width, height)
        if longest > long_edge:
            ratio = long_edge / longest
            image = image.resize((max(1, int(width * ratio)), max(1, int(height * ratio))), Image.Resampling.LANCZOS)
            width, height = image.size
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", optimize=True)
        pages.append((index + 1, buffer.getvalue(), width, height))
        page.close()
    document.close()
    return pages


def caption(work: dict, score: dict, page: int, total: int) -> str:
    return (
        f"IMSLP 公版乐谱《{work['title']}》（{work['composer']}）PDF「{score['filename']}」"
        f"第 {page}/{total} 页。{score['description']}。"
        f"图像类型：{score['image_type'] or '乐谱'}。版权标记：{score['copyright']}。"
        f"作品页 {work['url']}。本页为乐谱正页，供生成与谱面符号对应的具体音乐知识点。"
    )[:9000]


def attribution(work: dict, score: dict) -> str:
    editor = f" Edition: {score['editor']}." if score.get("editor") else ""
    return (
        f"{work['title']} via IMSLP Petrucci Music Library ({work['url']}), "
        f"{score['copyright']}. File {score['filename']}.{editor}"
    )[:1000]


def ensure_source(db) -> None:
    row = db.execute("SELECT id,extra_hosts FROM sources WHERE id=?", (SOURCE_ID,)).fetchone()
    if row:
        if not (row["extra_hosts"] or "").strip():
            db.execute(
                "UPDATE sources SET extra_hosts=?,updated_at=? WHERE id=?",
                ("cdn.imslp.org,cn.imslp.org", now(), SOURCE_ID),
            )
        return
    db.execute(
        """INSERT INTO sources(id,name,url,category,disciplines,image_types,license,acquisition,notes,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            SOURCE_ID,
            SOURCE_NAME,
            "https://imslp.org/",
            "艺术与设计",
            "音乐",
            "乐谱",
            "Public Domain",
            "PDF→页图",
            "乐谱主力；仅采集公版 PDF 并按页拆图",
            now(),
            now(),
        ),
    )


def start_batch(existing_id: str | None = None) -> str:
    batch_id = existing_id or str(uuid4())
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}", f"source:{SOURCE_ID}")
        ensure_source(db)
        if db.execute("SELECT id FROM batches WHERE id=?", (batch_id,)).fetchone():
            db.execute("UPDATE batches SET status='running' WHERE id=?", (batch_id,))
            db.execute(
                """UPDATE batch_sources SET status='running',stage='collect',error='',updated_at=?
                   WHERE batch_id=? AND source_id=?""",
                (now(), batch_id, SOURCE_ID),
            )
        else:
            db.execute(
                "INSERT INTO batches(id,name,created_at,source_name,status) VALUES(?,?,?,?,?)",
                (batch_id, f"IMSLP 乐谱采集 {datetime.now().strftime('%Y%m%d-%H%M%S')}", now(), SOURCE_NAME, "running"),
            )
            db.execute(
                """INSERT INTO batch_sources(id,batch_id,source_id,status,stage,progress,updated_at)
                   VALUES(?,?,?,'running','collect',5,?)""",
                (str(uuid4()), batch_id, SOURCE_ID, now()),
            )
        db.execute(
            "INSERT INTO batch_events(batch_id,source_id,stage,status,detail,created_at) VALUES(?,?,?,?,?,?)",
            (batch_id, SOURCE_ID, "collect", "running", "开始采集 IMSLP 公版乐谱 PDF 并按页入库", now()),
        )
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


def ingest_page(batch_id: str, work: dict, score: dict, page: int, total: int, blob: bytes) -> str:
    digest, quality, note = image_quality(blob)
    if quality in {"reject", "below_resolution"}:
        return f"quality:{quality}"
    filename = f"{slug(Path(score['filename']).stem, 'score')}_p{page:03d}.png"
    source_url = f"{score['descriptionurl'] or work['url']}#page={page}"
    record_id = hashlib.sha256(f"{batch_id}:{SOURCE_ID}:{source_url}".encode()).hexdigest()[:32]
    recognition = {
        "reason": f"IMSLP 公版乐谱《{work['title']}》第 {page} 页，图中为可辨五线谱与音符。",
        "subject": "音乐",
        "image_type": "乐谱",
    }
    context = {"source": "imslp", "work": work["title"], "file": score["filename"], "page": page, "pages": total}
    with storage.connect() as db:
        db.lock(f"batch:{batch_id}", f"digest:{digest}", f"source-url:{source_url}")
        ensure_source(db)
        if db.execute("SELECT 1 FROM provenance WHERE source_url=?", (source_url,)).fetchone():
            return "known"
        prior = db.execute("SELECT record_id FROM image_hashes WHERE sha256=?", (digest,)).fetchone()
        if prior:
            collected_images.duplicate(
                db, digest=digest, batch_id=batch_id, source_id=SOURCE_ID, source_url=source_url, record_id=prior[0]
            )
            return "duplicate"
        collected_images.store(
            db,
            batch_id=batch_id,
            source_id=SOURCE_ID,
            source_url=source_url,
            source_name=SOURCE_NAME,
            license_name=score["copyright"],
            record_id=record_id,
            filename=filename,
            blob=blob,
            digest=digest,
            quality=quality,
            quality_note=note,
            discipline=constants.VISION_CATEGORIES["音乐"],
            subject="音乐",
            image_type="乐谱",
            description=caption(work, score, page, total),
            attribution=attribution(work, score),
            event=f"IMSLP {score['filename']} p{page}/{total}",
        )
        vision_store.insert_screened(db, record_id, recognition, context)
        try:
            workers.auto_vision(db, batch_id=batch_id, source_id=SOURCE_ID, record_id=record_id)
        except JobConflict:
            pass
        db.execute(
            "UPDATE batch_sources SET progress=LEAST(99,progress+1),updated_at=? WHERE batch_id=? AND source_id=?",
            (now(), batch_id, SOURCE_ID),
        )
    return "collected"


def load_work(title: str) -> dict | None:
    data = api({"action": "parse", "page": title, "prop": "wikitext", "format": "json"})
    if "error" in data:
        return None
    parsed = data["parse"]
    actual = parsed["title"]
    wikitext = parsed.get("wikitext", {}).get("*", "")
    files = parse_score_files(wikitext)
    score = pick_score(files)
    if not score:
        return {
            "title": actual,
            "composer": composer_of(actual),
            "url": f"https://imslp.org/wiki/{quote(actual.replace(' ', '_'))}",
            "score": None,
            "candidates": len(files),
        }
    info = file_info(score["filename"])
    score.update(info)
    return {
        "title": actual,
        "composer": composer_of(actual),
        "url": f"https://imslp.org/wiki/{quote(actual.replace(' ', '_'))}",
        "score": score,
        "candidates": len(files),
    }


def local_pdf(pdf_dir: Path, filename: str) -> Path | None:
    direct = pdf_dir / filename
    if direct.exists() and direct.stat().st_size > 8:
        return direct
    stem = Path(filename).stem.lower()
    for path in pdf_dir.glob("*.pdf"):
        if path.stem.lower() == stem or stem in path.stem.lower() or path.stem.lower() in stem:
            return path
    return None


def process_work(work: dict, out: Path, batch_id: str | None, args) -> dict:
    score = work["score"]
    result = {"title": work["title"], "file": score["filename"], "status": "", "pages": 0, "collected": 0}
    pdf_path = local_pdf(out / "pdfs", score["filename"])
    origin = "local"
    if pdf_path is None:
        dest = out / "pdfs" / score["filename"]
        status = download_pdf(score["url"], dest, args.max_pdf_mb * 1024 * 1024)
        if status in {"cached", "downloaded"}:
            pdf_path = dest
            origin = status
        else:
            result["status"] = status
            return result
    if pdf_path.read_bytes()[:4] != PDF_MAGIC:
        result["status"] = "not-pdf"
        return result

    pages = render_pages(pdf_path, args.dpi, args.max_pages, args.long_edge)
    result["pages"] = len(pages)
    page_dir = out / "pages" / slug(Path(score["filename"]).stem, "score")
    meta = {
        **work,
        "pdf": str(pdf_path),
        "origin": origin,
        "page_count": len(pages),
        "rendered_at": now(),
    }
    save_bytes(out / "meta" / f"{slug(work['title'], 'work')}.json", json.dumps(meta, ensure_ascii=False, indent=2).encode())
    for page, blob, width, height in pages:
        image_path = page_dir / f"p{page:03d}.png"
        save_bytes(image_path, blob)
        if not batch_id:
            result["collected"] += 1
            continue
        status = ingest_page(batch_id, work, score, page, len(pages), blob)
        if status == "collected":
            result["collected"] += 1
        result.setdefault("page_status", {})[str(page)] = f"{status}:{width}x{height}"
    result["status"] = "ok" if result["collected"] else "no-ingest"
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="采集 IMSLP 公版乐谱 PDF，按页拆图并写入工作台")
    parser.add_argument("--out", default=str(ROOT / "data" / "imslp"))
    parser.add_argument("--limit-works", type=int, default=8)
    parser.add_argument("--max-pages", type=int, default=40, help="单份 PDF 最多拆多少页，0 表示全部")
    parser.add_argument("--max-pdf-mb", type=int, default=12)
    parser.add_argument("--dpi", type=int, default=180)
    parser.add_argument("--long-edge", type=int, default=2400)
    parser.add_argument("--no-ingest", action="store_true", help="只缓存 PDF 与页图，不写入工作台")
    parser.add_argument("--works", default="", help="逗号分隔的 IMSLP 作品标题，覆盖默认目录")
    args = parser.parse_args()

    out = Path(args.out)
    (out / "pdfs").mkdir(parents=True, exist_ok=True)
    (out / "pages").mkdir(parents=True, exist_ok=True)
    (out / "meta").mkdir(parents=True, exist_ok=True)
    image_dir = bind_shared_images()
    titles = [item.strip() for item in args.works.split(",") if item.strip()] or SEED_WORKS
    titles = titles[: max(1, args.limit_works)]
    print(f"缓存目录 {out}\n工作台图片目录 {image_dir}\n计划作品 {len(titles)} 部", flush=True)

    counts: dict[str, int] = {}
    catalog: list[dict] = []
    ready: list[dict] = []
    results: list[dict] = []
    started = time.time()
    captcha_files: list[str] = []
    for title in titles:
        try:
            work = load_work(title)
        except Exception as exc:
            counts["lookup-error"] = counts.get("lookup-error", 0) + 1
            print(f"[{time.time()-started:6.0f}s] lookup-error {title}: {exc}", flush=True)
            continue
        if not work:
            counts["missing"] = counts.get("missing", 0) + 1
            print(f"[{time.time()-started:6.0f}s] missing {title}", flush=True)
            continue
        if not work["score"]:
            counts["no-pd-pdf"] = counts.get("no-pd-pdf", 0) + 1
            print(f"[{time.time()-started:6.0f}s] no-pd-pdf {work['title']}", flush=True)
            continue
        catalog.append(work)
        score = work["score"]
        pdf_path = local_pdf(out / "pdfs", score["filename"])
        if pdf_path is None:
            dest = out / "pdfs" / score["filename"]
            status = download_pdf(score["url"], dest, args.max_pdf_mb * 1024 * 1024)
            print(f"[{time.time()-started:6.0f}s] pdf:{status:12} {work['title']}  {score['filename']}", flush=True)
            if status in {"cached", "downloaded"}:
                ready.append(work)
            else:
                counts[status] = counts.get(status, 0) + 1
                if status == "captcha":
                    captcha_files.append(score["filename"])
            continue
        print(f"[{time.time()-started:6.0f}s] pdf:local       {work['title']}  {pdf_path.name}", flush=True)
        ready.append(work)

    batch_id = None
    if ready and not args.no_ingest:
        batch_id = start_batch()
        print(f"开始入库批次 {batch_id}，作品 {len(ready)} 部", flush=True)
    elif not ready:
        print("没有可拆页的 PDF，不创建工作台批次。", flush=True)

    for work in ready:
        result = process_work(work, out, batch_id, args)
        results.append(result)
        status = result["status"]
        counts[status] = counts.get(status, 0) + 1
        print(
            f"[{time.time()-started:6.0f}s] {status:12} {result['title']}  "
            f"{result['file']} pages={result['pages']} collected={result['collected']}",
            flush=True,
        )

    (out / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    collected_pages = sum(item.get("collected", 0) for item in results)
    detail = (
        f"IMSLP 公版乐谱按页入库 {collected_pages} 张。作品状态 {counts}。"
        f"缓存 {out / 'pdfs'} 与 {out / 'pages'}。清单 {out / 'catalog.json'}。"
    )
    if captcha_files:
        detail += (
            " IMSLP 对 PDF 下载启用了人机验证，未自动拉取："
            + ", ".join(captcha_files[:8])
            + "。请在浏览器通过验证后将同名 PDF 放到 data/imslp/pdfs/ 再运行本脚本。"
        )
    if batch_id:
        finish_batch(batch_id, detail, failed=collected_pages == 0)
    print(detail, flush=True)
    if captcha_files:
        print("需要手工保存的 PDF：", flush=True)
        for name in captcha_files:
            print(f"  https://imslp.org/wiki/File:{quote(name)}  ->  {out / 'pdfs' / name}", flush=True)
    print(f"用时 {time.time()-started:.0f}s", flush=True)


if __name__ == "__main__":
    main()
