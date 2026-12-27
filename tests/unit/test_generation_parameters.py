# SPDX-FileCopyrightText: 2026 AI Horde contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Integer semantics at the boundary between RESTX and generation."""

from __future__ import annotations

import sys
from unittest.mock import Mock

import pytest

from horde import exceptions as e
from horde.apis.v2.kobold import text_parameters
from horde.apis.v2.stable import image_parameters
from horde.classes.stable.waiting_prompt import ImageWaitingPrompt
from horde.sampler_work_policy import sampler_work_request_from_payload
from horde.utils import parse_image_seed
from horde.validation import ParamValidator

pytestmark = pytest.mark.unit


def test_text_validator_returns_request_local_warnings() -> None:
    validator = ParamValidator(prompt="test", models=[], params={}, user=Mock())
    assert validator.validate_text_params() == set()


def test_image_integers_reach_sampler_accounting_as_integers() -> None:
    integers = {"width": 512.0, "height": 512.0, "steps": 30.0, "n": 2.0, "sampler_order": 3.0, "seed_variation": 1.0, "clip_skip": 2.0}
    params = image_parameters.normalize(
        {**integers, "sampler_name": "k_dpm_adaptive", "cfg_scale": 7.0, "extension": 1.0},
    )

    assert all(type(params[name]) is int and params[name] == value for name, value in integers.items())
    assert isinstance(params["cfg_scale"], float)
    assert isinstance(params["extension"], float)
    assert sampler_work_request_from_payload(params).trajectory_steps.value == 30


def test_text_integers_include_the_sampler_order_list() -> None:
    order = [6.0, 0, 1, 2, 3, 4, 5]
    integers = {"max_length": 100.0, "max_context_length": 2048.0, "n": 2.0, "top_k": 40.0, "rep_pen_range": 32.0}
    params = text_parameters.normalize({**integers, "sampler_order": order})

    assert all(type(params[name]) is int and params[name] == value for name, value in integers.items())
    assert params["sampler_order"] == order
    assert all(type(element) is int for element in params["sampler_order"])
    assert isinstance(order[0], float)


@pytest.mark.parametrize("steps", [30.5, True, "30", None])
def test_invalid_stored_steps_are_never_truncated_or_coerced(steps: object) -> None:
    with pytest.raises(e.BadRequest) as refusal:
        image_parameters.normalize({"steps": steps})
    assert "params.steps" in refusal.value.specific


@pytest.mark.parametrize(
    "seed", ["0", "00042", "\uff11\uff12", "abc", "text with \U0001f3b2", "4294967295", "4294967296", str(2**96), "x" * 501]
)
def test_seed_conversion_preserves_the_legacy_high_word(seed: str) -> None:
    expected = int(seed) if seed.isdigit() else int.from_bytes(seed.encode(), "little")
    while expected >= 2**32:
        expected >>= 32
    assert parse_image_seed(seed) == expected
    assert image_parameters.normalize({"seed": seed})["seed"] == seed


def test_seed_digit_limit_is_respected_without_changing_it() -> None:
    limit = sys.get_int_max_str_digits()
    if not limit:
        pytest.skip("This interpreter has no digit limit")
    with pytest.raises(e.BadRequest) as refusal:
        image_parameters.normalize({"seed": "9" * (limit + 1)})
    assert refusal.value.rc == "BadSeed"


def test_chat_seed_is_independent_of_image_seed_parsing() -> None:
    assert text_parameters.normalize({"seed": 0})["seed"] == 0


def test_random_seeds_are_drawn_only_for_unspecified_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("horde.classes.stable.waiting_prompt.get_random_seed", lambda count: count + 100)
    prompt = Mock(spec=ImageWaitingPrompt, n=2)
    assert ImageWaitingPrompt.seed_to_int(prompt, None) == 102
    assert ImageWaitingPrompt.seed_to_int(prompt, "") == 102
    assert ImageWaitingPrompt.seed_to_int(prompt, 0) == 0
