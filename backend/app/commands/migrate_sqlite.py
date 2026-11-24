"""One-time import of a legacy SQLite snapshot into an empty migrated PostgreSQL database."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import MetaData, func, select, text

from app.infrastructure.database import engine

TABLES = (
    "app_settings", "batches", "sources", "records", "provenance", "events", "model_usage",
    "record_vision", "batch_vision_jobs", "review_vision_job", "review_vision_queue",
    "batch_sources", "batch_events", "image_hashes", "image_observations", "gallery_sources",
    "gallery_aliases", "gallery_adapters", "gallery_jobs", "gallery_candidates", "gallery_seen",
    "gallery_scan_pages",
)


def snapshot(source: Path, destination: Path) -> None:
    with destination.open("xb"):
        pass
    try:
        with sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True) as original, sqlite3.connect(destination) as copy:
            original.backup(copy)
    except Exception:
        destination.unlink(missing_ok=True)
        raise


def validate_files(legacy, tables, data_dir):
    if "records" in tables:
        for (filename,) in legacy.execute("SELECT stored_file FROM records"):
            if Path(filename).name != filename or not (data_dir / "images" / filename).is_file():
                raise ValueError(f"Missing or invalid record image: {filename}")
    if "app_settings" in tables:
        tokens = list(legacy.execute("SELECT key,value FROM app_settings WHERE substr(key, -11) = '_ciphertext' OR key LIKE 'collector.creds.%'"))
        if tokens:
            cipher = Fernet((data_dir / ".secrets" / "provider.key").read_bytes())
            for key, token in tokens:
                try:
                    cipher.decrypt(token.encode())
                except InvalidToken as error:
                    raise ValueError(f"Cannot decrypt legacy setting {key}") from error


def migrate(source: Path, data_dir: Path, *, dry_run=False):
    with sqlite3.connect(f"{source.as_uri()}?mode=ro&immutable=1", uri=True) as legacy:
        if legacy.execute("PRAGMA quick_check").fetchall() != [("ok",)] or legacy.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Legacy SQLite backup failed integrity checks")
        tables = {row[0] for row in legacy.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if not {"batches", "sources", "records"} <= tables or tables - set(TABLES):
            raise ValueError(f"Unrecognized SQLite schema. Unexpected tables: {sorted(tables - set(TABLES))}")
        validate_files(legacy, tables, data_dir)
        with source.open("rb") as snapshot_file:
            fingerprint = hashlib.file_digest(snapshot_file, "sha256").hexdigest()
        counts = {}
        with engine().connect() as connection, connection.begin() as transaction:
            connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('sqlite-import', 0))"))
            metadata = MetaData()
            metadata.reflect(connection, only=[*TABLES, "sqlite_import_receipt"])
            receipt = metadata.tables["sqlite_import_receipt"]
            previous = connection.execute(select(receipt)).mappings().first()
            if previous:
                if previous["fingerprint"] != fingerprint:
                    raise ValueError("Target already contains data from another SQLite snapshot")
                return {"status": "already_imported", "rows": previous["counts"]}
            for name in TABLES:
                table = metadata.tables[name]
                if connection.execute(select(func.count()).select_from(table)).scalar_one():
                    raise ValueError(f"Target table is not empty: {name}")
                if name not in tables:
                    continue
                cursor = legacy.execute(f'SELECT * FROM "{name}" ORDER BY rowid')
                names = [column[0] for column in cursor.description]
                if set(names) - set(table.columns.keys()):
                    raise ValueError(f"Unknown columns in {name}")
                counts[name] = 0
                while rows := cursor.fetchmany(500):
                    connection.execute(table.insert(), [dict(zip(names, row, strict=True)) for row in rows])
                    counts[name] += len(rows)
                columns = [table.c[column] for column in names]
                order = [table.c.ordinal] if "ordinal" in table.c else list(table.primary_key.columns)
                cursor = legacy.execute(f'SELECT * FROM "{name}" ORDER BY ' + (
                    'rowid' if "ordinal" in table.c else ', '.join(f'"{column.name}" COLLATE BINARY' for column in order)
                ))
                # Compare actual content (including primary keys and ciphertext), independently of database collation.
                actual = connection.execute(select(*columns).order_by(*order))
                if (list(cursor) != [tuple(row) for row in actual] if "ordinal" in table.c else
                        sorted(map(repr, cursor)) != sorted(repr(tuple(row)) for row in actual)):
                    raise ValueError(f"Target data verification failed: {name}")
                for column in table.columns:
                    if column.identity and column.name in names:
                        sequence = connection.scalar(text("SELECT pg_get_serial_sequence(:relation,:key)"), {"relation":name, "key":column.name})
                        maximum = connection.scalar(select(func.max(column)))
                        if maximum is not None:
                            connection.execute(text("SELECT setval(CAST(:sequence AS regclass), :maximum, true)"), {"sequence":sequence, "maximum":maximum})
            if dry_run:
                transaction.rollback()
            else:
                connection.execute(receipt.insert().values(singleton=1, fingerprint=fingerprint, counts=counts))
        return {"status": "validated" if dry_run else "imported", "rows": counts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--backup-from", type=Path, help="Create an immutable snapshot at the given snapshot path")
    parser.add_argument("--backup-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    source = args.snapshot.resolve()
    if args.backup_from:
        snapshot(args.backup_from.resolve(), source)
    if args.backup_only:
        if not args.backup_from:
            parser.error("--backup-only requires --backup-from")
        return
    print(json.dumps(migrate(source, args.data_dir.resolve(), dry_run=args.dry_run), ensure_ascii=False))


if __name__ == "__main__":
    main()
