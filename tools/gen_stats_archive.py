# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later
# /// script
# requires-python = ">=3.12"
# dependencies = ["psycopg2-binary>=2.9", "pyarrow>=19"]
# ///

"""Rotate, export, verify, release or restore generation statistics using libpq connection settings."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from time import monotonic

import psycopg2
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg2 import sql
from psycopg2.extras import execute_values

TABLES = (
    "text_gen_stats",
    "image_gen_stats",
    "image_gen_stats_post_processors",
    "image_gen_stats_loras",
    "image_gen_stats_tis",
    "image_gen_stats_controlnet",
)
ROWS = 32768
TYPES = {
    "int2": pa.int16(),
    "int4": pa.int32(),
    "int8": pa.int64(),
    "timestamp": pa.timestamp("us"),
    "bool": pa.bool_(),
    "text": pa.string(),
    "varchar": pa.string(),
    "uuid": pa.string(),
}


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sync(path: Path) -> None:
    if path.is_dir() and os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY if os.name != "nt" else os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def schema(cur, table: str) -> pa.Schema:
    cur.execute(
        """SELECT a.attname, t.typname, t.typtype, format_type(a.atttypid, a.atttypmod), a.attnotnull
           FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
           WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum""",
        (table,),
    )
    return pa.schema(
        [
            pa.field(name, pa.string() if kind == "e" else TYPES[typ], nullable=not required, metadata={"postgres": declared})
            for name, typ, kind, declared, required in cur.fetchall()
        ]
    )


def read_rows(cur, table: str, columns: pa.Schema):
    with cur.connection.cursor(name="archive_scan") as scan:
        fields = sql.SQL(", ").join(
            sql.Identifier(field.name) + (sql.SQL("::text") if field.metadata[b"postgres"] == b"uuid" else sql.SQL("")) for field in columns
        )
        scan.execute(sql.SQL("SELECT {} FROM {} ORDER BY id").format(fields, sql.Identifier(table)))
        while rows := scan.fetchmany(ROWS):
            arrays = [pa.array(values, type=field.type) for field, values in zip(columns, zip(*rows, strict=True), strict=True)]
            yield pa.RecordBatch.from_arrays(arrays, schema=columns)


def export(cur, directory: Path, batch: str) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    files = {}
    for table in TABLES:
        source = table + "_frozen"
        columns = schema(cur, source)
        path = directory / f"{table}.parquet"
        count = 0
        with pq.ParquetWriter(path, columns, compression="zstd", version="2.6") as writer:
            for block in read_rows(cur, source, columns):
                writer.write_batch(block)
                count += block.num_rows
        sync(path)
        files[table] = {"rows": count, "bytes": path.stat().st_size, "sha256": digest(path)}
        print(table, files[table], flush=True)
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps({"version": 1, "batch": batch, "files": files}, indent=2), encoding="utf-8")
    sync(manifest)
    sync(directory)
    sync(directory.parent)


def check_files(cur, directory: Path, batch: str | None, *, restore: str | None = None) -> str:
    """Compare every value with the frozen rows, or import into an isolated recovery schema."""
    manifest = directory / "manifest.json"
    raw = manifest.read_bytes()
    data = json.loads(raw)
    if data["version"] != 1 or set(data["files"]) != set(TABLES) or (batch and data["batch"] != batch):
        raise ValueError("Unexpected archive format, batch or table set")
    for table in TABLES:
        source = table if restore else table + "_frozen"
        columns = schema(cur, source)
        path = directory / f"{table}.parquet"
        info = data["files"][table]
        if path.stat().st_size != info["bytes"] or digest(path) != info["sha256"]:
            raise ValueError(f"Damaged archive file for {table}")
        with pq.ParquetFile(path) as parquet:
            if not columns.equals(parquet.schema_arrow, check_metadata=True) or parquet.metadata.num_rows != info["rows"]:
                raise ValueError(f"Schema or count mismatch for {table}")
            blocks = parquet.iter_batches(batch_size=ROWS)
            if restore:
                target = sql.Identifier(restore, table)
                statement = sql.SQL("INSERT INTO {} VALUES %s").format(target)
                for block in blocks:
                    rows = zip(*(column.to_pylist() for column in block.columns), strict=True)
                    execute_values(cur, statement, list(rows), page_size=1000)
            else:
                for expected, actual in zip(read_rows(cur, source, columns), blocks, strict=True):
                    if not expected.equals(actual):
                        raise ValueError(f"Source differs from archive for {table}")
    return hashlib.sha256(raw).hexdigest()


def restore_archives(cur, directories: list[Path], target: str) -> None:
    cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(target)))
    for table in TABLES:
        cur.execute(sql.SQL("CREATE TABLE {} (LIKE {} INCLUDING INDEXES)").format(sql.Identifier(target, table), sql.Identifier(table)))
        if table not in TABLES[:2]:
            cur.execute(
                sql.SQL("ALTER TABLE {} ADD FOREIGN KEY (imgstat_id) REFERENCES {}(id)").format(
                    sql.Identifier(target, table),
                    sql.Identifier(target, "image_gen_stats"),
                )
            )
    for directory in directories:
        check_files(cur, directory, None, restore=target)


def rollback_archives(cur, directories: list[Path]) -> None:
    """Offline recovery for legacy compilers. Rehydrate the raw tables without replaying counters."""
    cur.execute("SELECT manifest_sha256 FROM gen_stat_archives WHERE released_at IS NOT NULL")
    required = sorted(row[0] for row in cur.fetchall())
    if sorted(digest(path / "manifest.json") for path in directories) != required:
        raise ValueError("Supply exactly the released archives for this database")
    cur.execute("SET LOCAL lock_timeout = '3s'")
    cur.execute("LOCK TABLE " + ", ".join(TABLES) + " IN ACCESS EXCLUSIVE MODE")
    cur.execute("SELECT current_schema(), EXISTS (SELECT FROM gen_stat_archives WHERE released_at IS NULL)")
    live, pending = cur.fetchone()
    for table in TABLES[:2]:
        cur.execute(f"ALTER TABLE {table} DISABLE TRIGGER capture_gen_stat")
    imported = sorted(check_files(cur, path, None, restore=live) for path in directories)
    if imported != required:
        raise ValueError("Manifest changed during restore")
    if pending:
        for table in TABLES:
            cur.execute(f"INSERT INTO {table} SELECT * FROM {table}_frozen")
            cur.execute(f"ALTER TABLE {table}_frozen RENAME TO {table}_rollback")
    for table in TABLES[:2]:
        cur.execute(f"ALTER TABLE {table} ENABLE TRIGGER capture_gen_stat")
        for suffix in ("models", "totals"):
            cur.execute(f"DELETE FROM compiled_{table}_{suffix}")
    # Preserve release receipts. A future migration starts a new full archive chain.
    cur.execute("ALTER TABLE gen_stat_archives RENAME TO gen_stat_archives_rollback")


def run(conn, action: str, directories: list[Path], target: str = "gen_stat_recovery") -> None:
    """One transaction per command. A failed verification leaves the detached tables in place."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_xact_lock(hashtext('gen_stats_archive'))")
        if not cur.fetchone()[0]:
            raise RuntimeError("Another archive operation is running")
        if action == "rollback":
            rollback_archives(cur, directories)
            return
        if action == "restore" and directories:
            restore_archives(cur, directories, target)
            return
        if action == "rotate" and not directories:
            cur.execute(Path(__file__).with_name("rotate_gen_stats.sql").read_text(encoding="utf-8"))
        elif action not in ("export", "verify", "release") or len(directories) != 1:
            raise ValueError("rotate takes no path, restore takes one or more, other commands take one")
        cur.execute("SELECT batch::text FROM gen_stat_archives WHERE released_at IS NULL FOR UPDATE")
        pending = cur.fetchall()
        if len(pending) != 1:
            raise ValueError("Expected exactly one detached batch")
        batch = pending[0][0]
        print("Batch", batch, flush=True)
        if action == "rotate":
            return
        directory = directories[0]
        cur.execute("SET LOCAL lock_timeout = '3s'")
        for table in TABLES:
            cur.execute(sql.SQL("LOCK TABLE {} IN SHARE MODE").format(sql.Identifier(table + "_frozen")))
        if action == "export":
            export(cur, directory, batch)
            return
        checksum = check_files(cur, directory, batch)
        if action == "release":
            for table in reversed(TABLES):
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table + "_frozen")))
            cur.execute(
                "UPDATE gen_stat_archives SET released_at = clock_timestamp(), manifest_sha256 = %s WHERE batch = %s", (checksum, batch)
            )
        print("Verified manifest", checksum)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("rotate", "export", "verify", "release", "restore", "rollback"))
    parser.add_argument("directories", type=Path, nargs="*")
    parser.add_argument("--schema", default="gen_stat_recovery", help="New schema for restore")
    args = parser.parse_args()
    start = monotonic()
    conn = psycopg2.connect("", application_name="gen_stats_archive")
    try:
        run(conn, args.action, args.directories, args.schema)
        print(f"{args.action} committed in {monotonic() - start:.2f}s")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
