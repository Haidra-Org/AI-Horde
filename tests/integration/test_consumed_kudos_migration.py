# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Upgrade-path coverage for the migration that stores consumed kudos in cents."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
import sqlalchemy

from tests.fixture_types import RunSqlMigration

pytestmark = pytest.mark.integration


def test_consumed_kudos_becomes_numeric_keeping_existing_values(
    migration_database: str,
    run_sql_migration: RunSqlMigration,
) -> None:
    """The migration converts the integer column to two decimals, keeps each stored total, and does nothing when
    rerun."""
    engine = sqlalchemy.create_engine(migration_database, isolation_level="AUTOCOMMIT")
    request_id = uuid.uuid4()

    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE waiting_prompts (id UUID PRIMARY KEY, consumed_kudos INTEGER NOT NULL DEFAULT 0)",
            )
            connection.execute(
                sqlalchemy.text("INSERT INTO waiting_prompts (id, consumed_kudos) VALUES (:id, 37)"),
                {"id": request_id},
            )

            run_sql_migration(connection, "6.1.1.txt")
            run_sql_migration(connection, "6.1.1.txt")

            column = connection.execute(
                sqlalchemy.text(
                    """
                    SELECT data_type, numeric_precision, numeric_scale, is_nullable
                    FROM information_schema.columns
                    WHERE table_name = 'waiting_prompts' AND column_name = 'consumed_kudos'
                    """,
                ),
            ).one()
            assert tuple(column) == ("numeric", 20, 2, "NO")

            connection.execute(
                sqlalchemy.text("UPDATE waiting_prompts SET consumed_kudos = consumed_kudos + 0.94 WHERE id = :id"),
                {"id": request_id},
            )
            stored = connection.execute(
                sqlalchemy.text("SELECT consumed_kudos FROM waiting_prompts WHERE id = :id"),
                {"id": request_id},
            ).scalar_one()
            assert stored == Decimal("37.94")
    finally:
        engine.dispose()
