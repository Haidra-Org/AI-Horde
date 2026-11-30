# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""ORM behaviour of the worker kinds and of an interrogation's requesting user.

`Worker` is generic over the request class served by each kind of worker. The image and text workers are subclasses of
a generic alias, and `Interrogation.user` has a `Mapped[User]` annotation. SQLAlchemy builds its mappers by reading the
class bases and the class annotations. These tests check that each worker kind loads, filters and stores rows as that
kind, and that an interrogation loads the user who requested it.

Each test expunges the session before it reads, so every object is loaded from the database, not taken from the
identity map.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from horde.classes.base.user import User
from horde.classes.base.worker import Worker, WorkerTemplate
from horde.classes.kobold.worker import TextWorker
from horde.classes.stable.interrogation import Interrogation
from horde.classes.stable.interrogation_worker import InterrogationWorker
from horde.classes.stable.worker import ImageWorker
from tests.fixture_types import MakeUser


def _add_one_worker_of_each_kind(db_session: Session, owner: User) -> dict[type[WorkerTemplate], Any]:
    """Persist one image, one text and one interrogation worker for ``owner`` and return their IDs by class."""
    workers: list[WorkerTemplate] = [
        ImageWorker(name=f"image_{uuid.uuid4().hex[:8]}", user_id=owner.id),
        TextWorker(name=f"text_{uuid.uuid4().hex[:8]}", user_id=owner.id),
        InterrogationWorker(name=f"interrogation_{uuid.uuid4().hex[:8]}", user_id=owner.id),
    ]
    db_session.add_all(workers)
    db_session.commit()
    worker_ids = {type(worker): worker.id for worker in workers}
    db_session.expunge_all()
    return worker_ids


class TestWorkerKinds:
    """Each worker kind has a separate polymorphic identity in the shared ``workers`` table."""

    def test_a_worker_loaded_through_a_shared_class_is_its_own_kind(self, db_session: Session, make_user: MakeUser) -> None:
        """Loading by ID through `WorkerTemplate` or `Worker` returns an instance of the class that stored the row."""
        worker_ids = _add_one_worker_of_each_kind(db_session, make_user())

        for worker_class, worker_id in worker_ids.items():
            loaded = db_session.get(WorkerTemplate, worker_id)
            assert type(loaded) is worker_class

        for worker_class in (ImageWorker, TextWorker):
            loaded = db_session.get(Worker, worker_ids[worker_class])
            assert type(loaded) is worker_class

    def test_a_query_on_one_kind_returns_only_that_kind(self, db_session: Session, make_user: MakeUser) -> None:
        """A query on a worker class returns the rows of that class and of its subclasses, and no other rows."""
        worker_ids = _add_one_worker_of_each_kind(db_session, make_user())

        def ids_of(worker_class: type[WorkerTemplate]) -> set[Any]:
            return {worker.id for worker in db_session.query(worker_class).all()}

        assert ids_of(ImageWorker) == {worker_ids[ImageWorker]}
        assert ids_of(TextWorker) == {worker_ids[TextWorker]}
        assert ids_of(InterrogationWorker) == {worker_ids[InterrogationWorker]}
        assert ids_of(Worker) == {worker_ids[ImageWorker], worker_ids[TextWorker]}
        assert ids_of(WorkerTemplate) == set(worker_ids.values())

    def test_a_new_worker_stores_the_type_value_of_its_kind(self, db_session: Session, make_user: MakeUser) -> None:
        """The ``worker_type`` column of each new row holds the value already held by existing rows of that kind.

        Existing databases hold these values. If a class stored a different value, queries on that class would not return
        the existing rows.
        """
        worker_ids = _add_one_worker_of_each_kind(db_session, make_user())
        expected_types = {
            ImageWorker: "stable_worker",
            TextWorker: "text_worker",
            InterrogationWorker: "interrogation_worker",
        }

        for worker_class, worker_id in worker_ids.items():
            stored_type = db_session.query(WorkerTemplate.worker_type).filter(WorkerTemplate.id == worker_id).scalar()
            assert stored_type == expected_types[worker_class]


class TestInterrogationUser:
    """An interrogation is linked to the user who requested it, in both directions."""

    def test_an_interrogation_loads_its_requesting_user(self, db_session: Session, make_user: MakeUser) -> None:
        """`Interrogation.user` is a single user, the one whose ID is stored on the interrogation."""
        requester = make_user()
        make_user()
        interrogation = Interrogation(user_id=requester.id)
        db_session.add(interrogation)
        db_session.commit()
        interrogation_id, requester_id = interrogation.id, requester.id
        db_session.expunge_all()

        loaded = db_session.get(Interrogation, interrogation_id)

        assert loaded is not None
        assert isinstance(loaded.user, User)
        assert loaded.user.id == requester_id

    def test_a_user_lists_only_their_interrogations(self, db_session: Session, make_user: MakeUser) -> None:
        """`User.interrogations` holds the interrogations of that user, and each one refers back to the same user."""
        requester = make_user()
        other = make_user()
        own = [Interrogation(user_id=requester.id), Interrogation(user_id=requester.id)]
        db_session.add_all([*own, Interrogation(user_id=other.id)])
        db_session.commit()
        own_ids, requester_id = {interrogation.id for interrogation in own}, requester.id
        db_session.expunge_all()

        loaded_requester = db_session.get(User, requester_id)

        assert loaded_requester is not None
        assert {interrogation.id for interrogation in loaded_requester.interrogations} == own_ids
        assert all(interrogation.user is loaded_requester for interrogation in loaded_requester.interrogations)

    def test_an_interrogation_created_with_a_user_stores_the_user_id(self, db_session: Session, make_user: MakeUser) -> None:
        """Passing the user object, not its ID, to a new interrogation stores that user's ID through the relationship."""
        requester = make_user()
        # The constructor adds and commits the interrogation, so the test passes the user to the constructor.
        interrogation = Interrogation(user=requester)
        interrogation_id, requester_id = interrogation.id, requester.id
        db_session.expunge_all()

        stored_user_id = db_session.query(Interrogation.user_id).filter(Interrogation.id == interrogation_id).scalar()

        assert stored_user_id == requester_id
