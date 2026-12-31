# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Exercise the actual PostgreSQL and Parquet cutover in a disposable integration schema."""

import json
import shutil
from collections.abc import Iterator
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
          VALUES (%s, 'text-model', 123, 2048, 17, 'test,Ã¤', 'worker', 'OK', gen_random_uuid())"""
IMAGE = """INSERT INTO image_gen_stats(finished, model, width, height, steps, cfg, sampler, prompt_length, negprompt,
           img2img, hires_fix, tiling, nsfw, state, client_agent, bridge_agent)
           VALUES (now() AT TIME ZONE 'UTC', 'image-model', 8192, 8192, 100, 7, 'sample', 1,
                   false, false, true, false, true, 'OK', 'test', 'worker') RETURNING id"""


def _migrate(conn) -> None:
    before, script = (SQL / "6.1.6.txt").read_text().split(r"\ir stored_procedures/gen_stat_buckets.sql")
    assert "SET lock_timeout = '3s';" in before
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(before)
        cur.execute((PROCS / "gen_stat_buckets.sql").read_text())
        for statement in script.split(";"):
            if statement.strip():
                cur.execute(statement)
    conn.autocommit = False


def _publish(conn) -> None:
    with conn, conn.cursor() as cur:
        for name in archive.COMPILERS:
            cur.execute(f"CALL {name}()")


@pytest.fixture
def reader_role(app) -> Iterator[str]:
    """A role without privileges. Its grants and default privileges are removed with it."""
    from horde.flask import db

    role = "reader_" + uuid4().hex
    with app.app_context(), db.engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE ROLE {role}")
    yield role
    with app.app_context(), db.engine.begin() as connection:
        connection.exec_driver_sql(f"DROP OWNED BY {role}")
        connection.exec_driver_sql(f"DROP ROLE {role}")


def _check_rotation_grants(conn, reader_role: str) -> None:
    """Refuse both missing and additional privileges before accepting production-style defaults."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT current_schema()")
        schema = cur.fetchone()[0]
        cur.execute(f"GRANT SELECT (model) ON text_gen_stats TO {reader_role}")
    with pytest.raises(psycopg2.errors.RaiseException, match="Column grants on text_gen_stats"):
        archive.run(conn, "rotate", [])

    with conn, conn.cursor() as cur:
        cur.execute(f"REVOKE SELECT (model) ON text_gen_stats FROM {reader_role}")
        cur.execute(f"GRANT SELECT ON text_gen_stats TO {reader_role}")
    with pytest.raises(psycopg2.errors.RaiseException, match="Grants on text_gen_stats would change"):
        archive.run(conn, "rotate", [])

    with conn, conn.cursor() as cur:
        cur.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT SELECT ON TABLES TO {reader_role}")
    # Text now matches, but the new image parent would acquire an extra grant.
    with pytest.raises(psycopg2.errors.RaiseException, match="Grants on image_gen_stats would change"):
        archive.run(conn, "rotate", [])
    with conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('text_gen_stats_frozen'), to_regclass('gen_stat_archives')")
        assert cur.fetchone() == (None, None)
        cur.execute(f"GRANT SELECT ON {', '.join(archive.TABLES)} TO {reader_role}")


def test_migrate_rotate_release_restore(app, tmp_path, monkeypatch, reader_role):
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
            # Simulate a 65d73398 schema. CREATE TABLE IF NOT EXISTS alone cannot upgrade it.
            cur.execute("ALTER TABLE gen_stat_progress DROP COLUMN last_source_id")
            cur.execute(
                "ALTER TABLE compiled_image_gen_stats_totals ALTER COLUMN month_pixels TYPE integer, ALTER COLUMN total_images TYPE integer"
            )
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
            cur.execute(
                "SELECT total_images, total_pixels, month_pixels, pg_typeof(total_images)::text FROM compiled_image_gen_stats_totals"
            )
            assert cur.fetchone() == (1, 8192 * 8192 * 100, 8192 * 8192 * 100, "bigint")
            original = {}
            for table in archive.TABLES:
                cur.execute(f"SELECT * FROM {table} ORDER BY id")
                original[table] = cur.fetchall()

        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute((SQL.parent / "tools/check_gen_stats.sql").read_text())
        conn.autocommit = False
        first, second = tmp_path / "one", tmp_path / "two"
        _check_rotation_grants(conn, reader_role)
        archive.run(conn, "rotate", [])
        with conn, conn.cursor() as cur:
            cur.execute(
                "SELECT bool_and(has_table_privilege(%s, name, 'SELECT')) FROM unnest(%s) AS name",
                (reader_role, list(archive.TABLES)),
            )
            assert cur.fetchone() == (True,)
        with pytest.raises(psycopg2.Error, match="outstanding batch"):
            archive.run(conn, "rotate", [])
        with pytest.raises(psycopg2.Error, match="read only"), conn, conn.cursor() as cur:
            cur.execute("DELETE FROM text_gen_stats_frozen")
        archive.run(conn, "export", [first])
        copy = tmp_path / "one-copy"
        shutil.copytree(first, copy)
        _publish(conn)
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
            archive.run(conn, "release", [first, copy])
        side.write_bytes(saved[0])
        manifest.write_bytes(saved[1])
        archive.run(conn, "verify", [first])

        # Each refusal leaves the detached tables in place, so the release below still succeeds.
        with pytest.raises(ValueError, match="second copy"):
            archive.run(conn, "release", [first])
        with pytest.raises(ValueError, match="separate files"):
            archive.run(conn, "release", [first, first])
        damaged = bytearray((copy / "text_gen_stats.parquet").read_bytes())
        damaged[len(damaged) // 2] ^= 1
        intact = (copy / "text_gen_stats.parquet").read_bytes()
        (copy / "text_gen_stats.parquet").write_bytes(damaged)
        with pytest.raises(ValueError, match="Damaged second copy"):
            archive.run(conn, "release", [first, copy])
        (copy / "text_gen_stats.parquet").write_bytes(intact)
        for statement, message in (
            ("UPDATE compiled_text_gen_stats_models SET total_requests = total_requests - 1", "do not cover"),
            ("UPDATE compiled_image_gen_stats_totals SET last_stat_id = NULL", "do not cover"),
            ("UPDATE compiled_image_gen_stats_models SET last_stat_id = 99999999999", "do not cover"),
            (
                "CREATE OR REPLACE PROCEDURE compile_textgen_stats_totals() LANGUAGE sql AS 'SELECT 1 /* process_gen_stats */'",
                "previous version",
            ),
            ("UPDATE gen_stat_model_totals SET quantity = quantity + 1 WHERE dataset = 'text'", "differ from the raw rows"),
        ):
            with conn, conn.cursor() as cur:
                cur.execute(statement)
            with pytest.raises(ValueError, match=message):
                archive.run(conn, "release", [first, copy])
            with conn, conn.cursor() as cur:
                cur.execute((PROCS / "compile_textgen_stats_totals.sql").read_text())
                if "gen_stat_model_totals" in statement:
                    cur.execute("UPDATE gen_stat_model_totals SET quantity = quantity - 1 WHERE dataset = 'text'")
            _publish(conn)
        # Old snapshots are valid when they cover the complete batch.
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE compiled_text_gen_stats_models SET created = created - interval '1 hour'")
        archive.run(conn, "release", [first, copy])
        with conn, conn.cursor() as cur:
            cur.execute(TEXT, ("2002-01-01",))
            cur.execute(f"GRANT SELECT ON text_gen_stats_active TO {reader_role} WITH GRANT OPTION")
        with pytest.raises(psycopg2.errors.RaiseException, match="Grants on text_gen_stats would change"):
            archive.run(conn, "rotate", [])
        with conn, conn.cursor() as cur:
            cur.execute(f"REVOKE GRANT OPTION FOR SELECT ON text_gen_stats_active FROM {reader_role}")
        archive.run(conn, "rotate", [])
        with pytest.raises(ValueError, match="batch"):
            archive.run(conn, "release", [first, copy])
        archive.run(conn, "export", [second])
        shutil.copytree(second, tmp_path / "two-copy")
        # Reconciliation includes pending events. Even seconds-old snapshots can omit them.
        with pytest.raises(ValueError, match="do not cover"):
            archive.run(conn, "release", [second, tmp_path / "two-copy"])
        _publish(conn)
        archive.run(conn, "release", [second, tmp_path / "two-copy"])
        archive.run(conn, "prepare-downgrade", [])
        with conn, conn.cursor() as cur:
            cur.execute("CALL compile_textgen_stats_totals()")
            cur.execute("SELECT total_requests, total_tokens, month_requests FROM compiled_text_gen_stats_totals")
            assert cur.fetchall() == [(7, 861, 1)]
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
                    assert len(restored) == len(original[table]) + int(table in archive.TABLES[:2]) + int(table == "text_gen_stats")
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
            assert cur.fetchone() == (8,)
            cur.execute("CALL compile_textgen_stats_totals()")
            cur.execute("SELECT total_requests FROM compiled_text_gen_stats_totals")
            assert cur.fetchone() == (8,)


def test_an_infinite_timestamp_stops_the_export(app, tmp_path):
    """Export and verification read the same driver value, so the change to a finite date has to stop the export."""
    from horde.flask import db

    with app.app_context(), db.engine.connect() as connection:
        conn = connection.connection.driver_connection
        with conn, conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE infinite(id int, finished timestamp)")
            cur.execute("INSERT INTO infinite VALUES (1, now()), (2, NULL), (3, 'infinity')")
        with pytest.raises(ValueError, match="infinite timestamp"), conn, conn.cursor() as cur:
            list(archive.read_rows(cur, "infinite", archive.schema(cur, "infinite")))
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE infinite SET finished = '-infinity' WHERE id = 3")
        with pytest.raises(ValueError, match="infinite timestamp"), conn, conn.cursor() as cur:
            list(archive.read_rows(cur, "infinite", archive.schema(cur, "infinite")))
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE infinite SET finished = '9999-12-31 23:59:59.999999' WHERE id = 3")
            assert sum(block.num_rows for block in archive.read_rows(cur, "infinite", archive.schema(cur, "infinite"))) == 3
            cur.execute("DROP TABLE infinite")
