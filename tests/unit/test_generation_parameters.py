# SPDX-FileCopyrightText: 2026 AI Horde contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Integer semantics at the boundary between RESTX and generation."""

from __future__ import annotations

import pytest

from horde import exceptions as e
from horde.apis.generation_parameters import normalize_integer_parameters
from horde.apis.v2.kobold import TextAsyncGenerate
from horde.apis.v2.stable import ImageAsyncGenerate
from horde.sampler_work_policy import sampler_work_request_from_payload

pytestmark = pytest.mark.unit


def test_image_integers_reach_sampler_accounting_as_integers() -> None:
    integers = {"width": 512.0, "height": 512.0, "steps": 30.0, "n": 2.0, "sampler_order": 3.0, "seed_variation": 1.0, "clip_skip": 2.0}
    params = normalize_integer_parameters(
        {**integers, "sampler_name": "k_dpm_adaptive", "cfg_scale": 7.0, "extension": 1.0},
        ImageAsyncGenerate.parameter_fields,
    )

    assert all(type(params[name]) is int and params[name] == value for name, value in integers.items())
    assert isinstance(params["cfg_scale"], float)
    assert isinstance(params["extension"], float)
    assert sampler_work_request_from_payload(params).trajectory_steps.value == 30


def test_text_integers_include_the_sampler_order_list() -> None:
    order = [6.0, 0, 1, 2, 3, 4, 5]
    integers = {"max_length": 100.0, "max_context_length": 2048.0, "n": 2.0, "top_k": 40.0, "rep_pen_range": 32.0}
    params = normalize_integer_parameters({**integers, "sampler_order": order}, TextAsyncGenerate.parameter_fields)

    assert all(type(params[name]) is int and params[name] == value for name, value in integers.items())
    assert params["sampler_order"] == order
    assert all(type(element) is int for element in params["sampler_order"])
    assert isinstance(order[0], float)


@pytest.mark.parametrize("steps", [30.5, True, "30", None])
def test_invalid_stored_steps_are_never_truncated_or_coerced(steps: object) -> None:
    with pytest.raises(e.BadRequest) as refusal:
        normalize_integer_parameters({"steps": steps}, ImageAsyncGenerate.parameter_fields)
    assert "params.steps" in refusal.value.specific
