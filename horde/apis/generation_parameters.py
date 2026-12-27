# SPDX-FileCopyrightText: 2026 AI Horde contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Translate schema-validated image and text parameters into their Python representations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from flask_restx import fields
from flask_restx.model import RawModel

from horde import exceptions as e


def _integer(name: str, value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    raise e.BadRequest(f"params.{name} must be an integer.")


@dataclass(frozen=True)
class GenerationParameters:
    """Prepare generation parameters using the same RESTX model that validates the request."""

    model: RawModel

    def normalize(self, parameters: Mapping[str, Any]) -> dict[str, Any]:
        """Return a copy with integer parameters in the form expected by generation code.

        The JSON Schema draft used by RESTX accepts 30.0 as an integer. RESTX validates the number but leaves the float
        in the parsed dictionary. Use the resolved model so inherited fields follow the same
        rules and continuous parameters and extension data keep their original representation.

        Args:
            parameters: Request or saved style parameters.

        Returns:
            The parameters with integer scalars and integer list elements normalized.

        Raises:
            horde.exceptions.BadRequest: If an integer field cannot be represented without coercion or truncation.
        """
        parameter_fields = self.model.resolved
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
