# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Invariants of the text price in ``horde.classes.kobold.pricing``.

The price does not fall when an input grows, and no generation is charged more than the bound computed for its
request at admission. The sweeps cover the values that matter to the formula: the clamp of the context factor, the
parameter bonus base of 13 and the commodity ceiling. A settled generation counts at most ``max_length`` output tokens
for every outcome (completed, cancelled while streaming, or a chat reply), because the request's ``things`` is its
``max_length``. The bound for one generation therefore covers every outcome.
"""

from __future__ import annotations

import itertools
from typing import Any

import pytest

from horde.classes.kobold import pricing
from horde.config import Config

pytestmark = pytest.mark.unit

TOKEN_COUNTS = (16, 20, 80, 512, 1024, 2048, 4096, 8192, 16384, 32768)
"""Output and prompt token counts from the smallest ``max_length`` past the context factor's clamp at 30."""

MULTIPLIERS = (0.5, 3.0, 8.0, 12.9, 13.0, 14.0, 31.0, 32.0, 62.0, 70.0, 123.0, 405.0)
"""Model multipliers on both sides of the parameter bonus base and the commodity ceiling."""

COMMODITY_CEILING = 32.0
"""The commodity ceiling used by the sweeps."""

SMALL_MODEL = "pricing-small-model"
"""A known model below the commodity ceiling."""

CEILING_MODEL = "pricing-ceiling-model"
"""A known model exactly at the commodity ceiling."""

LARGE_MODEL = "pricing-large-model"
"""A known model above the commodity ceiling."""

UNLISTED_MODEL = "pricing-unlisted-model"
"""A model missing from the model reference."""

REFERENCE = {
    SMALL_MODEL: 8.0,
    CEILING_MODEL: COMMODITY_CEILING,
    LARGE_MODEL: 123.0,
}
"""The stubbed model reference."""


@pytest.fixture(autouse=True)
def stubbed_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the text model reference with ``REFERENCE`` and set the commodity ceiling."""
    from horde.model_reference import model_reference

    monkeypatch.setattr(Config, "text_commodity_multiplier_ceiling", COMMODITY_CEILING)
    monkeypatch.setattr(model_reference, "is_known_text_model", lambda model_name: model_name in REFERENCE)
    monkeypatch.setattr(model_reference, "get_text_model_multiplier", lambda model_name: REFERENCE.get(model_name, 1))


def _work(**fields: Any) -> pricing.TextWork:
    """Return a generation priced with test defaults, overridden by ``fields``."""
    defaults: dict[str, Any] = {
        "output_tokens": 80,
        "context_tokens": 80,
        "model_multiplier": 13.0,
        "trusted_worker": True,
        "validated_backend": True,
    }
    return pricing.TextWork(**{**defaults, **fields})


class TestPriceGrowsWithItsInputs:
    @pytest.mark.parametrize("multiplier", (*MULTIPLIERS, None))
    @pytest.mark.parametrize("trusted_worker", (True, False))
    def test_more_output_tokens_never_lower_the_price(self, multiplier: float | None, trusted_worker: bool) -> None:
        for context_tokens in TOKEN_COUNTS:
            prices = [
                pricing.price(
                    _work(
                        output_tokens=output_tokens,
                        context_tokens=context_tokens,
                        model_multiplier=multiplier,
                        trusted_worker=trusted_worker,
                    ),
                )
                for output_tokens in TOKEN_COUNTS
            ]
            assert prices == sorted(prices), (multiplier, trusted_worker, context_tokens)

    @pytest.mark.parametrize("multiplier", (*MULTIPLIERS, None))
    @pytest.mark.parametrize("trusted_worker", (True, False))
    def test_a_longer_prompt_never_lowers_the_price(self, multiplier: float | None, trusted_worker: bool) -> None:
        for output_tokens in TOKEN_COUNTS:
            prices = [
                pricing.price(
                    _work(
                        output_tokens=output_tokens,
                        context_tokens=context_tokens,
                        model_multiplier=multiplier,
                        trusted_worker=trusted_worker,
                    ),
                )
                for context_tokens in TOKEN_COUNTS
            ]
            assert prices == sorted(prices), (multiplier, trusted_worker, output_tokens)

    @pytest.mark.parametrize("validated_backend", (True, False))
    def test_a_larger_known_model_never_lowers_the_price(self, validated_backend: bool) -> None:
        for output_tokens, context_tokens in itertools.product(TOKEN_COUNTS, TOKEN_COUNTS):
            prices = [
                pricing.price(
                    _work(
                        output_tokens=output_tokens,
                        context_tokens=context_tokens,
                        model_multiplier=multiplier,
                        validated_backend=validated_backend,
                    ),
                )
                for multiplier in MULTIPLIERS
            ]
            assert prices == sorted(prices), (output_tokens, context_tokens)

    def test_a_validated_backend_never_lowers_the_price(self) -> None:
        for output_tokens, context_tokens, multiplier in itertools.product(TOKEN_COUNTS, TOKEN_COUNTS, MULTIPLIERS):
            sizes = {"output_tokens": output_tokens, "context_tokens": context_tokens, "model_multiplier": multiplier}
            assert pricing.price(_work(**sizes, validated_backend=False)) <= pricing.price(_work(**sizes))

    @pytest.mark.parametrize(
        "model_names",
        [
            pytest.param([], id="no-model"),
            pytest.param([SMALL_MODEL], id="small-model"),
            pytest.param([LARGE_MODEL], id="large-model"),
            pytest.param([UNLISTED_MODEL], id="unlisted-model"),
        ],
    )
    def test_a_longer_max_length_never_lowers_the_bound(self, model_names: list[str]) -> None:
        bounds = [
            pricing.generation_bound(max_length=max_length, model_names=model_names, targeted_worker_count=0) for max_length in TOKEN_COUNTS
        ]
        assert bounds == sorted(bounds)


def _servable_multipliers(model_names: list[str]) -> list[float | None]:
    """Return the multipliers of every model that may serve a request for ``model_names``.

    A request without a model may be served by a known model up to the commodity ceiling or by an unknown model
    (ADR 0046). A request with models is served by one of them.
    """
    if not model_names:
        return [multiplier for multiplier in MULTIPLIERS if multiplier <= COMMODITY_CEILING] + [None]
    return [REFERENCE.get(model_name) for model_name in model_names]


@pytest.mark.parametrize(
    "model_names",
    [
        pytest.param([], id="no-model"),
        pytest.param([SMALL_MODEL], id="small-model"),
        pytest.param([CEILING_MODEL], id="ceiling-model"),
        pytest.param([LARGE_MODEL], id="large-model"),
        pytest.param([UNLISTED_MODEL], id="unlisted-model"),
        pytest.param([SMALL_MODEL, LARGE_MODEL], id="small-and-large-models"),
        pytest.param([UNLISTED_MODEL, SMALL_MODEL], id="unlisted-and-small-models"),
    ],
)
class TestChargeWithinBound:
    def test_no_generation_is_charged_more_than_its_bound(self, model_names: list[str]) -> None:
        """Every servable model, worker trust, backend, output and prompt up to ``max_length`` is priced within the
        bound."""
        for max_length in TOKEN_COUNTS:
            bound = pricing.generation_bound(max_length=max_length, model_names=model_names, targeted_worker_count=0)
            counts = [count for count in TOKEN_COUNTS if count <= max_length]
            for multiplier, trusted_worker, validated_backend, output_tokens, context_tokens in itertools.product(
                _servable_multipliers(model_names),
                (True, False),
                (True, False),
                counts,
                counts,
            ):
                charge = pricing.price(
                    pricing.TextWork(
                        output_tokens=output_tokens,
                        context_tokens=context_tokens,
                        model_multiplier=multiplier,
                        trusted_worker=trusted_worker,
                        validated_backend=validated_backend,
                    ),
                )
                assert charge <= bound, (max_length, multiplier, trusted_worker, validated_backend, output_tokens)
