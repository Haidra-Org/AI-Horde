# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Agreement between the ``workers`` model and the migration that drops its unused indexes.

The contracts exercised here are:

- The model does not declare an index on any column that ``sql_statements/6.0.3.txt`` stops indexing, so
  ``db.create_all()`` does not build them on a fresh database.
- The migration drops the index name that ``db.create_all()`` gives each of those columns.
- The migration drops every index that an earlier migration created on those columns, whatever its prefix.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from horde.classes.base.worker import Worker
from horde.classes.stable.worker import ImageWorker

SQL_STATEMENTS_DIRECTORY = Path(__file__).parents[2] / "sql_statements"
"""The directory of the deploy SQL files."""

DROP_MIGRATION = SQL_STATEMENTS_DIRECTORY / "6.0.3.txt"
"""The migration that drops the unused ``workers`` indexes."""

UNINDEXED_WORKER_COLUMNS = (
    "contributions",
    "bridge_agent",
    "extra_slow_worker",
    "speed",
    "allow_img2img",
    "allow_painting",
    "allow_post_processing",
    "allow_controlnet",
    "allow_extended_controlnet",
    "allow_sdxl_controlnet",
    "allow_lora",
    "limit_max_steps",
)
"""The ``workers`` columns that stay unindexed. The queries that filter on them first narrow the table to recent
check-ins, so an index on one of them cannot serve a query and only stops HOT updates of the column."""

_CREATED_WORKERS_INDEX = re.compile(
    r"CREATE\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s+ON\s+(?:public\.)?workers\s+"
    r"(?:USING\s+\w+\s*)?\(\s*(\w+)\s*\)",
    re.IGNORECASE,
)
"""Matches a single-column index created on ``workers``, capturing the index name and the column."""

_DROPPED_INDEX = re.compile(r"DROP\s+INDEX\s+CONCURRENTLY\s+IF\s+EXISTS\s+(\w+)\s*;", re.IGNORECASE)
"""Matches one drop statement in the migration, capturing the index name."""


def _dropped_index_names() -> set[str]:
    return set(_DROPPED_INDEX.findall(DROP_MIGRATION.read_text(encoding="utf-8")))


def _create_all_index_name(column_name: str) -> str:
    table = Worker.__table__
    return table.metadata.naming_convention["ix"] % {"column_0_label": f"{table.name}_{column_name}"}


def _earlier_migration_indexes() -> dict[str, str]:
    """Return the index name of each single-column index that an earlier migration created on ``workers``.

    Returns:
        A mapping from index name to the indexed column.
    """
    created: dict[str, str] = {}
    for migration in SQL_STATEMENTS_DIRECTORY.glob("*.txt"):
        if migration == DROP_MIGRATION:
            continue
        for index_name, column_name in _CREATED_WORKERS_INDEX.findall(migration.read_text(encoding="utf-8")):
            created[index_name] = column_name
    return created


@pytest.mark.parametrize("column_name", UNINDEXED_WORKER_COLUMNS)
def test_model_declares_no_index_on_the_column(column_name: str) -> None:
    """A fresh database built from the models has no index on the column."""
    assert ImageWorker.__table__ is Worker.__table__
    indexed_columns = {column.name for index in Worker.__table__.indexes for column in index.columns}
    assert column_name in Worker.__table__.columns
    assert column_name not in indexed_columns


@pytest.mark.parametrize("column_name", UNINDEXED_WORKER_COLUMNS)
def test_migration_drops_the_create_all_index_name(column_name: str) -> None:
    """The migration drops the index that ``db.create_all()`` built on the column from earlier versions of the model."""
    assert _create_all_index_name(column_name) in _dropped_index_names()


def test_migration_drops_every_index_earlier_migrations_created_on_the_columns() -> None:
    """The migration drops each index created on these columns by an earlier migration, including ``idx_`` names."""
    created_on_unindexed_columns = {
        index_name for index_name, column_name in _earlier_migration_indexes().items() if column_name in UNINDEXED_WORKER_COLUMNS
    }
    assert "idx_workers_allow_lora" in created_on_unindexed_columns
    assert created_on_unindexed_columns <= _dropped_index_names()
