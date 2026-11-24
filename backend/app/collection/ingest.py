"""Persist an accepted collection image and its audit trail in one transaction."""
from .. import db
from ..records import service as records
from ..infrastructure import images


def duplicate(transaction, *, digest, batch_id, source_id, source_url, record_id):
    transaction.execute("""INSERT INTO image_observations
        (sha256,batch_id,source_id,image_url,outcome,first_record_id,created_at)
        VALUES(?,?,?,?,'duplicate',?,?)""", (digest, batch_id, source_id, source_url, record_id, db.now()))
    transaction.execute("""UPDATE batch_sources SET duplicate_count=duplicate_count+1
        WHERE batch_id=? AND source_id=?""", (batch_id, source_id))


def store(transaction, *, batch_id, source_id, source_url, source_name, license_name,
          record_id, filename, blob, digest, quality, quality_note, discipline, subject,
          image_type, description, event, attribution=""):
    timestamp = db.now()
    stored = f"{batch_id}_{record_id}_{filename}"
    images.store(transaction, db.IMAGE_DIR / stored, blob)
    transaction.execute("""INSERT INTO records(id,batch_id,file,stored_file,discipline,subfield,image_type,
        knowledge_point,description,image_sha256,status,quality,quality_note,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,'待生成',?,?,'pending',?,?,?,?)""",
        (record_id, batch_id, filename, stored, discipline, subject, image_type, description,
         digest, quality, quality_note, timestamp, timestamp))
    transaction.execute("""INSERT INTO provenance(record_id,source_url,source_name,source_id,license,attribution,
        usage_scope,verified) VALUES(?,?,?,?,?,?,'internal_research',0)""",
        (record_id, source_url, source_name, source_id, license_name, attribution))
    transaction.execute("""INSERT INTO image_hashes(sha256,record_id,first_batch_id,first_source_id,
        first_source_url,created_at) VALUES(?,?,?,?,?,?)""", (digest, record_id, batch_id, source_id, source_url, timestamp))
    transaction.execute("""INSERT INTO image_observations(sha256,batch_id,source_id,image_url,outcome,record_id,created_at)
        VALUES(?,?,?,?,'collected',?,?)""", (digest, batch_id, source_id, source_url, record_id, timestamp))
    transaction.execute("""UPDATE batch_sources SET collected_count=collected_count+1,collected_bytes=collected_bytes+?
        WHERE batch_id=? AND source_id=?""", (len(blob), batch_id, source_id))
    records.log_event(transaction, record_id, "collected", event)
