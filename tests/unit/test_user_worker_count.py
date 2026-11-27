# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Behavior of ``User.count_workers`` and the ``workers.user_id`` index used to look up a user's workers.

``count_workers`` counts the rows of the ``User.workers`` relationship, so these tests cover users who own several
worker types. The deploy SQL in ``sql_statements/`` must create the same index as the model, so a fresh database and a
migrated one end up with one index on ``workers.user_id``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, scoped_session

from horde.classes.base.user import User
from horde.classes.base.worker import WorkerTemplate
from horde.classes.kobold.worker import TextWorker
from horde.classes.stable.interrogation_worker import InterrogationWorker
from horde.classes.stable.worker import ImageWorker
from tests.fixture_types import MakeUser

pytestmark = pytest.mark.unit

WORKERS_USER_ID_MIGRATION = Path(__file__).parents[2] / "sql_statements" / "6.0.2.txt"
"""The deploy SQL that adds the ``workers.user_id`` index to existing databases."""


def _add_worker(
    db_session: scoped_session[Session],
    worker_class: type[WorkerTemplate],
    user: User,
    name: str,
) -> WorkerTemplate:
    worker = worker_class(user_id=user.id, name=name)
    db_session.add(worker)
    return worker


class TestCountWorkers:
    def test_counts_text_and_image_workers_of_the_user(
        self,
        db_session: scoped_session[Session],
        make_user: MakeUser,
    ) -> None:
        user = make_user()
        _add_worker(db_session, TextWorker, user, "Counted Scribe 1")
        _add_worker(db_session, TextWorker, user, "Counted Scribe 2")
        _add_worker(db_session, ImageWorker, user, "Counted Painter")
        db_session.flush()

        assert user.count_workers() == 3

    def test_ignores_workers_of_other_users(
        self,
        db_session: scoped_session[Session],
        make_user: MakeUser,
    ) -> None:
        user = make_user()
        rival = make_user()
        _add_worker(db_session, TextWorker, user, "Own Scribe")
        _add_worker(db_session, TextWorker, rival, "Rival Scribe")
        _add_worker(db_session, ImageWorker, rival, "Rival Painter")
        db_session.flush()

        assert user.count_workers() == 1
        assert rival.count_workers() == 2

    def test_user_without_workers_counts_zero(self, make_user: MakeUser) -> None:
        assert make_user().count_workers() == 0

    def test_matches_the_workers_relationship_across_worker_types(
        self,
        db_session: scoped_session[Session],
        make_user: MakeUser,
    ) -> None:
        """The count covers the rows of ``User.workers``, which does not include alchemist workers."""
        user = make_user()
        _add_worker(db_session, TextWorker, user, "Mixed Scribe")
        _add_worker(db_session, ImageWorker, user, "Mixed Painter")
        _add_worker(db_session, InterrogationWorker, user, "Mixed Alchemist")
        db_session.flush()
        db_session.expire(user, ["workers"])

        assert user.count_workers() == len(user.workers) == 2

    def test_counts_a_worker_added_but_not_yet_flushed(
        self,
        db_session: scoped_session[Session],
        make_user: MakeUser,
    ) -> None:
        user = make_user()
        _add_worker(db_session, TextWorker, user, "Pending Scribe")

        assert user.count_workers() == 1


def test_workers_user_id_migration_creates_the_model_index() -> None:
    """The deploy SQL creates the index under the model's name, so ``IF NOT EXISTS`` skips it on a fresh database."""
    model_index_names = [
        index.name for index in WorkerTemplate.__table__.indexes if [column.name for column in index.columns] == ["user_id"]
    ]
    migration_index_names = re.findall(
        r"CREATE INDEX CONCURRENTLY IF NOT EXISTS (\w+) ON workers \(user_id\);",
        WORKERS_USER_ID_MIGRATION.read_text(encoding="utf-8"),
    )

    assert len(model_index_names) == 1
    assert migration_index_names == model_index_names
