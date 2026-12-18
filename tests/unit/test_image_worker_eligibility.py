# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Verify that image runtime eligibility enforces worker-pop constraints."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from horde_model_reference.meta_consts import KNOWN_IMAGE_GENERATION_BASELINE

from horde.apis.v2.stable import ImageJobPop, parsers
from horde.classes.base.kudos import KudosReservation
from horde.classes.base.user import User, UserRoleTypes
from horde.classes.base.waiting_prompt import WPModels, upfront_hold_id
from horde.classes.base.worker import EligibilityVerdict, WorkerModel
from horde.classes.stable.waiting_prompt import ImageWaitingPrompt
from horde.classes.stable.worker import ImageWorker
from horde.flask import db
from tests.fixture_types import SetSupporterCaches
from tests.unit.model_reference_seed import seed_image_reference
from tests.unit.upfront_kudos_balances import balances_around_covering_balances

pytestmark = pytest.mark.unit

_MODEL = "stable_diffusion"


@pytest.fixture(autouse=True)
def _stub_model_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep worker checks independent of the network-backed model reference."""
    seed_image_reference(monkeypatch, {_MODEL: KNOWN_IMAGE_GENERATION_BASELINE.stable_diffusion_1})


def _make_request(user: Any) -> ImageWaitingPrompt:
    request = ImageWaitingPrompt(
        worker_ids=[],
        models=[_MODEL],
        prompt="image eligibility test",
        user_id=user.id,
        params={
            "n": 1,
            "width": 512,
            "height": 512,
            "steps": 10,
            "sampler_name": "k_euler_a",
            "karras": True,
        },
    )
    request.slow_workers = True
    request.extra_slow_workers = True
    db.session.commit()
    return request


def _make_worker(user: Any) -> ImageWorker:
    worker = ImageWorker(
        user_id=user.id,
        name=f"image-eligibility-{uuid.uuid4().hex[:12]}",
        max_pixels=1024 * 1024,
        last_check_in=datetime.utcnow(),
        speed=1_000_000,
        allow_lora=True,
        allow_sdxl_controlnet=True,
        allow_unsafe_ipaddr=True,
    )
    db.session.add(worker)
    db.session.commit()
    db.session.add(WorkerModel(worker_id=worker.id, model=_MODEL))
    db.session.commit()
    return worker


def _judge_with_model_names(worker: ImageWorker, request: ImageWaitingPrompt, model_names: list[str]) -> EligibilityVerdict:
    """Evaluate the worker as if it advertised ``model_names``, the way the availability query supplies them."""
    worker_inputs = replace(worker.get_eligibility_inputs(request), model_names=tuple(model_names))
    return worker.can_generate_with_eligibility_inputs(request, request.get_eligibility_inputs(), worker_inputs)


class _CapabilitiesExceptOne:
    """Represents a bridge release that has every capability except one."""

    def __init__(self, missing_capability: str | None) -> None:
        self.missing_capability: str | None = missing_capability
        """The capability the release lacks, or None for a release that lacks none."""

    def __contains__(self, capability: object) -> bool:
        return capability != self.missing_capability


def _give_bridge_every_capability_except(monkeypatch: pytest.MonkeyPatch, missing_capability: str | None) -> None:
    """Make the worker's bridge release report every capability except ``missing_capability``."""
    monkeypatch.setattr(
        "horde.classes.stable.worker.get_bridge_capabilities",
        lambda _bridge_agent: _CapabilitiesExceptOne(missing_capability),
    )


def _make_pair(make_user: Any, make_user_role: Any) -> tuple[ImageWaitingPrompt, ImageWorker]:
    user = make_user()
    make_user_role(user, UserRoleTypes.TRUSTED, value=True)
    return _make_request(user), _make_worker(user)


def _activate(request: ImageWaitingPrompt) -> None:
    """Make ``request`` a pop candidate without the kudos bookkeeping of ``activate()``."""
    request.active = True
    request.expiry = datetime.utcnow() + timedelta(minutes=10)
    db.session.commit()


def test_a_trusted_only_request_is_paged_only_to_a_trusted_owners_worker(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
) -> None:
    """The pop query of a worker whose owner is not trusted does not page a trusted-only request, so the request takes
    no slot in that worker's page. Once the owner is trusted, the same worker pages it."""
    from horde.database import functions as database

    user = make_user()
    worker = _make_worker(user)
    request = _make_request(user)
    request.trusted_workers = True
    _activate(request)

    untrusted_popped = database.get_sorted_wp_filtered_to_worker(worker, [_MODEL], [])
    make_user_role(user, UserRoleTypes.TRUSTED, value=True)
    db.session.expire_all()
    trusted_popped = database.get_sorted_wp_filtered_to_worker(worker, [_MODEL], [])

    assert [wp.id for wp in untrusted_popped] == []
    assert [wp.id for wp in trusted_popped] == [request.id]


@pytest.mark.parametrize(
    ("request_change", "worker_change", "model_names", "reason"),
    [
        ({}, {}, ["another-model"], "models"),
        ({"width": 2048, "height": 1024}, {}, [_MODEL], "max_pixels"),
        ({"slow_workers": False}, {"speed": 499_999}, [_MODEL], "performance"),
        ({"extra_slow_workers": False}, {"extra_slow_worker": True}, [_MODEL], "performance"),
    ],
)
def test_runtime_gate_rejects_worker_pop_constraints(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    request_change: dict[str, Any],
    worker_change: dict[str, Any],
    model_names: list[str],
    reason: str,
) -> None:
    request, worker = _make_pair(make_user, make_user_role)
    for name, value in request_change.items():
        setattr(request, name, value)
    for name, value in worker_change.items():
        setattr(worker, name, value)

    assert _judge_with_model_names(worker, request, model_names) == (False, reason)


@pytest.mark.parametrize(
    ("capability", "params", "request_change"),
    [
        ("extra_source_images", {}, {"extra_source_images": {"esi": []}}),
        ("lora", {"loras": []}, {}),
        ("textual_inversion", {"tis": []}, {}),
        ("layer_diffuse", {"transparent": True}, {}),
    ],
)
def test_runtime_gate_rejects_missing_bridge_capability(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
    capability: str,
    params: dict[str, Any],
    request_change: dict[str, Any],
) -> None:
    request, worker = _make_pair(make_user, make_user_role)
    request.params.update(params)
    for name, value in request_change.items():
        setattr(request, name, value)
    monkeypatch.setattr("horde.classes.stable.worker.check_sampler_capability", lambda *_args: True)
    _give_bridge_every_capability_except(monkeypatch, capability)

    assert _judge_with_model_names(worker, request, [_MODEL]) == (False, "bridge_version")


def test_runtime_gate_allows_r2_request_without_bridge_capability(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, worker = _make_pair(make_user, make_user_role)
    request.r2 = True
    monkeypatch.setattr("horde.classes.stable.worker.check_sampler_capability", lambda *_args: True)
    _give_bridge_every_capability_except(monkeypatch, "r2")

    assert _judge_with_model_names(worker, request, [_MODEL]) == (True, None)


@pytest.mark.parametrize(
    ("params", "worker_change", "reason"),
    [
        ({"loras": []}, {"allow_lora": False}, "lora"),
        ({"transparent": True}, {"allow_sdxl_controlnet": False}, "controlnet"),
    ],
)
def test_runtime_gate_honors_worker_capability_opt_outs(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
    params: dict[str, Any],
    worker_change: dict[str, Any],
    reason: str,
) -> None:
    request, worker = _make_pair(make_user, make_user_role)
    request.params.update(params)
    for name, value in worker_change.items():
        setattr(worker, name, value)
    monkeypatch.setattr("horde.classes.stable.worker.check_sampler_capability", lambda *_args: True)
    _give_bridge_every_capability_except(monkeypatch, None)

    assert _judge_with_model_names(worker, request, [_MODEL]) == (False, reason)


def test_runtime_gate_rejects_control_strength_on_a_bridge_that_cannot_read_it(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Read from the job payload rather than the request params, which is what the worker is handed.
    request, worker = _make_pair(make_user, make_user_role)
    request.gen_payload = {**request.params, "control_type": "canny", "control_strength": 0.8}
    monkeypatch.setattr("horde.classes.stable.worker.check_sampler_capability", lambda *_args: True)
    _give_bridge_every_capability_except(monkeypatch, "control_strength")

    assert _judge_with_model_names(worker, request, [_MODEL]) == (False, "bridge_version")


def test_runtime_gate_allows_control_strength_on_a_bridge_that_reads_it(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, worker = _make_pair(make_user, make_user_role)
    request.gen_payload = {**request.params, "control_type": "canny", "control_strength": 0.8}
    monkeypatch.setattr("horde.classes.stable.worker.check_sampler_capability", lambda *_args: True)
    _give_bridge_every_capability_except(monkeypatch, None)

    assert _judge_with_model_names(worker, request, [_MODEL]) == (True, None)


def test_runtime_gate_judges_baseline_features_on_the_requested_models_only(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker also holding a family no release renders hires-fix on still serves an SD1 hires-fix job."""
    flux_model = "flux-model"
    seed_image_reference(
        monkeypatch,
        {
            _MODEL: KNOWN_IMAGE_GENERATION_BASELINE.stable_diffusion_1,
            flux_model: KNOWN_IMAGE_GENERATION_BASELINE.flux_1,
        },
    )
    request, worker = _make_pair(make_user, make_user_role)
    db.session.add(WorkerModel(worker_id=worker.id, model=flux_model))
    db.session.commit()
    request.params["hires_fix"] = True
    worker.bridge_agent = "AI Horde Worker reGen:18.4.1:https://github.com/Haidra-Org/horde-worker-reGen"
    monkeypatch.setattr("horde.classes.stable.worker.check_sampler_capability", lambda *_args: True)

    assert _judge_with_model_names(worker, request, [_MODEL, flux_model]) == (True, None)

    request.models = [WPModels(model=flux_model, wp_id=request.id)]
    db.session.commit()
    assert _judge_with_model_names(worker, request, [_MODEL, flux_model]) == (False, "bridge_version")


def _reload_policy_worker(make_user: Any, make_user_role: Any, *, debounced: bool = True) -> ImageWorker:
    """Load a fresh ORM worker so request-local policy cannot leak from a previous pop."""
    owner = make_user()
    make_user_role(owner, UserRoleTypes.TRUSTED)
    worker = _make_worker(owner)
    worker.created = datetime.utcnow() - timedelta(minutes=5)
    worker.last_check_in = datetime.utcnow() - timedelta(seconds=0 if debounced else 40)
    worker.uptime = worker.last_reward_uptime = 1000
    db.session.commit()
    worker_id = worker.id
    db.session.expunge(worker)
    return db.session.get(ImageWorker, worker_id)


def _check_in_image_pop(
    app: Any,
    worker: ImageWorker,
    *,
    require_upfront_kudos: bool,
    priority_usernames: list[str] | None = None,
    declaration: dict[str, Any] | None = None,
) -> None:
    """Exercise the image parser and its actual check-in keyword mapping."""
    with app.test_request_context(
        "/api/v2/generate/pop",
        method="POST",
        headers={"apikey": "test-worker-key"},
        json={
            "name": worker.name,
            "models": [_MODEL],
            "max_pixels": worker.max_pixels,
            "bridge_agent": "AI Horde Worker reGen:18.4.1:https://github.com/Haidra-Org/horde-worker-reGen",
            "require_upfront_kudos": require_upfront_kudos,
            "priority_usernames": priority_usernames or [],
            **(declaration or {}),
        },
    ):
        pop = ImageJobPop()
        pop.args = parsers.job_pop_parser.parse_args()
        pop.worker = worker
        pop.models = pop.args.models
        pop.blacklist = pop.args.blacklist or []
        pop.priority_usernames = pop.args.priority_usernames or []
        pop.safe_ip = True
        pop.worker_ip = "127.0.0.1"
        pop.check_in()


@pytest.mark.parametrize("debounced", [False, True], ids=["bookkeeping-due", "debounced"])
@pytest.mark.parametrize(
    ("require_upfront_kudos", "trusted", "priority", "kudos", "expected"),
    [
        (True, False, False, 10, (False, "kudos")),
        (True, True, False, 10, (True, None)),
        (True, False, True, 10, (True, None)),
        (False, False, False, 10, (True, None)),
        (True, False, False, 124, (False, "kudos")),
        (True, False, False, 125, (True, None)),
    ],
    ids=[
        "insufficient-kudos",
        "trusted-exception",
        "priority-exception",
        "no-upfront-requirement",
        "below-spendable-threshold",
        "at-spendable-threshold",
    ],
)
def test_image_pop_applies_policy_to_a_fresh_worker(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
    debounced: bool,
    require_upfront_kudos: bool,
    trusted: bool,
    priority: bool,
    kudos: int,
    expected: tuple[bool, str | None],
) -> None:
    worker = _reload_policy_worker(make_user, make_user_role, debounced=debounced)
    requester = make_user(kudos=kudos)
    if trusted:
        make_user_role(requester, UserRoleTypes.TRUSTED)
    request = _make_request(requester)
    request.kudos = 100

    _check_in_image_pop(
        app,
        worker,
        require_upfront_kudos=require_upfront_kudos,
        priority_usernames=[requester.get_unique_alias()] if priority else [],
    )

    assert _judge_with_model_names(worker, request, [_MODEL]) == expected


def test_image_pop_counts_a_request_that_holds_its_kudos_as_covered(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
) -> None:
    """An image request with kudos left on its upfront hold is served after the requester's balance drops."""
    worker = _reload_policy_worker(make_user, make_user_role)
    requester = make_user(kudos=10)
    request = _make_request(requester)
    request.kudos = 100
    db.session.add(
        KudosReservation(
            business_id=upfront_hold_id(request.id),
            user_id=requester.id,
            original_amount=Decimal("200.00"),
            remaining_amount=Decimal("100.00"),
        ),
    )
    db.session.commit()

    _check_in_image_pop(app, worker, require_upfront_kudos=True)

    assert _judge_with_model_names(worker, request, [_MODEL]) == (True, None)


def test_debounced_image_policy_does_not_write_check_in_bookkeeping(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
    assert_query_count: Any,
) -> None:
    worker = _reload_policy_worker(make_user, make_user_role)
    last_check_in, uptime, last_reward = worker.last_check_in, worker.uptime, worker.last_reward_uptime
    # Store the initial declaration before measuring an unchanged pop.
    _check_in_image_pop(app, worker, require_upfront_kudos=False)
    db.session.commit()

    with assert_query_count() as queries:
        _check_in_image_pop(app, worker, require_upfront_kudos=True, priority_usernames=["priority#123"])
        db.session.flush()

    assert worker.require_upfront_kudos is True
    assert worker.prioritized_users == ["priority#123"]
    assert (worker.last_check_in, worker.uptime, worker.last_reward_uptime) == (last_check_in, uptime, last_reward)
    assert not queries.of_kind("INSERT")
    assert not queries.of_kind("UPDATE")
    assert not queries.of_kind("DELETE")


def test_a_debounced_image_pop_replaces_the_declaration(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
) -> None:
    """A changed declaration applies to job matching even when bookkeeping is debounced."""
    worker = _reload_policy_worker(make_user, make_user_role)
    last_check_in = worker.last_check_in
    request = _make_request(make_user())
    reduced_offer = {"max_pixels": 256 * 256, "allow_lora": False, "allow_post_processing": False, "nsfw": False}

    _check_in_image_pop(app, worker, require_upfront_kudos=False, declaration=reduced_offer)
    db.session.commit()
    worker_id = worker.id
    db.session.expunge(worker)
    stored = db.session.get(ImageWorker, worker_id)

    assert (stored.max_pixels, stored.allow_lora, stored.allow_post_processing, stored.nsfw) == (256 * 256, False, False, False)
    assert stored.last_check_in == last_check_in
    assert tuple(_judge_with_model_names(stored, request, [_MODEL])) == (False, "max_pixels")

    _check_in_image_pop(app, stored, require_upfront_kudos=False, declaration={"max_pixels": 1024 * 1024})

    assert tuple(_judge_with_model_names(stored, request, [_MODEL])) == (True, None)


def test_bookkeeping_revalidates_stored_models_after_reference_change(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Periodic bookkeeping removes models that are no longer accepted by the reference."""
    retired_model = "retired-model"
    seed_image_reference(
        monkeypatch,
        {
            _MODEL: KNOWN_IMAGE_GENERATION_BASELINE.stable_diffusion_1,
            retired_model: KNOWN_IMAGE_GENERATION_BASELINE.stable_diffusion_1,
        },
    )
    worker = _reload_policy_worker(make_user, make_user_role, debounced=False)
    worker.set_models([_MODEL, retired_model])
    seed_image_reference(monkeypatch, {_MODEL: KNOWN_IMAGE_GENERATION_BASELINE.stable_diffusion_1})

    _check_in_image_pop(
        app,
        worker,
        require_upfront_kudos=False,
        declaration={"models": [_MODEL, retired_model]},
    )

    assert set(worker.get_model_names()) == {_MODEL}


@pytest.mark.parametrize(
    ("flag", "params", "reason"),
    [
        ("allow_lora", {"loras": [{"name": "test-lora", "model": 1.0}]}, "lora"),
        ("allow_post_processing", {"post_processing": ["GFPGAN"]}, "post-processing"),
        ("nsfw", {}, "nsfw"),
    ],
)
def test_debounced_image_flags_independently_gate_jobs(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    params: dict[str, Any],
    reason: str,
) -> None:
    """Each pop's feature flags apply to new jobs without waiting for bookkeeping."""
    monkeypatch.setattr("horde.classes.stable.worker.check_sampler_capability", lambda *_args: True)
    monkeypatch.setattr("horde.classes.stable.worker.check_bridge_capability", lambda *_args: True)
    worker = _reload_policy_worker(make_user, make_user_role)
    request = _make_request(make_user())
    request.params = {**request.params, **params}
    request.gen_payload = {**request.gen_payload, **params}
    request.nsfw = flag == "nsfw"
    db.session.commit()
    last_check_in = worker.last_check_in
    for enabled in (True, False, True):
        _check_in_image_pop(app, worker, require_upfront_kudos=False, declaration={flag: enabled})
        db.session.commit()
        worker_id = worker.id
        db.session.expunge(worker)
        worker = db.session.get(ImageWorker, worker_id)
        assert tuple(worker.can_generate(request)) == ((True, None) if enabled else (False, reason))
        assert worker.last_check_in == last_check_in


def test_reduced_image_offer_preserves_already_assigned_job(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
) -> None:
    """Declaration changes affect new assignments without changing an assigned job."""
    from horde.classes.stable.processing_generation import ImageProcessingGeneration

    worker = _reload_policy_worker(make_user, make_user_role)
    request = _make_request(make_user())
    job = ImageProcessingGeneration(wp_id=request.id, worker_id=worker.id, model=_MODEL)
    db.session.commit()
    job_id = job.id
    original = (job.worker_id, job.wp_id, job.model, job.start_time)

    _check_in_image_pop(app, worker, require_upfront_kudos=False, declaration={"max_pixels": 256 * 256})
    db.session.commit()
    db.session.expire(job)

    assert tuple(worker.can_generate(request)) == (False, "max_pixels")
    stored = db.session.get(ImageProcessingGeneration, job_id)
    assert (stored.worker_id, stored.wp_id, stored.model, stored.start_time) == original
    assert stored.generation is None
    assert not stored.faulted


@pytest.mark.parametrize("require_upfront_kudos", [False, True])
def test_next_debounced_pop_replaces_previous_policy_inputs(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
    require_upfront_kudos: bool,
) -> None:
    worker = _reload_policy_worker(make_user, make_user_role)
    requester = make_user(kudos=10)
    request = _make_request(requester)
    request.kudos = 100
    _check_in_image_pop(app, worker, require_upfront_kudos=True, priority_usernames=[requester.get_unique_alias()])
    assert _judge_with_model_names(worker, request, [_MODEL]) == (True, None)

    _check_in_image_pop(app, worker, require_upfront_kudos=require_upfront_kudos)

    assert worker.require_upfront_kudos is require_upfront_kudos
    assert worker.prioritized_users == []
    assert _judge_with_model_names(worker, request, [_MODEL]) == ((False, "kudos") if require_upfront_kudos else (True, None))


def _make_flux_holding_pair(make_user: Any, make_user_role: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[ImageWaitingPrompt, ImageWorker]:
    """Return an SD1 request and a worker that also holds a flux model, on a bridge release without flux."""
    flux_model = "flux-model"
    seed_image_reference(
        monkeypatch,
        {
            _MODEL: KNOWN_IMAGE_GENERATION_BASELINE.stable_diffusion_1,
            flux_model: KNOWN_IMAGE_GENERATION_BASELINE.flux_1,
        },
    )
    request, worker = _make_pair(make_user, make_user_role)
    db.session.add(WorkerModel(worker_id=worker.id, model=flux_model))
    db.session.commit()
    monkeypatch.setattr("horde.classes.stable.worker.check_sampler_capability", lambda *_args: True)
    _give_bridge_every_capability_except(monkeypatch, "flux")
    return request, worker


def test_a_worker_holding_a_model_its_bridge_cannot_run_cannot_serve_any_request(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker-only rule and the per-request rule refuse the worker with the same reason."""
    request, worker = _make_flux_holding_pair(make_user, make_user_role, monkeypatch)
    worker_inputs = worker.read_eligibility_inputs()

    assert worker.can_generate_any(worker_inputs) == (False, "bridge_version")
    assert worker.can_generate_with_eligibility_inputs(request, request.get_eligibility_inputs(), worker_inputs) == (
        False,
        "bridge_version",
    )


def test_a_worker_whose_bridge_runs_its_models_can_serve_some_request(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, worker = _make_pair(make_user, make_user_role)
    _give_bridge_every_capability_except(monkeypatch, None)

    assert worker.can_generate_any(worker.read_eligibility_inputs()) == (True, None)


def test_the_pop_inputs_hold_the_bridge_capabilities_and_the_model_baselines(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, worker = _make_flux_holding_pair(make_user, make_user_role, monkeypatch)
    capabilities = frozenset({"img2img", "lora"})
    monkeypatch.setattr("horde.classes.stable.worker.get_bridge_capabilities", lambda _bridge_agent: capabilities)

    worker_inputs = worker.read_eligibility_inputs(maintenance_user_ids=[worker.user_id])

    assert worker_inputs.bridge_capabilities == capabilities
    assert dict(worker_inputs.model_baselines) == {
        _MODEL: KNOWN_IMAGE_GENERATION_BASELINE.stable_diffusion_1,
        "flux-model": KNOWN_IMAGE_GENERATION_BASELINE.flux_1,
    }
    assert worker_inputs.maintenance_user_ids == frozenset({worker.user_id})
    assert worker_inputs.blacklist_words is None


@pytest.mark.parametrize("holds_flux_on_old_bridge", [False, True], ids=["servable", "flux-on-old-bridge"])
def test_inputs_without_the_derived_facts_give_the_same_verdict(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
    holds_flux_on_old_bridge: bool,
) -> None:
    """Inputs built by the availability query, without capabilities or baselines, are judged like the pop's inputs."""
    if holds_flux_on_old_bridge:
        request, worker = _make_flux_holding_pair(make_user, make_user_role, monkeypatch)
    else:
        request, worker = _make_pair(make_user, make_user_role)
        monkeypatch.setattr("horde.classes.stable.worker.check_sampler_capability", lambda *_args: True)
        _give_bridge_every_capability_except(monkeypatch, None)
    pop_inputs = worker.get_eligibility_inputs(request)
    query_inputs = replace(pop_inputs, bridge_capabilities=None, model_baselines={})
    request_inputs = request.get_eligibility_inputs()

    pop_verdict = worker.can_generate_with_eligibility_inputs(request, request_inputs, pop_inputs)

    assert pop_verdict == ((False, "bridge_version") if holds_flux_on_old_bridge else (True, None))
    assert worker.can_generate_with_eligibility_inputs(request, request_inputs, query_inputs) == pop_verdict


@pytest.mark.parametrize(
    ("requester_kind", "expected"),
    [
        ("neither", (False, "untrusted")),
        ("trusted", (True, None)),
        ("supporter", (True, None)),
        ("former-supporter", (False, "untrusted")),
    ],
)
def test_a_request_from_an_unsafe_ip_reaches_an_untrusted_owners_worker_only_from_trusted_users_and_supporters(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    set_supporter_caches: SetSupporterCaches,
    requester_kind: str,
    expected: tuple[bool, str | None],
) -> None:
    """A worker whose owner is not trusted gets a request from an unsafe IP only when the requesting user is trusted or
    a current financial supporter. A supporter whose support stopped is treated like any other user."""
    worker = _make_worker(make_user())
    requester = make_user()
    if requester_kind == "trusted":
        make_user_role(requester, UserRoleTypes.TRUSTED, value=True)
    if requester_kind in ("supporter", "former-supporter"):
        set_supporter_caches(patreon_ids=(requester.id,))
    if requester_kind == "former-supporter":
        set_supporter_caches()
    request = _make_request(requester)
    request.safe_ip = False

    assert _judge_with_model_names(worker, request, [_MODEL]) == expected


@pytest.mark.parametrize(
    ("supporter", "expected"),
    [
        (False, (False, "kudos")),
        (True, (True, None)),
    ],
    ids=[
        "not-a-supporter",
        "supporter",
    ],
)
def test_a_financial_supporter_is_exempt_from_a_workers_upfront_kudos_requirement(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
    set_supporter_caches: SetSupporterCaches,
    supporter: bool,
    expected: tuple[bool, str | None],
) -> None:
    """A worker that requires kudos upfront takes a request from a current financial supporter who has too few kudos,
    the same as from a trusted user."""
    worker = _reload_policy_worker(make_user, make_user_role, debounced=False)
    requester = make_user(kudos=10)
    set_supporter_caches(stripe_ids=(requester.id,) if supporter else ())
    request = _make_request(requester)
    request.kudos = 100

    _check_in_image_pop(app, worker, require_upfront_kudos=True)

    assert _judge_with_model_names(worker, request, [_MODEL]) == expected


_UPFRONT_REQUEST_KUDOS = 100

UPFRONT_PREFILTER_BALANCES = sorted(
    {-100, User.ANONYMOUS_MIN_KUDOS, 0, 1, 1_000, *balances_around_covering_balances(_UPFRONT_REQUEST_KUDOS)},
)
"""The requester balances of the prefilter tests: each account's covering balance and its neighbours, the anonymous
minimum, and balances far from any boundary."""

UPFRONT_HOLD_BALANCES = sorted({-100, 0, 1, 85, 86, *balances_around_covering_balances(_UPFRONT_REQUEST_KUDOS)})
"""The requester balances of the upfront hold tests."""

UPFRONT_HOLD_STATES = ["missing", "active", "released", "spent", "released-spent", "other-request", "unrelated-prefix"]
"""The upfront hold cases of the prefilter tests. Only ``active`` is a hold that covers the request."""


def _make_upfront_requester(make_user: Any, user_kind: str, kudos: int) -> Any:
    """Make a requester of ``user_kind`` holding ``kudos``.

    ``pseudonymous-noncanonical`` has a UUID OAuth id in a spelling that Python parses but that is not the canonical
    form, so it is pseudonymous in Python as well.
    """
    if user_kind == "anonymous":
        return make_user(username="Anonymous", oauth_id=User.ANONYMOUS_OAUTH_ID, kudos=kudos)
    if user_kind == "pseudonymous":
        return make_user(oauth_id=str(uuid.uuid4()), kudos=kudos)
    if user_kind == "pseudonymous-noncanonical":
        return make_user(oauth_id=uuid.uuid4().hex.upper(), kudos=kudos)
    return make_user(kudos=kudos)


def _add_upfront_hold(request: Any, hold_state: str) -> None:
    """Add a reservation for ``request`` in ``hold_state``. The ``missing`` state does not add one."""
    if hold_state == "missing":
        return
    business_id = upfront_hold_id(request.id)
    if hold_state == "other-request":
        business_id = upfront_hold_id(uuid.uuid4())
    elif hold_state == "unrelated-prefix":
        business_id = f"event:{request.id}"
    remaining_amount = Decimal("0.00") if hold_state in ("spent", "released-spent") else Decimal("50.00")
    released_at = datetime.utcnow() if hold_state in ("released", "released-spent") else None
    db.session.add(
        KudosReservation(
            business_id=business_id,
            user_id=request.user_id,
            original_amount=Decimal("100.00"),
            remaining_amount=remaining_amount,
            released_at=released_at,
        ),
    )
    db.session.commit()


def _set_supporter_exemption(
    monkeypatch: pytest.MonkeyPatch, set_supporter_caches: SetSupporterCaches, user_id: int, exemption: str
) -> None:
    """Put ``user_id`` in the supporter cache named by ``exemption``, with the entry of that case."""
    from horde.patreon import patrons

    if exemption == "stripe":
        set_supporter_caches(stripe_ids=(user_id,))
        return
    set_supporter_caches(patreon_ids=(user_id,) if exemption == "patreon" else ())
    patreon_entries = {
        "patreon-above-cap": {"name": "above cap", "entitlement_amount": 5000},
        "patreon-negative": {"name": "negative", "entitlement_amount": -5},
        "patreon-missing": {"name": "missing"},
    }
    if exemption in patreon_entries:
        monkeypatch.setattr(patrons, "patrons", {user_id: patreon_entries[exemption]})


def _paged_request_ids(worker: ImageWorker) -> list[int]:
    from horde.database import functions as database

    return [wp.id for wp in database.get_sorted_wp_filtered_to_worker(worker, [_MODEL], [])]


def _make_upfront_worker(make_user: Any, make_user_role: Any) -> ImageWorker:
    owner = make_user()
    make_user_role(owner, UserRoleTypes.TRUSTED)
    worker = _make_worker(owner)
    worker.require_upfront_kudos = True
    worker.prioritized_users = []
    return worker


def _make_upfront_request(requester: Any) -> ImageWaitingPrompt:
    request = _make_request(requester)
    request.kudos = _UPFRONT_REQUEST_KUDOS
    _activate(request)
    return request


UPFRONT_EXEMPTIONS = [
    "none",
    "trusted",
    "trusted-false",
    "patreon",
    "patreon-above-cap",
    "patreon-negative",
    "patreon-missing",
    "stripe",
    "priority",
]
"""The exemption cases of the prefilter tests. ``trusted-false`` is a trusted role stored as false, which is not an
exemption. Each ``patreon-*`` case is a Patreon member whose entitlement is unusual or missing."""


@pytest.mark.parametrize("exemption", UPFRONT_EXEMPTIONS)
@pytest.mark.parametrize("user_kind", ["anonymous", "pseudonymous", "pseudonymous-noncanonical", "registered"])
@pytest.mark.parametrize("kudos", UPFRONT_PREFILTER_BALANCES)
def test_upfront_kudos_prefilter_pages_every_request_accepted_by_the_eligibility_check(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
    set_supporter_caches: SetSupporterCaches,
    exemption: str,
    user_kind: str,
    kudos: int,
) -> None:
    """Every request that a worker requiring upfront kudos would accept is in its pop page. A request is left out only
    when its requester is not exempt and even the lowest possible minimum kudos leaves too little to cover it."""
    worker = _make_upfront_worker(make_user, make_user_role)
    requester = _make_upfront_requester(make_user, user_kind, kudos)
    if exemption == "trusted":
        make_user_role(requester, UserRoleTypes.TRUSTED)
    if exemption == "trusted-false":
        make_user_role(requester, UserRoleTypes.TRUSTED, value=False)
    _set_supporter_exemption(monkeypatch, set_supporter_caches, requester.id, exemption)
    worker.prioritized_users = [requester.get_unique_alias()] if exemption == "priority" else []
    request = _make_upfront_request(requester)
    db.session.expire_all()

    eligibility_accepts = not worker._requester_lacks_upfront_kudos(request)
    paged = request.id in _paged_request_ids(worker)

    lowest_minimum = User.ANONYMOUS_MIN_KUDOS if user_kind == "anonymous" else User.LOWEST_NON_ANONYMOUS_MIN_KUDOS
    highest_spendable = kudos - lowest_minimum if kudos > 0 else kudos
    if eligibility_accepts:
        assert paged
    if exemption in ("none", "trusted-false") and highest_spendable < _UPFRONT_REQUEST_KUDOS:
        assert not paged
    else:
        assert paged


@pytest.mark.parametrize("hold_state", UPFRONT_HOLD_STATES)
@pytest.mark.parametrize("user_kind", ["anonymous", "pseudonymous", "registered"])
@pytest.mark.parametrize("kudos", UPFRONT_HOLD_BALANCES)
def test_upfront_kudos_prefilter_pages_every_held_request_accepted_by_the_eligibility_check(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    hold_state: str,
    user_kind: str,
    kudos: int,
) -> None:
    """A request whose upfront hold is active is paged and accepted whatever the requester's balance and kind. In any
    other hold state, the balance rule applies, in SQL and in Python alike."""
    worker = _make_upfront_worker(make_user, make_user_role)
    requester = _make_upfront_requester(make_user, user_kind, kudos)
    request = _make_upfront_request(requester)
    _add_upfront_hold(request, hold_state)
    db.session.expire_all()

    eligibility_accepts = not worker._requester_lacks_upfront_kudos(request)
    paged = request.id in _paged_request_ids(worker)

    lowest_minimum = User.ANONYMOUS_MIN_KUDOS if user_kind == "anonymous" else User.LOWEST_NON_ANONYMOUS_MIN_KUDOS
    highest_spendable = kudos - lowest_minimum if kudos > 0 else kudos
    if eligibility_accepts:
        assert paged
    if hold_state == "active":
        assert eligibility_accepts
        assert paged
    elif highest_spendable < _UPFRONT_REQUEST_KUDOS:
        assert not paged


def test_one_held_request_does_not_page_another_request(db_session: Any, make_user: Any, make_user_role: Any) -> None:
    """The hold test refers to the request being paged. A held request does not keep an unheld request of the same
    requester or of another requester."""
    worker = _make_upfront_worker(make_user, make_user_role)
    requester = make_user(kudos=0)
    held_request = _make_upfront_request(requester)
    unheld_request = _make_upfront_request(requester)
    other_request = _make_upfront_request(make_user(kudos=0))
    _add_upfront_hold(held_request, "active")

    assert _paged_request_ids(worker) == [held_request.id]
    assert {unheld_request.id, other_request.id}.isdisjoint(_paged_request_ids(worker))


@pytest.mark.parametrize("waiting_prompt_class", ["image", "text"])
def test_the_upfront_kudos_condition_refers_to_the_outer_request(waiting_prompt_class: str) -> None:
    """The user and hold subqueries are correlated to the scanned request, so the statement reads the request table
    once. The request id is cast to text, as the hold's business id is a string."""
    from sqlalchemy import select
    from sqlalchemy.dialects import postgresql

    from horde.classes.kobold.waiting_prompt import TextWaitingPrompt
    from horde.database import functions as database

    request_class = ImageWaitingPrompt if waiting_prompt_class == "image" else TextWaitingPrompt
    worker = SimpleNamespace(prioritized_users=["renamed#7"], require_upfront_kudos=True)
    condition = database.upfront_kudos_candidate_condition(worker, request_class, supporter_ids={5})

    compiled = str(select(request_class.id).where(condition).compile(dialect=postgresql.dialect()))

    assert compiled.count("FROM waiting_prompts") == 1, compiled
    assert compiled.count("FROM kudos_reservations") == 1, compiled
    assert "|| CAST(waiting_prompts.id AS TEXT)" in compiled, compiled
    assert "kudos_reservations.released_at IS NULL" in compiled, compiled
    assert "kudos_reservations.remaining_amount >" in compiled, compiled


def test_the_upfront_hold_condition_matches_a_canonical_request_id_in_postgresql(db_session: Any, make_user: Any) -> None:
    """PostgreSQL's text form of the request id is the form that ``upfront_hold_id`` writes."""
    from sqlalchemy import Text, cast, literal

    requester = make_user()
    request = _make_request(requester)

    request_hold_id = db.session.query(literal("upfront:", type_=Text) + cast(ImageWaitingPrompt.id, Text)).filter(
        ImageWaitingPrompt.id == request.id,
    )

    assert request_hold_id.scalar() == upfront_hold_id(request.id)


def test_upfront_kudos_prefilter_is_not_applied_without_the_requirement(db_session: Any, make_user: Any, make_user_role: Any) -> None:
    worker = _make_upfront_worker(make_user, make_user_role)
    request = _make_upfront_request(make_user(kudos=0))
    worker.require_upfront_kudos = False

    assert request.id in _paged_request_ids(worker)


def test_upfront_kudos_prefilter_uses_the_flag_of_each_check_in(
    app: Any,
    db_session: Any,
    fake_redis: Any,
    make_user: Any,
    make_user_role: Any,
) -> None:
    """The flag is sent with each pop. The prefilter applies after a check-in that sets it and not after one that
    clears it."""
    worker = _reload_policy_worker(make_user, make_user_role)
    request = _make_upfront_request(make_user(kudos=0))
    paged_by_flag: list[tuple[bool, bool]] = []

    for require_upfront_kudos in (True, False, True):
        _check_in_image_pop(app, worker, require_upfront_kudos=require_upfront_kudos)
        paged_by_flag.append((require_upfront_kudos, request.id in _paged_request_ids(worker)))

    assert paged_by_flag == [(True, False), (False, True), (True, False)]


def test_upfront_kudos_prefilter_matches_a_priority_alias_by_id(db_session: Any, make_user: Any, make_user_role: Any) -> None:
    """A priority alias keeps the requester's requests in the page when its id matches, even with another username. The
    eligibility check, which compares whole aliases, still refuses them."""
    worker = _make_upfront_worker(make_user, make_user_role)
    requester = make_user(kudos=0)
    request = _make_upfront_request(requester)
    worker.prioritized_users = [f"renamed#{requester.id}", "not-an-alias", "missing-id#", f"#{requester.id}x"]

    assert request.id in _paged_request_ids(worker)
    assert worker._requester_lacks_upfront_kudos(request)


def test_upfront_kudos_prefilter_keeps_an_exact_alias_with_several_separators(db_session: Any, make_user: Any, make_user_role: Any) -> None:
    """A username may itself contain ``#``. The id after the last ``#`` keeps the request in the page, and the eligibility
    check accepts the whole alias."""
    worker = _make_upfront_worker(make_user, make_user_role)
    requester = make_user(username="split#name", kudos=0)
    request = _make_upfront_request(requester)
    worker.prioritized_users = [requester.get_unique_alias()]

    assert request.id in _paged_request_ids(worker)
    assert not worker._requester_lacks_upfront_kudos(request)


def test_upfront_kudos_prefilter_is_skipped_when_supporter_ids_cannot_be_listed(
    db_session: Any,
    make_user: Any,
    make_user_role: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the supporter ids cannot be listed, the page does not leave any request out, so a supporter's request still
    reaches the eligibility check."""
    from horde.classes.base.user import User

    def _unreadable_supporter_ids() -> set[int]:
        raise KeyError("entitlement_amount")

    worker = _make_upfront_worker(make_user, make_user_role)
    request = _make_upfront_request(make_user(kudos=0))
    monkeypatch.setattr(User, "get_supporter_ids", staticmethod(_unreadable_supporter_ids))

    assert request.id in _paged_request_ids(worker)
