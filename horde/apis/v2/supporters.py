# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Admin access to membership reports. Responses contain private contact details and must not be cached."""

from __future__ import annotations

from typing import Any

from flask_restx import Resource, inputs, reqparse

import horde.apis.limiter_api as lim
from horde import exceptions as e
from horde.apis.v2.base import api, check_for_admin, models
from horde.apis.v2.moderation import PRIVATE_HEADERS
from horde.flask import db
from horde.limiter import limiter
from horde.supporter_tiers import SupportService
from horde.supporters import get_supporters_view

SUPPORT_SERVICE_CHOICES: str = " or ".join(SupportService)
"""The accepted values of the `service` parameter, as listed in the help text and in the error message."""


class OperationsSupporters(Resource):
    """List active memberships, linked Horde accounts and problems for admin review."""

    decorators = [
        # Limit requests per API key because even a filtered request loads both reports.
        limiter.limit("30/minute", key_func=lim.get_request_api_key_per_method, methods=["GET"]),
    ]

    get_parser = reqparse.RequestParser()
    get_parser.add_argument("apikey", type=str, required=True, help="An admin API key.", location="headers")
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    get_parser.add_argument(
        "service",
        type=str,
        required=False,
        help=f"Choose {SUPPORT_SERVICE_CHOICES}. Omit this parameter to include both.",
        location="args",
    )
    get_parser.add_argument(
        "problems_only",
        type=inputs.boolean,
        default=False,
        help="Show only memberships with problems. Counts still cover all memberships.",
        location="args",
    )

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_supporters,
        code=200,
        description="Active memberships by service",
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self) -> tuple[dict[str, Any], int, dict[str, str]]:
        """List memberships and monthly grants for admins. Check refreshed_at and is_stale before acting on a report.

        Raises:
            e.InvalidAPIKey: The key does not belong to a user.
            e.NotAdmin: The user is not listed in `ADMINS`.
            e.BadRequest: The service is not a value of `SupportService`.
        """
        self.args = self.get_parser.parse_args()
        check_for_admin(api_key=self.args.apikey, operation="GET OperationsSupporters")
        services = list(SupportService)
        if self.args.service is not None:
            if self.args.service not in SupportService:
                raise e.BadRequest(f"service must be {SUPPORT_SERVICE_CHOICES}", rc="InvalidSupportService")
            services = [SupportService(self.args.service)]
        service_views = get_supporters_view(services=services, problems_only=self.args.problems_only)
        supporters = {"services": [service_view.model_dump() for service_view in service_views]}
        # The response no longer depends on ORM objects. Release the connection before marshalling.
        db.session.remove()
        return supporters, 200, PRIVATE_HEADERS
