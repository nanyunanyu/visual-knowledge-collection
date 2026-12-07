"""Storage operations shared by vision processing and record review."""
import hashlib
import json

from .. import constants, db as storage


def annotation_hash(discipline: str, subfield: str, image_type: str, knowledge_point: str, description: str) -> str:
    payload = [discipline.strip(), subfield.strip(), image_type.strip(), knowledge_point.strip(), description.strip()]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()


def decode_issues(raw: str) -> list[dict[str, str]]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    items: list[dict[str, str]] = []
    for entry in parsed:
        if isinstance(entry, dict) and str(entry.get("detail") or "").strip():
            items.append({
                "category": str(entry.get("category") or "阻断项").strip()[:60],
                "detail": str(entry.get("detail") or "").strip()[:500],
            })
        elif isinstance(entry, str) and entry.strip():
            items.append({"category": "阻断项", "detail": entry.strip()[:500]})
    return items


def insert_screened(db, record_id: str, result: dict, context: dict) -> None:
    db.execute("""INSERT INTO record_vision(record_id,automatic,relevance,reason,subject,image_type,standard_version,target_context)
        VALUES(?,1,'related',?,?,?,?,?)""", (record_id, result["reason"], result["subject"], result["image_type"],
                                             constants.VISION_STANDARD, json.dumps(context, ensure_ascii=False)))

def get(db: storage.Transaction, record_id: str):
    return db.execute(f"""SELECT v.*,r.batch_id,r.stored_file,r.discipline,r.subfield,r.image_type AS record_image_type,
        r.knowledge_point,r.description,{constants.VISION_STATE} AS vision_state,
        {constants.AUDIT_STATUS} AS effective_audit_status,
        ({constants.VISION_AUTO_ELIGIBLE}) AS eligible,({constants.LEGACY_RECHECK_ELIGIBLE}) AS recheck_eligible,COALESCE((SELECT MAX(e.id) FROM events e
            WHERE e.record_id=r.id AND e.action IN ('edited','reviewed')),0) AS revision
        FROM record_vision v JOIN records r ON r.id=v.record_id WHERE r.id=?""", (record_id,)).fetchone()
