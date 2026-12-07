from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .infrastructure.database import ROOT, Row, Transaction, connect

DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data")).resolve()
IMAGE_DIR = DATA_DIR / "images"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db() -> None:
    """Repair interrupted legacy work explicitly; never called during API startup."""
    from .collection.runs import recover_legacy_jobs

    with connect() as db:
        # Register hashes already present so new batches deduplicate against imported and earlier records.
        db.execute("""INSERT INTO image_hashes(sha256,record_id,first_batch_id,first_source_id,first_source_url,created_at)
            SELECT r.image_sha256,r.id,r.batch_id,COALESCE(p.source_id,''),COALESCE(p.source_url,''),r.created_at
            FROM records r LEFT JOIN provenance p ON p.record_id=r.id
            WHERE r.image_sha256!='' ORDER BY r.created_at,r.id ON CONFLICT DO NOTHING""")
        db.execute("""INSERT INTO record_vision(record_id,automatic)
            SELECT r.id,1 FROM records r WHERE r.knowledge_point='待生成' AND r.status='pending' AND r.quality!='reject'
            AND EXISTS (SELECT 1 FROM events e WHERE e.record_id=r.id AND e.action='collected')
            AND NOT EXISTS (SELECT 1 FROM events e WHERE e.record_id=r.id AND e.action IN ('edited','reviewed')) ON CONFLICT DO NOTHING""")
        # Single-process workers never resume paid requests automatically after restart.
        db.execute("""UPDATE record_vision SET
            relevance=CASE WHEN active_stage='recognition' THEN 'failed' ELSE relevance END,
            generation=CASE WHEN active_stage='generation' THEN 'failed' ELSE generation END,
            audit_status=CASE WHEN active_stage='audit' THEN 'failed' ELSE audit_status END,
            active_stage='',active_job_id=NULL,error='服务重启中断了 AI 请求，可手动补跑' WHERE active_stage!=''""")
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

        recover_legacy_jobs(db)


def row_dict(row: Row) -> dict[str, Any]:
    return dict(row)


def image_target_reached(db: Transaction, batch_id: str) -> bool:
    """True when this batch has stored enough accepted images. Zero means no limit."""
    row = db.execute("SELECT target_images FROM batches WHERE id=?", (batch_id,)).fetchone()
    target = row[0] if row else 0
    if not target:
        return False
    collected = db.execute("SELECT COALESCE(SUM(collected_count),0) FROM batch_sources WHERE batch_id=?", (batch_id,)).fetchone()[0]
    return collected >= target
