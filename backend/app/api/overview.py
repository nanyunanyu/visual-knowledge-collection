import shutil

from .. import config as config_store
from .. import db as storage
from .. import prompts
from ..collection import sandbox, search

def health():
    return {"ok": True, "model_configured": config_store._public_profile("vision")["configured"],
            "agent_configured": config_store._public_profile("agent")["configured"]}

def config():
    return {"agent": config_store._public_profile("agent"), "vision": config_store._public_profile("vision"),
            "audit": config_store._public_profile("audit"),
            "codex_cli_available": shutil.which("codex") is not None,
            "sandbox_configured": sandbox.is_configured(),
            "sandbox_available": sandbox.is_available(),
            "collector": config_store._collector_options(), "discovery": search.config(),
            "prompts": prompts.get_prompts()}

def dashboard():
    with storage.connect() as db:
        total = db.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        batches = db.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
        statuses = {r[0]: r[1] for r in db.execute("SELECT status,COUNT(*) FROM records GROUP BY status")}
        quality_review = db.execute("SELECT COUNT(*) FROM records WHERE quality='review'").fetchone()[0]
        missing_license = db.execute("SELECT COUNT(*) FROM provenance WHERE verified=0 OR license=''").fetchone()[0]
        disciplines = db.execute("SELECT COUNT(DISTINCT discipline) FROM records").fetchone()[0]
        recent = db.execute("SELECT id,name,status,created_at,source_name FROM batches WHERE archived_at='' ORDER BY created_at DESC LIMIT 8").fetchall()
        distribution = db.execute("SELECT discipline,COUNT(*) AS count FROM records GROUP BY discipline ORDER BY count DESC LIMIT 8").fetchall()
        model_calls, model_tokens = db.execute("SELECT COUNT(*),COALESCE(SUM(input_tokens+output_tokens),0) FROM model_usage").fetchone()
    return {"records": total, "batches": batches, "statuses": statuses,
            "quality_review": quality_review, "missing_license": missing_license,
            "model_calls": model_calls, "model_tokens": model_tokens,
            "disciplines": disciplines, "recent": [storage.row_dict(r) for r in recent],
            "distribution": [storage.row_dict(r) for r in distribution]}


