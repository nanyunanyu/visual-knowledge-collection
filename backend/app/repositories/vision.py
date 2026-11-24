"""Storage operations shared by vision processing and record review."""
import json

from .. import constants, db as storage


def insert_screened(db, record_id: str, result: dict, context: dict) -> None:
    db.execute("""INSERT INTO record_vision(record_id,automatic,relevance,reason,subject,image_type,standard_version,target_context)
        VALUES(?,1,'related',?,?,?,?,?)""", (record_id, result["reason"], result["subject"], result["image_type"],
                                             constants.VISION_STANDARD, json.dumps(context, ensure_ascii=False)))

def get(db: storage.Transaction, record_id: str):
    return db.execute(f"""SELECT v.*,r.batch_id,r.stored_file,{constants.VISION_STATE} AS vision_state,
        ({constants.VISION_AUTO_ELIGIBLE}) AS eligible,({constants.LEGACY_RECHECK_ELIGIBLE}) AS recheck_eligible,COALESCE((SELECT MAX(e.id) FROM events e
            WHERE e.record_id=r.id AND e.action IN ('edited','reviewed')),0) AS revision
        FROM record_vision v JOIN records r ON r.id=v.record_id WHERE r.id=?""", (record_id,)).fetchone()
