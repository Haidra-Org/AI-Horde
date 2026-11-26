# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Upgrade-path coverage for the annotation capability migration."""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy

from tests.fixture_types import RunSqlMigration

pytestmark = pytest.mark.integration


def test_annotation_capability_migration_upgrades_an_earlier_draft(
    migration_database: str,
    run_sql_migration: RunSqlMigration,
) -> None:
    engine = sqlalchemy.create_engine(migration_database, isolation_level="AUTOCOMMIT")
    worker_id = uuid.uuid4()

    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("CREATE TABLE workers (id UUID PRIMARY KEY)")
            connection.execute(sqlalchemy.text("INSERT INTO workers (id) VALUES (:worker_id)"), {"worker_id": worker_id})
            connection.exec_driver_sql(
                """
                CREATE TABLE interrogation_worker_annotation_types (
                    id SERIAL PRIMARY KEY,
                    worker_id UUID NOT NULL REFERENCES workers(id) ON DELETE CASCADE,
                    annotation_type VARCHAR(64)
                )
                """,
            )
            connection.execute(
                sqlalchemy.text(
                    """
                    INSERT INTO interrogation_worker_annotation_types (worker_id, annotation_type)
                    VALUES (:worker_id, 'canny'), (:worker_id, 'canny'), (:worker_id, NULL)
                    """,
                ),
                {"worker_id": worker_id},
            )

            run_sql_migration(connection, "5.1.6.txt")
            run_sql_migration(connection, "5.1.6.txt")

            rows = connection.execute(
                sqlalchemy.text(
                    "SELECT annotation_type FROM interrogation_worker_annotation_types ORDER BY annotation_type",
                ),
            ).scalars()
            assert list(rows) == ["canny"]

            column = connection.execute(
                sqlalchemy.text(
                    """
                    SELECT is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'interrogation_worker_annotation_types'
                      AND column_name = 'annotation_type'
                    """,
                ),
            ).scalar_one()
            assert column == "NO"

            index = connection.execute(
                sqlalchemy.text(
                    """
                    SELECT indexrelid::regclass::text, indisunique, indisvalid
                    FROM pg_index
                    WHERE indexrelid = to_regclass('public.idx_interrogation_worker_annotation_types_worker_type')
                    """,
                ),
            ).one()
            assert index[1:] == (True, True)

            connection.exec_driver_sql("SET enable_seqscan = off")
            plan = connection.execute(
                sqlalchemy.text(
                    """
                    EXPLAIN (COSTS OFF)
                    SELECT annotation_type
                    FROM interrogation_worker_annotation_types
                    WHERE worker_id = :worker_id
                    """,
                ),
                {"worker_id": worker_id},
            ).scalars()
            assert "idx_interrogation_worker_annotation_types_worker_type" in "\n".join(plan)
    finally:
        engine.dispose()
