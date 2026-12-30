# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Exercise the actual PostgreSQL and Parquet cutover in a disposable integration schema."""

import json
from pathlib import Path
from uuid import uuid4

import psycopg2
import pyarrow.parquet as pq
import pytest

from tools import gen_stats_archive as archive

SQL = Path(__file__).resolve().parents[2] / "sql_statements"
PROCS = SQL / "stored_procedures"
TEXT = """INSERT INTO text_gen_stats(finished, model, max_length, max_context_length, prompt_length,
          client_agent, bridge_agent, state, style_id)
          VALUES (%s, 'text-model', 123, 2048, 17, 'test,ä', 'worker', 'OK', gen_random_uuid())"""
IMAGE = """INSERT INTO image_gen_stats(finished, model, width, height, steps, cfg, sampler, prompt_length, negprompt,
           img2img, hires_fix, tiling, nsfw, state, client_agent, bridge_agent)
           VALUES (now() AT TIME ZONE 'UTC', 'image-model', 8192, 8192, 100, 7, 'sample', 1,
                   false, false, true, false, true, 'OK', 'test', 'worker') RETURNING id"""


def _migrate(conn) -> None:
    script = (SQL / "6.1.6.txt").read_text().split(r"\ir stored_procedures/gen_stat_buckets.sql")[1]
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute((PROCS / "gen_stat_buckets.sql").read_text())
        for statement in script.split(";"):
            if statement.strip():
                cur.execute(statement)
    conn.autocommit = False


def test_migrate_rotate_release_restore(app, tmp_path, monkeypatch):
    from horde.flask import db

    recovery = "recovery_" + uuid4().hex
    monkeypatch.setattr(archive, "ROWS", 2)
    with app.app_context(), db.engine.connect() as connection:
        conn = connection.connection.driver_connection
        with conn, conn.cursor() as cur:
            cur.execute(TEXT, (None,))
            cur.execute(TEXT, ("2001-01-01 03:15:01.123456",))
            cur.execute(TEXT, ("2001-01-01 05:15:01.123456",))
            cur.execute(TEXT, ("now",))
            cur.execute(IMAGE)
            image_id = cur.fetchone()[0]
            for table, field in zip(archive.TABLES[2:], ("pp", "lora", "ti", "control_type"), strict=True):
                cur.execute(f"INSERT INTO {table}(imgstat_id, {field}) VALUES (%s, %s)", (image_id, field))
        # Writer between trigger installation and backfill must not be counted twice.
        with conn, conn.cursor() as cur:
            cur.execute((PROCS / "gen_stat_buckets.sql").read_text())
            cur.execute(TEXT, ("2000-01-01",))
        _migrate(conn)
        _migrate(conn)
        with conn, conn.cursor() as cur:
            for script in PROCS.glob("compile_*gen_stats_*.sql"):
                cur.execute(script.read_text())
            cur.execute("CALL compile_textgen_stats_totals()")
            cur.execute("SELECT total_requests, total_tokens, month_requests FROM compiled_text_gen_stats_totals")
            assert cur.fetchone() == (5, 615, 1)
            cur.execute("SELECT count(*) FROM gen_stat_buckets WHERE dataset = 'text'")
            assert cur.fetchone() == (3,)
            cur.execute("CALL compile_imagegen_stats_totals()")
            cur.execute("SELECT total_images, total_pixels FROM compiled_image_gen_stats_totals")
            assert cur.fetchone() == (1, 8192 * 8192 * 100)
            original = {}
            for table in archive.TABLES:
                cur.execute(f"SELECT * FROM {table} ORDER BY id")
                original[table] = cur.fetchall()

        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute((SQL.parent / "tools/check_gen_stats.sql").read_text())
        conn.autocommit = False
        first, second = tmp_path / "one", tmp_path / "two"
        archive.run(conn, "rotate", [])
        with pytest.raises(psycopg2.Error, match="outstanding batch"):
            archive.run(conn, "rotate", [])
        with pytest.raises(psycopg2.Error, match="read only"), conn, conn.cursor() as cur:
            cur.execute("DELETE FROM text_gen_stats_frozen")
        archive.run(conn, "export", [first])
        with conn, conn.cursor() as cur:
            cur.execute(TEXT, ("2001-01-01",))
            cur.execute(IMAGE)
            assert cur.fetchone()[0] > image_id

        # Equal counts and a recomputed checksum cannot authorize altered data.
        side = first / "image_gen_stats_loras.parquet"
        manifest = first / "manifest.json"
        saved = side.read_bytes(), manifest.read_bytes()
        table = pq.read_table(side)
        pq.write_table(table.set_column(2, table.schema[2], [["wrong"]]), side)
        info = json.loads(saved[1])
        info["files"]["image_gen_stats_loras"].update(bytes=side.stat().st_size, sha256=archive.digest(side))
        manifest.write_text(json.dumps(info))
        with pytest.raises(ValueError, match="differs"):
            archive.run(conn, "release", [first])
        side.write_bytes(saved[0])
        manifest.write_bytes(saved[1])
        archive.run(conn, "verify", [first])
        archive.run(conn, "release", [first])
        archive.run(conn, "rotate", [])
        with pytest.raises(ValueError, match="batch"):
            archive.run(conn, "release", [first])
        archive.run(conn, "export", [second])
        archive.run(conn, "release", [second])
        with conn, conn.cursor() as cur:
            cur.execute("CALL compile_textgen_stats_totals()")
            cur.execute("SELECT total_requests, total_tokens, month_requests FROM compiled_text_gen_stats_totals")
            assert cur.fetchall() == [(6, 738, 1)]
            cur.execute("CALL compile_imagegen_stats_totals()")
            cur.execute("SELECT total_images, total_pixels, month_images FROM compiled_image_gen_stats_totals")
            assert cur.fetchall() == [(2, 8192 * 8192 * 200, 2)]
            cur.execute("SELECT count(*) FROM text_gen_stats")
            assert cur.fetchone() == (0,)
        archive.run(conn, "restore", [first, second], recovery)
        try:
            with conn, conn.cursor() as cur:
                for table in archive.TABLES:
                    cur.execute(f"SELECT * FROM {recovery}.{table} ORDER BY id")
                    restored = cur.fetchall()
                    assert restored[: len(original[table])] == original[table]
                    assert len(restored) == len(original[table]) + int(table in archive.TABLES[:2])
        finally:
            with conn, conn.cursor() as cur:
                cur.execute(f"DROP SCHEMA {recovery} CASCADE")

        with pytest.raises(ValueError, match="exactly"):
            archive.run(conn, "rollback", [first])
        with conn, conn.cursor() as cur:
            cur.execute(TEXT, ("2002-01-01",))
        archive.run(conn, "rotate", [])
        archive.run(conn, "rollback", [first, second])
        with conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM text_gen_stats")
            assert cur.fetchone() == (7,)
            cur.execute("CALL compile_textgen_stats_totals()")
            cur.execute("SELECT total_requests FROM compiled_text_gen_stats_totals")
            assert cur.fetchone() == (7,)
