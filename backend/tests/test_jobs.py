"""Regression cases for the PostgreSQL job controller and the v1 resource."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from app import db, workers
from app.jobs import repository, service
from test_app import _collected_vision_record, client, vision_provider


def test_expired_paid_attempt_is_fenced_and_only_repairs_its_own_record(isolated_collector_db):
    _collected_vision_record("job-record")
    _collected_vision_record("other-record")
    with db.connect() as connection:
        job_id = workers.auto_vision(connection, batch_id="vision-batch", source_id="test", record_id="job-record")
    claimed = repository.claim(job_id)
    assert claimed and repository.claim(job_id) is None
    with db.connect() as connection:
        connection.execute("UPDATE record_vision SET active_stage='generation',active_job_id=? WHERE record_id='job-record'", (job_id,))
        connection.execute("UPDATE record_vision SET active_stage='generation',active_job_id='other-job' WHERE record_id='other-record'")
        connection.execute("UPDATE jobs SET external_call=true,lease_until=clock_timestamp()-interval '1 second' WHERE id=?", (job_id,))
    service._recover_expired()
    service.execute(job_id, heartbeat=False)
    assert repository.get(job_id)["status"] == "failed"
    token = repository.current_attempt.set((job_id, claimed["attempt"]))
    try:
        with pytest.raises(repository.LeaseLost), db.connect() as connection:
            connection.execute("UPDATE records SET description='stale' WHERE id='job-record'")
    finally:
        repository.current_attempt.reset(token)
    with db.connect() as connection:
        assert connection.execute("SELECT generation,active_stage FROM record_vision WHERE record_id='job-record'").fetchone()[0] == "failed"
        assert connection.execute("SELECT active_stage FROM record_vision WHERE record_id='other-record'").fetchone()[0] == "generation"
        assert connection.execute("SELECT description FROM records WHERE id='job-record'").fetchone()[0] != "stale"


def test_gallery_republish_after_lease_expiration_without_paid_call(isolated_collector_db):
    batch_id = uuid4().hex
    with db.connect() as connection:
        connection.execute("INSERT INTO batches(id,name,created_at,status) VALUES(?,?,?,'running')", (batch_id, "gallery", db.now()))
        connection.execute("INSERT INTO gallery_jobs(batch_id,kind,state) VALUES(?,'discovery','running')", (batch_id,))
        job_id = workers.gallery(connection, batch_id)
    first = repository.claim(job_id)
    with db.connect() as connection:
        connection.execute("UPDATE jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE id=?", (job_id,))
    published = []
    service.maintain(lambda *item: published.append(item))
    assert published == [(job_id, "collection")]
    with db.connect() as connection:
        assert connection.execute("SELECT state FROM gallery_jobs WHERE batch_id=?", (batch_id,)).fetchone()[0] == "queued"
    next_attempt = repository.claim(job_id)
    assert next_attempt["attempt"] == first["attempt"] + 1
    assert not repository.renew(job_id, first["attempt"])


def test_v1_vision_duplicate_delivery_and_cancel(isolated_collector_db, vision_provider, monkeypatch):
    import app.workers

    _collected_vision_record("job-record")
    # Do not use the historical test suite's synchronous single-vision dispatcher.
    monkeypatch.setattr(app.workers, "submit", repository.submit)
    created = client.post("/api/v1/records/job-record/generate")
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    assert client.post("/api/v1/records/job-record/generate").status_code == 409
    assert client.get(f"/api/v1/jobs/{job_id}").json()["status"] == "queued"
    assert client.post(f"/api/v1/jobs/{job_id}/cancel").status_code == 200
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(service.execute, [job_id, job_id]))
    assert client.get(f"/api/v1/jobs/{job_id}").json()["status"] == "cancelled"
    assert client.get("/api/v1/jobs?record_id=job-record").json()["total"] == 1
    assert client.get("/api/v1/jobs/summary").json() == {"cancelled": 1}
