"""Gallery read models shared by collection and the source catalog."""
import json

from .. import db as storage


def batch_details(db: storage.Transaction, batch_id: str, offset: int = 0) -> dict | None:
    job = db.execute("SELECT * FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()
    if not job:
        return None
    result = dict(job)
    result.pop("round_had_candidate")
    result.pop("search_page")
    counts = dict(db.execute("SELECT state,COUNT(*) FROM gallery_candidates WHERE batch_id=? GROUP BY state", (batch_id,)))
    productive_partial = db.execute("""SELECT COUNT(*) FROM gallery_candidates c JOIN batch_sources bs
        ON bs.batch_id=c.batch_id AND bs.source_id=c.source_id
        WHERE c.batch_id=? AND c.state='partial' AND bs.collected_count>0""", (batch_id,)).fetchone()[0]
    return {**result, "candidate_total": sum(counts.values()), "accepted_sources": counts.get("succeeded", 0) + productive_partial,
            "candidates": [dict(row) for row in db.execute("""SELECT url,origin_url,source_id,state,detail FROM gallery_candidates
                WHERE batch_id=? ORDER BY ordinal LIMIT 100 OFFSET ?""", (batch_id, max(0, offset)))]}


def source_summaries(db: storage.Transaction, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    rows = db.execute(f"""SELECT g.*,
        EXISTS(SELECT 1 FROM batch_sources bs WHERE bs.source_id=g.source_id AND bs.status IN ('queued','running')) AS active
        FROM gallery_sources g WHERE g.source_id IN ({','.join('?' for _ in ids)})""", ids).fetchall()
    result = {}
    for row in rows:
        item = dict(row)
        item.pop("cursor")
        item["validation"] = json.loads(item.pop("validation_json"))
        result[row["source_id"]] = item
    return result
