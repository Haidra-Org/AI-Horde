# SPDX-FileCopyrightText: 2026 AI Horde contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Translate schema-validated image and text parameters into their Python representations."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, cast, override

from flask_restx import Api, fields
from flask_restx.model import Model, OrderedModel
from werkzeug.exceptions import BadRequest

from horde import exceptions as e
from horde.classes.base.style_application import CLIENT_OWNED_PARAMETER
from horde.utils import parse_image_seed


def _integer(name: str, value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise e.BadRequest(f"params.{name} must be an integer.")


@dataclass(frozen=True)
class GenerationParameters:
    """Prepare generation parameters using the same RESTX model that validates the request."""

    model: Model | OrderedModel

    def validate(self, parameters: Mapping[str, Any], api: Api | None) -> None:
        """Check params arriving outside a native generation request, such as chat or a style.

        Args:
            parameters: The parameters the service will interpret.
            api: RESTX API supplying the nested model registry and format checks.

        Raises:
            RuntimeError: If the resource has no API to resolve its models.
            BadRequest: If the generation schema rejects a field.
        """
        if api is None:
            raise RuntimeError("Generation parameter validation requires a registered RESTX API.")
        self.model.validate(parameters, api.refresolver, api.format_checker)

    def prepare_style(self, parameters: Mapping[str, Any], api: Api | None, *, stored_style_name: str | None = None) -> dict[str, Any]:
        """Validate a style against the generation model before merging or interpreting it.

        Style schemas omit some generation fields and permit extensions. The generation model
        checks the fields declared for generation while allowing extensions to pass through.

        Args:
            parameters: The submitted or stored style params.
            api: RESTX API that resolves references to nested parameter models.
            stored_style_name: Set only when reading saved parameters, including an omitted PATCH field.

        Returns:
            Independent generation parameters without the request-owned batch count.

        Raises:
            BadRequest: For invalid submitted parameters or an unusable saved style.
        """
        # Generation can mutate nested values. Never share them with a persistent style.
        candidate = deepcopy(dict(parameters))
        candidate.pop(CLIENT_OWNED_PARAMETER, None)
        try:
            return self._prepare_style(candidate, api)
        except BadRequest as error:
            payload = getattr(error, "data", {})
            errors = payload.get("errors", {})
            if stored_style_name is None:
                if errors:
                    payload["errors"] = {f"params.{path}": reason for path, reason in errors.items()}
                raise
            # A saved style can contain private values. Identify the fields without echoing them.
            paths = ", ".join(f"params.{path}" for path in errors) or "params"
            raise e.BadRequest(
                f"Style '{stored_style_name}' has invalid stored {paths}. The owner can PATCH the style with corrected params.",
                rc="StyleDeclarationInvalid",
            ) from error

    def _prepare_style(self, candidate: dict[str, Any], api: Api | None) -> dict[str, Any]:
        self.validate(candidate, api)
        return self.normalize(candidate)

    def normalize(self, parameters: Mapping[str, Any]) -> dict[str, Any]:
        """Check runtime conversions and return a copy with normalized integer parameters.

        The JSON Schema draft used by RESTX accepts 30.0 as an integer. RESTX validates the number but leaves the float
        in the parsed dictionary. Use the resolved model so inherited fields follow the same
        rules and continuous parameters and extension data keep their original representation.

        Args:
            parameters: Request or saved style parameters.

        Returns:
            The parameters with integer scalars and integer list elements normalized.

        Raises:
            horde.exceptions.BadRequest: If an integer cannot be converted.
        """
        parameter_fields = cast(Mapping[str, fields.Raw], self.model.resolved)
        normalized = dict(parameters)
        for name, value in parameters.items():
            field = parameter_fields.get(name)
            if isinstance(field, fields.Integer):
                normalized[name] = _integer(name, value)
            elif isinstance(field, fields.List) and isinstance(field.container, fields.Integer):
                if not isinstance(value, list):
                    raise e.BadRequest(f"params.{name} must be a list of integers.")
                normalized[name] = [_integer(name, element) for element in value]
        return normalized


class ImageGenerationParameters(GenerationParameters):
    """Preserve the image seed and optional settings accepted by older style endpoints."""

    @override
    def _prepare_style(self, candidate: dict[str, Any], api: Api | None) -> dict[str, Any]:
        # These generation-only fields were optional in the original style payload. Keep
        # explicit nulls, including seed_variation, whose presence draws one seed per batch.
        nullable = ("seed", "seed_variation", "control_type", "control_strength", "image_is_control", "return_control_map", "extra_texts")
        legacy = {name: candidate.pop(name) for name in nullable if name in candidate and candidate[name] is None}
        seed = candidate.get("seed")
        # Integer seeds already fit the waiting prompt's signed BIGINT and pass through unchanged.
        # Rewriting them as strings would change the output for negative or wide seeds.
        if type(seed) is int and -(2**63) <= seed < 2**63:
            legacy["seed"] = candidate.pop("seed")
        variation = candidate.get("seed_variation")
        if type(variation) in (int, float) and variation == 0:
            del candidate["seed_variation"]
            legacy["seed_variation"] = 0
        return super()._prepare_style(candidate, api) | legacy

    @override
    def normalize(self, parameters: Mapping[str, Any]) -> dict[str, Any]:
        """Check seed conversion while retaining the original string for reporting and cache keys.

        Args:
            parameters: Schema-validated image parameters.

        Returns:
            The normalized image parameters.

        Raises:
            horde.exceptions.BadRequest: If the seed or an integer cannot be converted.
        """
        seed = parameters.get("seed")
        if seed:
            try:
                parse_image_seed(seed)
            except ValueError as error:
                raise e.BadRequest("params.seed cannot be converted to an image seed.", rc="BadSeed") from error
        return super().normalize(parameters)
