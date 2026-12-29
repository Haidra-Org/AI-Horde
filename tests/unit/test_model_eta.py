# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit coverage for the per-model eta arithmetic and demand figures behind ``/v2/status/models``.

``compute_model_eta`` is the extracted, DB-free core of what
``get_available_models`` reports as a model's ``eta``. Exercising it directly locks
the clamp, the sparse-history fallback and the no-capacity sentinel without
standing up the queue and worker tables the surrounding query walks.

``TestModelsListDemand`` covers the per-model worker and queue figures, which do need those tables.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from horde_model_reference.meta_consts import KNOWN_IMAGE_GENERATION_BASELINE

from horde.classes.base.user import User
from horde.classes.base.worker import WorkerModel
from horde.classes.kobold.waiting_prompt import TextWaitingPrompt
from horde.classes.stable.waiting_prompt import ImageWaitingPrompt
from horde.classes.stable.worker import ImageWorker
from horde.database.functions import (
    MODEL_ETA_NO_CAPACITY,
    compute_model_eta,
    get_available_models,
    model_queue_cannot_clear,
)
from horde.flask import db
from tests.fixture_types import MakeUser
from tests.unit.model_reference_seed import seed_image_reference

if TYPE_CHECKING:
    from horde.horde_redis import HordeRedis


def _legacy_eta(things_queued, worker_count, model_avg_perf):
    """The formula this replaced, kept to prove the common backlog case is unchanged."""
    total_performance_on_model = worker_count * model_avg_perf
    if total_performance_on_model > 0:
        return int(things_queued / total_performance_on_model)
    return MODEL_ETA_NO_CAPACITY


class TestNoCapacity:
    def test_no_workers_returns_sentinel(self):
        assert (
            compute_model_eta(
                things_queued=50000000,
                jobs_queued=10,
                worker_count=0,
                model_avg_perf=200000,
                global_avg_perf=150000,
            )
            == MODEL_ETA_NO_CAPACITY
        )

    def test_no_known_speed_at_all_returns_sentinel(self):
        assert (
            compute_model_eta(
                things_queued=50000000,
                jobs_queued=10,
                worker_count=4,
                model_avg_perf=0,
                global_avg_perf=0,
            )
            == MODEL_ETA_NO_CAPACITY
        )


class TestNoQueuedWork:
    @pytest.mark.parametrize("model_avg_perf", [0, 200000])
    def test_empty_queue_is_immediate(self, model_avg_perf):
        assert (
            compute_model_eta(
                things_queued=0,
                jobs_queued=0,
                worker_count=4,
                model_avg_perf=model_avg_perf,
                global_avg_perf=150000,
            )
            == 0
        )

    def test_things_without_jobs_is_immediate(self):
        # Defensive: a jobs count of zero must never reach the division.
        assert (
            compute_model_eta(
                things_queued=50000000,
                jobs_queued=0,
                worker_count=4,
                model_avg_perf=200000,
                global_avg_perf=150000,
            )
            == 0
        )


class TestDemandClamp:
    def test_clamp_not_engaged_matches_legacy_formula(self):
        # Backlog case: fewer threads than queued jobs, so every thread has work and
        # the reported eta must be exactly what the pre-clamp formula gave.
        things_queued = 50000000
        jobs_queued = 20
        worker_count = 4
        model_avg_perf = 200000
        assert compute_model_eta(
            things_queued=things_queued,
            jobs_queued=jobs_queued,
            worker_count=worker_count,
            model_avg_perf=model_avg_perf,
            global_avg_perf=150000,
        ) == _legacy_eta(things_queued, worker_count, model_avg_perf)

    def test_threads_equal_to_jobs_matches_legacy_formula(self):
        things_queued = 12000000
        worker_count = 8
        model_avg_perf = 250000
        assert compute_model_eta(
            things_queued=things_queued,
            jobs_queued=worker_count,
            worker_count=worker_count,
            model_avg_perf=model_avg_perf,
            global_avg_perf=150000,
        ) == _legacy_eta(things_queued, worker_count, model_avg_perf)

    def test_idle_capacity_is_clamped_to_demand(self):
        # One job queued against a hundred threads: only one thread can serve it, so the
        # eta is the time that single thread needs, not a hundredth of it.
        eta = compute_model_eta(
            things_queued=1000000,
            jobs_queued=1,
            worker_count=100,
            model_avg_perf=100000,
            global_avg_perf=150000,
        )
        assert eta == 10
        assert eta != _legacy_eta(1000000, 100, 100000)


class TestSparseHistoryFallback:
    def test_unknown_model_speed_falls_back_to_horde_average(self):
        # A model with workers but no recorded fulfilments used to report the sentinel.
        eta = compute_model_eta(
            things_queued=6000000,
            jobs_queued=6,
            worker_count=3,
            model_avg_perf=0,
            global_avg_perf=200000,
        )
        assert eta == 10
        assert eta != MODEL_ETA_NO_CAPACITY

    def test_known_model_speed_ignores_horde_average(self):
        things_queued = 6000000
        worker_count = 3
        model_avg_perf = 100000
        assert compute_model_eta(
            things_queued=things_queued,
            jobs_queued=6,
            worker_count=worker_count,
            model_avg_perf=model_avg_perf,
            global_avg_perf=999999999,
        ) == _legacy_eta(things_queued, worker_count, model_avg_perf)


class TestQueueCannotClear:
    def test_no_threads_cannot_clear_even_an_empty_queue(self):
        assert model_queue_cannot_clear(
            things_queued=0,
            jobs_queued=0,
            worker_count=0,
            model_avg_perf=200000,
            global_avg_perf=150000,
        )

    def test_queued_work_without_any_known_speed_cannot_clear(self):
        assert model_queue_cannot_clear(
            things_queued=50000000,
            jobs_queued=10,
            worker_count=4,
            model_avg_perf=0,
            global_avg_perf=0,
        )

    def test_an_eta_that_reaches_the_sentinel_value_is_not_reported_as_no_capacity(self):
        """A long queue can compute to the sentinel number while the model still has capacity."""
        queue_arguments = {
            "things_queued": MODEL_ETA_NO_CAPACITY * 100.0,
            "jobs_queued": 1,
            "worker_count": 1,
            "model_avg_perf": 100,
            "global_avg_perf": 100,
        }
        assert compute_model_eta(**queue_arguments) == MODEL_ETA_NO_CAPACITY
        assert not model_queue_cannot_clear(**queue_arguments)


def _queue_request(
    request_class: type[ImageWaitingPrompt] | type[TextWaitingPrompt],
    owner: User,
    model_names: list[str],
) -> ImageWaitingPrompt | TextWaitingPrompt:
    """Create an active request for one generation that lists the given models."""
    request = request_class(
        [],
        model_names,
        prompt="a queued prompt",
        user_id=owner.id,
        params={"n": 1, "width": 512, "height": 512, "max_length": 80},
        active=True,
        expiry=datetime.utcnow() + timedelta(minutes=10),
    )
    db.session.commit()
    return request


def _add_image_worker(owner: User, *, threads: int, model_names: list[str]) -> None:
    """Create an image worker that checked in just now and serves the given models."""
    worker = ImageWorker(
        user_id=owner.id,
        name=f"models-list-worker-{uuid.uuid4().hex}",
        threads=threads,
        last_check_in=datetime.utcnow(),
    )
    db.session.add(worker)
    db.session.flush()
    for model_name in model_names:
        db.session.add(WorkerModel(worker_id=worker.id, model=model_name))
    db.session.commit()


class TestModelsListDemand:
    """The models list separates threads from workers, and shared demand from demand for one model alone."""

    @pytest.fixture(autouse=True)
    def environment(self, monkeypatch: pytest.MonkeyPatch, fake_redis: HordeRedis) -> None:
        """Pin the model references to a few names."""
        from horde import model_reference as model_reference_module

        seed_image_reference(
            monkeypatch,
            {
                "served_model": KNOWN_IMAGE_GENERATION_BASELINE.stable_diffusion_1,
                "unserved_model": KNOWN_IMAGE_GENERATION_BASELINE.stable_diffusion_1,
            },
        )
        monkeypatch.setattr(
            type(model_reference_module.model_reference),
            "text_model_names",
            property(lambda _reference: frozenset({"known/unserved-text-model"})),
        )

    def test_workers_are_counted_apart_from_threads(self, make_user: MakeUser) -> None:
        owner = make_user()
        _add_image_worker(owner, threads=2, model_names=["served_model"])
        _add_image_worker(owner, threads=1, model_names=["served_model"])

        model_rows = {model_row["name"]: model_row for model_row in get_available_models()}

        assert model_rows["served_model"]["count"] == 3
        assert model_rows["served_model"]["worker_count"] == 2
        assert model_rows["served_model"]["no_capacity"] is False

    def test_a_request_listing_several_models_is_left_out_of_the_exclusive_queue(self, make_user: MakeUser) -> None:
        owner = make_user()
        _add_image_worker(owner, threads=1, model_names=["served_model"])
        single_model_request = _queue_request(ImageWaitingPrompt, owner, ["served_model"])
        shared_request = _queue_request(ImageWaitingPrompt, owner, ["served_model", "unserved_model"])

        model_rows = {model_row["name"]: model_row for model_row in get_available_models()}

        served = model_rows["served_model"]
        assert served["queued"] == round(single_model_request.things + shared_request.things, 2)
        assert served["queued_exclusive"] == round(single_model_request.things, 2)
        unserved = model_rows["unserved_model"]
        assert unserved["queued"] == round(shared_request.things, 2)
        assert unserved["queued_exclusive"] == 0
        assert (unserved["count"], unserved["worker_count"], unserved["no_capacity"]) == (0, 0, True)

    def test_a_queued_known_text_model_without_a_worker_gets_a_row(self, make_user: MakeUser) -> None:
        """A known text model that is queued and unserved is listed. A name outside the reference is not."""
        owner = make_user()
        _queue_request(TextWaitingPrompt, owner, ["known/unserved-text-model"])
        _queue_request(TextWaitingPrompt, owner, ["invented/text-model"])

        model_rows = {model_row["name"]: model_row for model_row in get_available_models()}

        assert "invented/text-model" not in model_rows
        unserved_text = model_rows["known/unserved-text-model"]
        assert unserved_text["type"] == "text"
        assert unserved_text["no_capacity"] is True
        assert unserved_text["jobs"] == 1

    def test_a_lookup_of_one_unserved_model_reports_its_queue(self, make_user: MakeUser) -> None:
        """The lookup of a single queued model without a worker reports the same queue as the list."""
        owner = make_user()
        _queue_request(ImageWaitingPrompt, owner, ["unserved_model"])

        listed = {model_row["name"]: model_row for model_row in get_available_models()}["unserved_model"]
        (looked_up,) = get_available_models("unserved_model")

        assert looked_up["jobs"] == listed["jobs"] == 1
        assert looked_up["queued"] > 0
        assert looked_up["no_capacity"] is True
