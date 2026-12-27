# SPDX-FileCopyrightText: 2026 AI Horde contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Translate schema-validated image and text parameters into their Python representations."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, cast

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
            self.validate(candidate, api)
            return self.normalize(candidate)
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
            horde.exceptions.BadRequest: If an integer or image seed cannot be converted.
        """
        parameter_fields = cast(Mapping[str, fields.Raw], self.model.resolved)
        normalized = dict(parameters)
        for name, value in parameters.items():
            field = parameter_fields.get(name)
            # Only the image model declares a string seed. Chat carries an integer extension
            # with the same name. Keep the original string for request reporting and cache keys.
            if name == "seed" and isinstance(field, fields.String) and value:
                try:
                    parse_image_seed(value)
                except ValueError as error:
                    raise e.BadRequest("params.seed cannot be converted to an image seed.", rc="BadSeed") from error
            elif isinstance(field, fields.Integer):
                normalized[name] = _integer(name, value)
            elif isinstance(field, fields.List) and isinstance(field.container, fields.Integer):
                if not isinstance(value, list):
                    raise e.BadRequest(f"params.{name} must be a list of integers.")
                normalized[name] = [_integer(name, element) for element in value]
        return normalized
