from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / "backend" / ".env")
DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data")).resolve()
IMAGE_DIR = DATA_DIR / "images"
DB_PATH = DATA_DIR / "app.db"
DATA_DIR.mkdir(parents=True, exist_ok=True)
IMAGE_DIR.mkdir(parents=True, exist_ok=True)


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
            status TEXT NOT NULL, created_at TEXT NOT NULL, stage TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS record_vision (
            record_id TEXT PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
            automatic INTEGER NOT NULL DEFAULT 0,
            relevance TEXT NOT NULL DEFAULT 'pending', generation TEXT NOT NULL DEFAULT 'pending',
            active_stage TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '', image_type TEXT NOT NULL DEFAULT '',
            suggestion_json TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS batch_vision_jobs (
            batch_id TEXT PRIMARY KEY REFERENCES batches(id) ON DELETE CASCADE,
            status TEXT NOT NULL, total INTEGER NOT NULL, processed INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS review_vision_job (
            slot INTEGER PRIMARY KEY CHECK (slot=1), id TEXT NOT NULL, status TEXT NOT NULL,
            total INTEGER NOT NULL, processed INTEGER NOT NULL DEFAULT 0,
            generated INTEGER NOT NULL DEFAULT 0, unrelated INTEGER NOT NULL DEFAULT 0,
            uncertain INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
            skipped INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS review_vision_queue (
            record_id TEXT PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
            batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS review_vision_queue_batch ON review_vision_queue(batch_id);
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
        CREATE INDEX IF NOT EXISTS events_record_action ON events(record_id, action, id);
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(records)")}
        if "image_sha256" not in columns:
            db.execute("ALTER TABLE records ADD COLUMN image_sha256 TEXT NOT NULL DEFAULT ''")
        if "stage" not in {row[1] for row in db.execute("PRAGMA table_info(model_usage)")}:
            db.execute("ALTER TABLE model_usage ADD COLUMN stage TEXT NOT NULL DEFAULT ''")
        vision_columns = {row[1] for row in db.execute("PRAGMA table_info(record_vision)")}
        if "standard_version" not in vision_columns:
            db.execute("ALTER TABLE record_vision ADD COLUMN standard_version INTEGER NOT NULL DEFAULT 0")
        if "target_context" not in vision_columns:
            db.execute("ALTER TABLE record_vision ADD COLUMN target_context TEXT NOT NULL DEFAULT '{}'")
        if "kind" not in {row[1] for row in db.execute("PRAGMA table_info(batch_vision_jobs)")}:
            db.execute("ALTER TABLE batch_vision_jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'retry'")
        source_columns = {row[1] for row in db.execute("PRAGMA table_info(batch_sources)")}
        if "collected_bytes" not in source_columns:
            db.execute("ALTER TABLE batch_sources ADD COLUMN collected_bytes INTEGER NOT NULL DEFAULT 0")
        for column in ("collected_count", "duplicate_count"):
            if column not in source_columns:
                db.execute(f"ALTER TABLE batch_sources ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        batch_columns = {row[1] for row in db.execute("PRAGMA table_info(batches)")}
        if "target_images" not in batch_columns:
            db.execute("ALTER TABLE batches ADD COLUMN target_images INTEGER NOT NULL DEFAULT 0")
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
        db.execute("""INSERT OR IGNORE INTO record_vision(record_id,automatic)
            SELECT r.id,1 FROM records r WHERE r.knowledge_point='待生成' AND r.status='pending' AND r.quality!='reject'
            AND EXISTS (SELECT 1 FROM events e WHERE e.record_id=r.id AND e.action='collected')
            AND NOT EXISTS (SELECT 1 FROM events e WHERE e.record_id=r.id AND e.action IN ('edited','reviewed'))""")
        # Single-process workers never resume paid requests automatically after restart.
        db.execute("""UPDATE record_vision SET
            relevance=CASE WHEN active_stage='recognition' THEN 'failed' ELSE relevance END,
            generation=CASE WHEN active_stage='generation' THEN 'failed' ELSE generation END,
            active_stage='',error='服务重启中断了 AI 请求，可手动补跑' WHERE active_stage!=''""")
        db.execute("""UPDATE batch_vision_jobs SET status='failed',error='服务重启中断了 AI 补跑'
            WHERE status='running'""")
        db.execute("""UPDATE review_vision_job SET status='failed',error='服务重启中断了批量 AI 处理'
            WHERE status='running'""")
        db.execute("DELETE FROM review_vision_queue")
        db.execute("""UPDATE batch_sources SET stage='complete',status='succeeded',progress=100,updated_at=?
            WHERE stage='vision' AND status='running'""", (now(),))
        db.execute("""UPDATE batch_sources SET status='failed',error='服务重启中断了来源采集',updated_at=?
            WHERE status IN ('queued','running')""", (now(),))
        db.execute("""UPDATE batches SET status=CASE WHEN EXISTS (
                SELECT 1 FROM batch_sources WHERE batch_id=batches.id AND status='failed'
            ) THEN 'completed_with_errors' ELSE 'completed' END
            WHERE status IN ('queued','running')""")

        from . import discovery
        discovery.init_db(db)

def row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def image_target_reached(db: sqlite3.Connection, batch_id: str) -> bool:
    """True when this batch has stored enough accepted images. Zero means no limit."""
    row = db.execute("SELECT target_images FROM batches WHERE id=?", (batch_id,)).fetchone()
    target = row[0] if row else 0
    if not target:
        return False
    collected = db.execute("SELECT COALESCE(SUM(collected_count),0) FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()[0]
    return collected >= target
