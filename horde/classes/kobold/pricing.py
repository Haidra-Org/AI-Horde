# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The price of a text generation, and the most that a text request can be charged.

[`price`][horde.classes.kobold.pricing.price] is the charge for one finished generation, which is also the worker's
reward. [`generation_bound`][horde.classes.kobold.pricing.generation_bound] is that price at its worst case, computed
from the request's parameters alone. The quote, the upfront hold and the ``max_kudos`` cap all use the bound, so a
request is never charged more than it holds. ADR 0045 records the decision.
"""

from __future__ import annotations

import math
import os
from collections.abc import Collection
from dataclasses import dataclass

from horde.config import Config
from horde.model_reference import model_reference

BASE_CONTEXT_TOKENS = 1024
"""The prompt length at which the context factor's exponential term is 1."""

MIN_CONTEXT_FACTOR = 0.1
"""The lower clamp of the context factor. The formula does not go below 1.2, so the clamp does not take effect."""

MAX_CONTEXT_FACTOR = 30
"""The largest context factor, reached at about 19,700 prompt tokens. It limits how far a long prompt can raise the
price."""

KNOWN_MODEL_DIVISOR = 125
"""The divisor of a known model's price, which sets the kudos paid per output token and model multiplier."""

PARAMETER_BONUS_BASE = 13
"""The model multiplier at and below which the parameter bonus is 1."""

UNKNOWN_MODEL_RATE = 2.7 / 100
"""The price per output token and context factor of a trusted worker on an unknown model, as for a 2.7B model."""

UNVALIDATED_BACKEND_SHARE = 0.3
"""The share of a known model's price paid to a worker on a backend outside the validated LLM backends."""

MATCHED_TARGETING_PRICE = 0.1
"""The price of a generation for a request that lists workers while ``HORDE_REQUIRE_MATCHED_TARGETING`` is 1."""

GENERATION_BURN = 1
"""The kudos burned for each generation on top of its price, for the cost of running the horde."""


@dataclass(frozen=True)
class TextWork:
    """Represents one text generation as it is priced."""

    output_tokens: int
    """The output tokens charged for."""
    context_tokens: int
    """The prompt tokens counted for the context factor, at most the request's ``max_length``."""
    model_multiplier: float | None
    """The model's parameter count in billions, or None for a model missing from the model reference."""
    trusted_worker: bool
    """Whether the worker's owner is trusted, which sets the price of an unknown model and does not affect the price of
    a known one."""
    validated_backend: bool
    """Whether the worker runs one of the validated LLM backends."""
    matched_targeting: bool = False
    """Whether the request is priced at ``MATCHED_TARGETING_PRICE``."""


def context_factor(context_tokens: int) -> float:
    """Return the price factor for a prompt of ``context_tokens`` tokens.

    The factor grows exponentially with the prompt, because a longer context needs more VRAM. It is
    ``1.2 + 2.2 ** log2(context_tokens / 1024)``, clamped to ``MIN_CONTEXT_FACTOR`` and ``MAX_CONTEXT_FACTOR``.
    """
    factor = 1.2 + math.pow(2.2, math.log2(context_tokens / BASE_CONTEXT_TOKENS))
    return min(max(factor, MIN_CONTEXT_FACTOR), MAX_CONTEXT_FACTOR)


def model_multiplier(model_name: str) -> float | None:
    """Return a text model's multiplier, or None when the model is missing from the model reference."""
    if not model_reference.is_known_text_model(model_name):
        return None
    return model_reference.get_text_model_multiplier(model_name)


def serves_only_commodity_models(model_names: Collection[str]) -> bool:
    """Return whether every model in ``model_names`` is a commodity model, so that a worker advertising them may serve
    a text request without a model (ADR 0046).

    A commodity model has a multiplier at or below ``Config.text_commodity_multiplier_ceiling``. A model missing from
    the model reference counts as commodity, because its size is not known.
    """
    ceiling = Config.text_commodity_multiplier_ceiling
    for model_name in model_names:
        multiplier = model_multiplier(model_name)
        if multiplier is not None and multiplier > ceiling:
            return False
    return True


def matched_targeting_enabled() -> bool:
    """Return whether ``HORDE_REQUIRE_MATCHED_TARGETING`` is on, so a request that lists workers is priced at
    ``MATCHED_TARGETING_PRICE``."""
    return os.getenv("HORDE_REQUIRE_MATCHED_TARGETING", "0") == "1"


def matched_targeting_applies(targeted_worker_count: int) -> bool:
    """Return whether a request that lists ``targeted_worker_count`` workers is priced at
    ``MATCHED_TARGETING_PRICE``."""
    return matched_targeting_enabled() and targeted_worker_count > 0


def price(work: TextWork) -> float:
    """Return the charge for one text generation, which is also the worker's reward.

    A generation on a known model costs ``output × parameter bonus × multiplier / 125 × context factor``. On an
    unvalidated backend the price is cut to ``UNVALIDATED_BACKEND_SHARE`` of that, and it is then rounded to cents.
    The parameter bonus is ``(max(multiplier, 13) / 13) ** 0.2``. On an unknown model, a trusted worker is paid
    ``output × context factor × UNKNOWN_MODEL_RATE``. An untrusted worker is paid the context factor alone, because
    the speed check does not cover unknown models.
    """
    if work.matched_targeting:
        return MATCHED_TARGETING_PRICE
    factor = context_factor(work.context_tokens)
    if work.model_multiplier is None:
        if not work.trusted_worker:
            return factor
        return work.output_tokens * factor * UNKNOWN_MODEL_RATE
    parameter_bonus = math.pow(max(work.model_multiplier, PARAMETER_BONUS_BASE) / PARAMETER_BONUS_BASE, 0.20)
    kudos = work.output_tokens * parameter_bonus * work.model_multiplier / KNOWN_MODEL_DIVISOR
    if not work.validated_backend:
        kudos *= UNVALIDATED_BACKEND_SHARE
    return round(kudos * factor, 2)


def generation_bound(
    *,
    max_length: int,
    model_names: Collection[str],
    targeted_worker_count: int,
) -> float:
    """Return the most that one generation of a text request can be charged, computed from the request's parameters
    alone.

    Output and prompt are both counted at ``max_length``, and the backend counts as validated. The model term is the
    highest price among the requested models, with an unknown model counted at the larger of its trusted and
    untrusted prices. A request without a model is counted at the larger of the price at
    ``Config.text_commodity_multiplier_ceiling`` and the unknown-model prices. Only a worker whose models are all at or
    below the ceiling may serve such a request (ADR 0046), so the bound covers every worker that may serve it.

    Args:
        max_length: The number of tokens to generate.
        model_names: The requested models, empty when the request accepts any model.
        targeted_worker_count: How many workers the request lists.

    Returns:
        The bound for one generation, before its burn.
    """
    if matched_targeting_applies(targeted_worker_count):
        return MATCHED_TARGETING_PRICE
    multipliers = [model_multiplier(model_name) for model_name in model_names]
    if not multipliers:
        multipliers = [Config.text_commodity_multiplier_ceiling, None]
    return max(_worst_case_price(max_length, multiplier) for multiplier in multipliers)


def _worst_case_price(max_length: int, multiplier: float | None) -> float:
    prices = [
        price(
            TextWork(
                output_tokens=max_length,
                context_tokens=max_length,
                model_multiplier=multiplier,
                trusted_worker=trusted_worker,
                validated_backend=True,
            ),
        )
        for trusted_worker in (True, False)
    ]
    return max(prices)
