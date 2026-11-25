"""Gallery read models and script adapter persistence shared by collection and the source catalog."""
import json

from pydantic import BaseModel, Field

from .. import db as storage
from ..errors import BusinessError


class AdapterToggleInput(BaseModel):
    enabled: bool
    reason: str = Field(default="", max_length=500)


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
    return {
        **result,
        "candidate_total": sum(counts.values()),
        "accepted_sources": counts.get("succeeded", 0) + productive_partial,
        "candidates": [
            dict(row)
            for row in db.execute(
                """SELECT url,origin_url,source_id,state,detail FROM gallery_candidates
                WHERE batch_id=? ORDER BY ordinal LIMIT 100 OFFSET ?""",
                (batch_id, max(0, offset)),
            )
        ],
    }


def source_summaries(db: storage.Transaction, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    rows = db.execute(
        f"""SELECT g.*,
        EXISTS(SELECT 1 FROM batch_sources bs WHERE bs.source_id=g.source_id AND bs.status IN ('queued','running')) AS active,
        a.kind AS adapter_kind, a.enabled AS adapter_enabled, a.strategy_summary AS adapter_summary
        FROM gallery_sources g
        LEFT JOIN gallery_adapters a ON a.source_id=g.source_id AND a.version=g.adapter_version
        WHERE g.source_id IN ({','.join('?' for _ in ids)})""",
        ids,
    ).fetchall()
    result = {}
    for row in rows:
        item = dict(row)
        item.pop("cursor")
        item["validation"] = json.loads(item.pop("validation_json"))
        item["adapter_enabled"] = True if item.get("adapter_enabled") is None else bool(item["adapter_enabled"])
        result[row["source_id"]] = item
    return result


def get_source_adapter(source_id: str) -> dict:
    with storage.connect() as db:
        source = db.execute("SELECT id,name,url FROM sources WHERE id=? AND deleted_at=''", (source_id,)).fetchone()
        if not source:
            raise BusinessError(404, "来源不存在")
        gallery = db.execute(
            "SELECT source_id,state,adapter_version,canonical_url FROM gallery_sources WHERE source_id=?",
            (source_id,),
        ).fetchone()
        rows = db.execute(
            """SELECT version,kind,script_code,script_sha256,strategy_summary,enabled,disabled_reason,rule,created_at
            FROM gallery_adapters WHERE source_id=? ORDER BY version DESC LIMIT 20""",
            (source_id,),
        ).fetchall()
    versions = []
    for row in rows:
        item = dict(row)
        item["enabled"] = bool(item["enabled"])
        try:
            item["rule"] = json.loads(item["rule"]) if item["rule"] else {}
        except ValueError:
            item["rule"] = {}
        versions.append(item)
    current = next((v for v in versions if gallery and v["version"] == gallery["adapter_version"]), versions[0] if versions else None)
    return {
        "source_id": source["id"],
        "source_name": source["name"],
        "source_url": source["url"],
        "gallery_state": gallery["state"] if gallery else "none",
        "adapter_version": gallery["adapter_version"] if gallery else 0,
        "current": current,
        "versions": versions,
    }


def toggle_source_adapter(source_id: str, payload: AdapterToggleInput) -> dict:
    with storage.connect() as db:
        db.lock("gallery-schedule", f"source:{source_id}")
        gallery = db.execute(
            "SELECT adapter_version,state FROM gallery_sources WHERE source_id=?",
            (source_id,),
        ).fetchone()
        if not gallery or not gallery["adapter_version"]:
            raise BusinessError(409, "该来源尚未生成采集适配器脚本")
        reason = payload.reason.strip() if not payload.enabled else ""
        updated = db.execute(
            "UPDATE gallery_adapters SET enabled=?,disabled_reason=? WHERE source_id=? AND version=?",
            (int(payload.enabled), reason, source_id, gallery["adapter_version"]),
        ).rowcount
        if not updated:
            raise BusinessError(404, "未找到当前版本的适配器记录")
        if not payload.enabled:
            db.execute("UPDATE gallery_sources SET paused=1 WHERE source_id=?", (source_id,))
    return {"ok": True, "source_id": source_id, "version": gallery["adapter_version"], "enabled": payload.enabled, "disabled_reason": reason}
