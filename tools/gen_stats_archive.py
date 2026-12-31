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
COMPILERS = tuple(f"compile_{dataset}gen_stats_{figures}" for dataset in ("text", "image") for figures in ("totals", "models"))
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
        # Test finiteness in PostgreSQL. psycopg2 maps infinity to a valid datetime extremum.
        checks = [sql.SQL("isfinite({}) IS FALSE").format(sql.Identifier(f.name)) for f in columns if pa.types.is_timestamp(f.type)]
        if checks:
            fields += sql.SQL(", ") + sql.SQL(" OR ").join(checks)
        scan.execute(sql.SQL("SELECT {} FROM {} ORDER BY id").format(fields, sql.Identifier(table)))
        while rows := scan.fetchmany(ROWS):
            values = list(zip(*rows, strict=True))
            if checks and any(values.pop()):
                raise ValueError(f"{table} has an infinite timestamp, which Parquet cannot store")
            arrays = [pa.array(items, type=field.type) for field, items in zip(columns, values, strict=True)]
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


def check_copy(directory: Path, copy: Path, checksum: str) -> None:
    """Verify independent files against the same manifest used for source comparison."""
    files = ["manifest.json", *(f"{table}.parquet" for table in TABLES)]
    if any(os.path.samefile(directory / name, copy / name) for name in files):
        raise ValueError("The second copy must be separate files")
    raw = (copy / "manifest.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError("The second copy has another manifest")
    for table, info in json.loads(raw)["files"].items():
        if digest(copy / f"{table}.parquet") != info["sha256"]:
            raise ValueError(f"Damaged second copy of {table}")


def check_compilers(cur) -> None:
    """CREATE OR REPLACE by an old instance clears the procedure's version setting."""
    cur.execute(
        """SELECT proname FROM pg_proc WHERE pronamespace = current_schema()::regnamespace
           AND proname = ANY(%s) AND prokind = 'p' AND pronargs = 0
           AND 'horde.gen_stat_compiler=2' = ANY(proconfig)""",
        (list(COMPILERS),),
    )
    if {row[0] for row in cur.fetchall()} != set(COMPILERS):
        raise ValueError("Missing or previous version of the generation statistics compilers")


def prepare_downgrade(cur) -> None:
    """With the fleet paused, drain in-flight writes before switching back to ID-based counting."""
    check_compilers(cur)
    cur.execute("SET LOCAL lock_timeout = '3s'")
    for ds in ("text", "image"):
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('gen_stats:' || %s))", (ds,))
    cur.execute("LOCK TABLE text_gen_stats, image_gen_stats IN SHARE MODE")
    cur.execute("SELECT count(*) FROM gen_stat_progress WHERE ready AND dataset IN ('text', 'image')")
    if cur.fetchone()[0] != 2:
        raise ValueError("Both datasets must be ready before downgrade")
    for name in COMPILERS:
        cur.execute(f"CALL {name}()")
    cur.execute("SELECT EXISTS (SELECT FROM gen_stat_events WHERE pending) OR EXISTS (SELECT FROM gen_stat_capture_failures)")
    if cur.fetchone()[0]:
        raise ValueError("Outstanding generation statistics prevent downgrade")
    for ds in ("text", "image"):
        check_publication(cur, ds, downgrade=True)
        # Let 6.1.5 append only to snapshots verified under the writer locks.
        for kind in ("totals", "models"):
            cur.execute(f"UPDATE compiled_{ds}_gen_stats_{kind} SET id = DEFAULT WHERE id < 0")


def check_publication(cur, ds: str, *, downgrade: bool = False) -> None:
    """Verify both legacy baselines, even if the two snapshots were compiled at different times."""
    count, quantity, model = (
        ("total_images", "total_pixels", "model_name") if ds == "image" else ("total_requests", "total_tokens", "model")
    )
    # On release the independent archive ledger includes the detached batch. Rebuild the exact
    # prefix each snapshot claims, including live rows that committed out of ID order.
    expected = (
        """
        SELECT model, sum(requests) AS n, sum(quantity) AS q, sum(requests) AS model_n
        FROM gen_stat_model_totals WHERE dataset = %(ds)s GROUP BY model
    """
        if downgrade
        else """
        SELECT model, sum(n) AS n, sum(q) AS q, sum(model_n) AS model_n FROM (
            SELECT model, requests, quantity, requests FROM gen_stat_archive_counts WHERE dataset = %(ds)s
            UNION ALL
            SELECT model, count(*) FILTER (WHERE source_id <= t.cursor_id),
                   coalesce(sum(quantity) FILTER (WHERE source_id <= t.cursor_id), 0),
                   count(*) FILTER (WHERE source_id <= m.cursor_id)
            FROM gen_stat_rows CROSS JOIN t CROSS JOIN m WHERE dataset = %(ds)s GROUP BY model
        ) contributions(model, n, q, model_n) GROUP BY model
    """
    )
    boundary = (
        "SELECT last_source_id FROM gen_stat_progress WHERE dataset = %(ds)s"
        if downgrade
        else f"SELECT coalesce(max(id), 0) FROM {ds}_gen_stats_frozen"
    )
    cur.execute(
        f"""
        WITH t AS (
            SELECT last_stat_id AS cursor_id, {count} AS n, {quantity} AS q
            FROM compiled_{ds}_gen_stats_totals
        ), models AS (
            SELECT {model} AS model, last_stat_id, {count} AS n FROM compiled_{ds}_gen_stats_models
        ), m AS (
            SELECT min(last_stat_id) AS cursor_id FROM models
        ), expected AS ({expected}), boundary AS ({boundary}),
        processed AS (SELECT last_source_id FROM gen_stat_progress WHERE dataset = %(ds)s AND ready)
        SELECT (SELECT count(*) FROM t) = 1
           AND (SELECT cursor_id FROM t) BETWEEN (TABLE boundary) AND (TABLE processed)
           AND (SELECT n FROM t) = (SELECT coalesce(sum(n), 0) FROM expected)
           AND (SELECT q FROM t) = (SELECT coalesce(sum(q), 0) FROM expected)
           AND NOT EXISTS (SELECT FROM models WHERE last_stat_id IS DISTINCT FROM (SELECT cursor_id FROM m)
                           OR last_stat_id IS NULL OR last_stat_id NOT BETWEEN (TABLE boundary) AND (TABLE processed))
           AND NOT EXISTS (
               (SELECT model, model_n FROM expected WHERE model_n > 0 EXCEPT ALL SELECT model, n FROM models)
               UNION ALL
               (SELECT model, n FROM models EXCEPT ALL SELECT model, model_n FROM expected WHERE model_n > 0)
           )
    """,
        {"ds": ds},
    )
    if not cur.fetchone()[0]:
        raise ValueError(f"Published {ds} figures do not cover the batch. Refresh both snapshots and retry")


def check_counters(cur, batch: str) -> None:
    """Record what the batch contributed, then compare all raw rows ever stored with the lifetime counters."""
    cur.execute(
        """INSERT INTO gen_stat_archive_counts
           SELECT %(batch)s::uuid, 'text', model, count(*), sum(max_length::bigint) FROM text_gen_stats_frozen GROUP BY model
           UNION ALL
           SELECT %(batch)s::uuid, 'image', model, count(*), sum(width::bigint * height * steps)
           FROM image_gen_stats_frozen GROUP BY model""",
        {"batch": batch},
    )
    cur.execute("SELECT EXISTS (SELECT FROM gen_stat_capture_failures)")
    if cur.fetchone()[0]:
        raise ValueError("Unresolved generation statistic capture failures")
    # One statement, so the live rows, the pending events and the counters come from one snapshot.
    cur.execute(
        """WITH raw AS (
               SELECT dataset, model, sum(requests) AS requests, sum(quantity) AS quantity FROM (
                   SELECT dataset, model, requests, quantity FROM gen_stat_archive_counts
                   UNION ALL SELECT dataset, model, count(*), sum(quantity) FROM gen_stat_rows GROUP BY dataset, model
               ) stored GROUP BY dataset, model
           ), counted AS (
               SELECT dataset, model, sum(requests) AS requests, sum(quantity) AS quantity FROM (
                   SELECT dataset, model, requests, quantity FROM gen_stat_model_totals
                   UNION ALL SELECT dataset, model, count(*), sum(quantity) FROM gen_stat_events WHERE pending GROUP BY dataset, model
               ) contributions GROUP BY dataset, model
           )
           SELECT count(*) FROM raw FULL JOIN counted USING (dataset, model)
           WHERE (raw.requests, raw.quantity) IS DISTINCT FROM (counted.requests, counted.quantity)"""
    )
    differences = cur.fetchone()[0]
    if differences:
        raise ValueError(f"The lifetime counters differ from the raw rows for {differences} models")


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
    cur.execute("SELECT to_regclass('gen_stat_archives_rollback')")
    if cur.fetchone()[0]:
        raise ValueError("Review and drop the _rollback tables of the earlier rollback first")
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
    cur.execute("ALTER TABLE gen_stat_archive_counts RENAME TO gen_stat_archive_counts_rollback")


def run(conn, action: str, directories: list[Path], target: str = "gen_stat_recovery") -> None:
    """One transaction per command. A failed verification leaves the detached tables in place."""
    with conn, conn.cursor() as cur:
        # A snapshot taken before waiting for a writer could omit its committed row.
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cur.execute("SELECT pg_try_advisory_xact_lock(hashtext('gen_stats_archive'))")
        if not cur.fetchone()[0]:
            raise RuntimeError("Another archive operation is running")
        if action == "prepare-downgrade" and not directories:
            prepare_downgrade(cur)
            return
        if action == "rollback":
            rollback_archives(cur, directories)
            return
        if action == "restore" and directories:
            restore_archives(cur, directories, target)
            return
        if action == "rotate" and not directories:
            check_compilers(cur)
            cur.execute(Path(__file__).with_name("rotate_gen_stats.sql").read_text(encoding="utf-8"))
        elif action not in ("export", "verify", "release") or len(directories) != (2 if action == "release" else 1):
            raise ValueError(
                "rotate and prepare-downgrade take no path, export and verify take one, release needs the batch and its second copy"
            )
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
            check_copy(directory, directories[1], checksum)
            check_counters(cur, batch)
            check_compilers(cur)
            for ds in ("text", "image"):
                check_publication(cur, ds)
            for table in reversed(TABLES):
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table + "_frozen")))
            cur.execute(
                "UPDATE gen_stat_archives SET released_at = clock_timestamp(), manifest_sha256 = %s WHERE batch = %s", (checksum, batch)
            )
        print("Verified manifest", checksum)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("rotate", "export", "verify", "release", "restore", "prepare-downgrade", "rollback"))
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
