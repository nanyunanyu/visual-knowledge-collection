"""PostgreSQL connection and transaction boundaries shared by repositories."""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[3]
load_dotenv(ROOT / "backend" / ".env")


def database_url():
    value = os.getenv("DATABASE_URL")
    if not value:
        raise RuntimeError("DATABASE_URL is required; see backend/.env.example")
    url = make_url(value)
    if url.get_backend_name() != "postgresql":
        raise RuntimeError("DATABASE_URL must use PostgreSQL")
    return url.set(drivername="postgresql+psycopg")


@lru_cache(maxsize=16)
def _engine(pid, url):
    # Include the PID so a prefork child never checks out an inherited connection.
    return create_engine(url, pool_pre_ping=True, pool_size=4, max_overflow=4, pool_timeout=10)


def engine():
    return _engine(os.getpid(), database_url())


_POSITIONAL = re.compile(r"\?")


@lru_cache(maxsize=512)
def _statement(sql):
    names = []

    def bind(_match):
        name = f"p{len(names)}"
        names.append(name)
        return ":" + name

    return text(_POSITIONAL.sub(bind, sql)), names


class Result:
    """Rows support both positional access and named columns."""

    def __init__(self, cursor):
        self.cursor = cursor
        self.rowcount = cursor.rowcount

    def __iter__(self):
        return (Row(row) for row in self.cursor)

    def fetchone(self):
        row = self.cursor.fetchone()
        return Row(row) if row is not None else None

    def fetchall(self):
        return list(self)


class Row:
    def __init__(self, row):
        self._row = row

    def keys(self):
        return self._row._mapping.keys()

    def __getitem__(self, key):
        return self._row._mapping[key] if isinstance(key, str) else self._row[key]

    def __iter__(self):
        return iter(self._row)

    def __len__(self):
        return len(self._row)

    def __bool__(self):
        return bool(len(self))


class Transaction:
    def __init__(self, connection):
        self.connection = connection
        self.cleanup = []

    def execute(self, sql, params=()):
        statement, names = _statement(sql)
        values = params if isinstance(params, Mapping) else dict(zip(names, params, strict=True))
        return Result(self.connection.execute(statement, values))

    def executemany(self, sql, params):
        statement, names = _statement(sql)
        rows = [dict(zip(names, row, strict=True)) for row in params]
        if rows:
            return Result(self.connection.execute(statement, rows))

    def lock(self, *keys: str):
        for key in sorted(set(keys)):
            self.connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})

    def on_rollback(self, callback):
        self.cleanup.append(callback)

    def commit(self):
        if self.connection.in_transaction():
            from ..jobs.repository import verify_lease

            verify_lease(self.connection)
        self.connection.commit()
        self.cleanup.clear()

    def rollback(self):
        try:
            self.connection.rollback()
        finally:
            for callback in reversed(self.cleanup):
                callback()
            self.cleanup.clear()


@contextmanager
def connect():
    with engine().connect() as connection:
        transaction = Transaction(connection)
        try:
            yield transaction
            transaction.commit()
        except BaseException:
            transaction.rollback()
            raise
