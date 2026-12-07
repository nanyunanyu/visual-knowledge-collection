import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url


@contextmanager
def test_schema(revision="head"):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.fail("Set TEST_DATABASE_URL to a dedicated PostgreSQL test database")
    url = make_url(url).set(drivername="postgresql+psycopg")
    schema = "test_" + uuid4().hex
    administrator = create_engine(url)
    with administrator.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    isolated = url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = isolated
    try:
        command.upgrade(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision)
        yield
    finally:
        from app.infrastructure.database import engine
        engine().dispose()
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        with administrator.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        administrator.dispose()


@pytest.fixture(scope="session", autouse=True)
def default_db():
    with test_schema():
        yield


@pytest.fixture
def isolated_collector_db(monkeypatch, tmp_path):
    from app import db

    monkeypatch.setattr(db, "IMAGE_DIR", tmp_path)
    with test_schema():
        yield


def unpatched_thread(*args, **kwargs):
    pass


@pytest.fixture(autouse=True)
def legacy_test_dispatch(monkeypatch):
    """Drive the real job runner at the old tests' deterministic execution points."""
    from app import workers
    from app.infrastructure.database import Transaction
    from app.jobs import service

    monkeypatch.setattr(workers, "threading", SimpleNamespace(Thread=unpatched_thread), raising=False)
    original_submit = workers.submit
    original_commit = Transaction.commit

    def submit(connection, kind, **fields):
        job_id = original_submit(connection, kind, **fields)
        if kind.startswith("gallery_") or kind == "vision_auto":
            return job_id
        if not hasattr(connection, "test_jobs"):
            connection.test_jobs = []
        connection.test_jobs.append((job_id, kind))
        return job_id

    def commit(connection):
        original_commit(connection)
        queued = getattr(connection, "test_jobs", [])
        connection.test_jobs = []
        for job_id, kind in queued:
            factory = workers.threading.Thread
            def run(id=job_id):
                return service.execute(id, heartbeat=False)
            if kind in ("vision_single", "vision_audit_single"):
                run()
            elif factory is not unpatched_thread:
                factory(target=run, args=(job_id,), daemon=True).start()

    monkeypatch.setattr(workers, "submit", submit)
    monkeypatch.setattr(Transaction, "commit", commit)
