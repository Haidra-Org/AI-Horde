# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Locust entry point for the service account scenario.

The scenario runs ``ServiceRequester`` and ``ServiceModerator`` (see ``locustsuite.users.service_accounts``) with fixed
counts from the command line. The suite's ``test_start`` handler parses the model names, so ``locustsuite.events`` is
imported before the handlers below.

At test start the scenario uses the moderator key to block and flag the configured shares of the simulated end users. With
``--service-proxied-concurrency``, it also sets the service account's limit per end user. At test stop the scenario cancels
the remaining requests, clears the restrictions and restores the limit. The scenario runs in one Locust process.

Usage:
    locust -f tests/stress/locustfile_service_accounts.py --host https://dev.example \\
        --headless --users 21 --spawn-rate 5 --run-time 10m --horde-models "Some Model" \\
        --service-account-api-key S --service-proxy-passkey P --service-moderator-api-key M \\
        --service-proxied-concurrency 3 --service-requesters 20 --service-moderators 1

The run passes when the Locust statistics do not show failures and the exit code is 0. A failed cleanup is logged and
changes only the exit code. Expected refusals are counted under separate ``[expected]`` names, and the checks are counted
under ``[invariant]`` names.
"""

# ruff: noqa: I001
from __future__ import annotations

import logging

from locust import events
from locust.exception import StopTest

from locustsuite import events as _suite_events  # noqa: F401
from locustsuite.users.service_accounts import (
    ServiceModerator,
    ServiceRequester,
    clean_up_service_accounts,
    configure_service_accounts,
)

__all__ = ["ServiceModerator", "ServiceRequester"]

logger = logging.getLogger(__name__)


@events.init_command_line_parser.add_listener
def _add_service_account_arguments(parser) -> None:
    group = parser.add_argument_group("AI Horde Service Account Scenario")
    group.add_argument(
        "--service-account-api-key",
        type=str,
        env_var="HORDE_SERVICE_ACCOUNT_API_KEY",
        default="",
        help="API key of the service account that sends and pays for the requests.",
    )
    group.add_argument(
        "--service-proxy-passkey",
        type=str,
        env_var="HORDE_SERVICE_PROXY_PASSKEY",
        default="",
        help="Proxy passkey of the service account. Without it, the end users' addresses are not forwarded.",
    )
    group.add_argument(
        "--service-moderator-api-key",
        type=str,
        env_var="HORDE_SERVICE_MODERATOR_API_KEY",
        default="",
        help="API key of a moderator account. It is required for setup, cleanup and the moderator users.",
    )
    group.add_argument(
        "--service-end-users",
        type=int,
        env_var="HORDE_SERVICE_END_USERS",
        default=200,
        help="The number of simulated end users.",
    )
    group.add_argument(
        "--service-blocked-share",
        type=float,
        env_var="HORDE_SERVICE_BLOCKED_SHARE",
        default=0.05,
        help="The share of end users that are blocked for the whole run.",
    )
    group.add_argument(
        "--service-flagged-share",
        type=float,
        env_var="HORDE_SERVICE_FLAGGED_SHARE",
        default=0.05,
        help="The share of end users that are flagged for the whole run.",
    )
    group.add_argument(
        "--service-proxied-concurrency",
        type=int,
        env_var="HORDE_SERVICE_PROXIED_CONCURRENCY",
        default=0,
        help="The service account's limit per end user during the run. 0 leaves the account's current setting.",
    )
    group.add_argument(
        "--service-style",
        type=str,
        env_var="HORDE_SERVICE_STYLE",
        default="",
        help="Name or ID of a style whose shared key pays for a share of the requests.",
    )
    group.add_argument(
        "--service-style-kind",
        choices=("image", "text"),
        env_var="HORDE_SERVICE_STYLE_KIND",
        default="image",
        help="The request type of --service-style.",
    )
    group.add_argument(
        "--service-style-share",
        type=float,
        env_var="HORDE_SERVICE_STYLE_SHARE",
        default=0.2,
        help="The share of single requests that use --service-style.",
    )
    group.add_argument(
        "--service-text-share",
        type=float,
        env_var="HORDE_SERVICE_TEXT_SHARE",
        default=0.5,
        help="The share of text requests among the requests without a style. The others are image requests.",
    )
    group.add_argument(
        "--service-grace-seconds",
        type=float,
        env_var="HORDE_SERVICE_GRACE_SECONDS",
        default=1.0,
        help="Seconds after a moderator decision during which the end user's restriction is not checked.",
    )
    group.add_argument(
        "--service-warmup-seconds",
        type=float,
        env_var="HORDE_SERVICE_WARMUP_SECONDS",
        default=30.0,
        help="Seconds after the start during which refusals by the key's ordinary limit of two submits per second are expected.",
    )
    for flag, env_var, cls_name in (
        ("--service-requesters", "HORDE_SERVICE_REQUESTERS", "ServiceRequester"),
        ("--service-moderators", "HORDE_SERVICE_MODERATORS", "ServiceModerator"),
    ):
        group.add_argument(flag, type=int, env_var=env_var, default=0, help=f"Concurrent {cls_name} users (0 means weight-based).")


def _clean_up(environment) -> None:
    problems = clean_up_service_accounts()
    for problem in problems:
        logger.error("Cleanup: %s", problem)
    if problems:
        environment.process_exit_code = 1


@events.test_start.add_listener
def _configure(environment, **_kwargs) -> None:
    options = environment.parsed_options
    ServiceRequester.fixed_count = options.service_requesters
    ServiceModerator.fixed_count = options.service_moderators
    try:
        configure_service_accounts(environment)
    except Exception as error:
        logger.error("The service account scenario cannot start: %s", error)
        _clean_up(environment)
        environment.process_exit_code = 1
        raise StopTest from error


@events.test_stop.add_listener
def _restore_target(environment, **_kwargs) -> None:
    _clean_up(environment)
