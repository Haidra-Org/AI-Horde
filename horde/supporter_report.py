# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Store one admin report per service, including active memberships without a Horde account.

The refresh jobs write separate caches for benefits. A report failure does not undo a cache update.
Report entries contain names and email addresses. Keep entries and exception messages out of logs.
"""

from __future__ import annotations

import enum
import functools
from collections.abc import Callable, Collection
from datetime import datetime, timedelta

from pydantic import BaseModel, ConfigDict, ValidationError

from horde.horde_redis import horde_redis as hr
from horde.logger import logger
from horde.supporter_tiers import SUPPORTER_REFRESH_INTERVAL_SECONDS, SupportService
from horde.utils import naive_utcnow


class SupporterProblem(enum.StrEnum):
    """Problem labels returned by the admin API."""

    UNLINKED = "unlinked"
    """The membership does not have a matching Horde user, so nobody gets its benefits."""
    USER_NOT_FOUND = "user_not_found"
    """The membership is linked to a user ID that does not exist."""
    UNREADABLE = "unreadable"
    """The record could not be read, such as a note that is not JSON or an invalid user ID."""
    UNKNOWN_TIER = "unknown_tier"
    """The amount or product does not match a tier, so the membership does not grant kudos."""
    NO_ALIAS = "no_alias"
    """The tier has a public credit, but the supporter does not have a name that can be published and is not listed."""
    LINKED_BY_EMAIL = "linked_by_email"
    """The Stripe customer email matched a contact field that the Horde user can edit."""
    DUPLICATE = "duplicate"
    """Several memberships at one service are linked to the same user, and only the last one read is in effect."""
    NOT_LOADED = "not_loaded"
    """The local cache lacks an entry for this user and service. The row shows zero kudos and no public credit."""
    BOTH_SERVICES = "both_services"
    """Both reports have a membership in effect for this user."""
    GRANTS_BEHIND = "grants_behind"
    """More than one monthly grant is due to the user."""


class SupporterLink(enum.StrEnum):
    """The ways a membership is linked to a Horde user."""

    NOTE = "note"
    """The user ID in the note of a Patreon member."""
    METADATA = "metadata"
    """The user ID in the metadata of a Stripe subscription."""
    EMAIL = "email"
    """The email address of a Stripe customer, matched against the contact field of a user."""


UNEXPECTED_RESPONSE_ERROR_CLASS: str = "UnexpectedResponse"
"""The error class recorded when a service returns a response that the refresh cannot read as a list of supporters."""

STALE_AFTER_REFRESH_INTERVALS: int = 2
"""Allow an extra interval for a slow refresh before marking the report stale based on age."""


def order_problems(problems: Collection[SupporterProblem]) -> tuple[SupporterProblem, ...]:
    """Return the given problems without repeats, in the order of `SupporterProblem`."""
    return tuple(problem for problem in SupporterProblem if problem in problems)


class SupporterReportEntry(BaseModel):
    """Represents one active membership at a support service, as read by one refresh."""

    model_config = ConfigDict(frozen=True, extra="ignore", use_attribute_docstrings=True)

    source_id: str
    """The Patreon member ID or the Stripe subscription ID."""
    name: str | None = None
    """The supporter's name at the service."""
    email: str | None = None
    """The supporter's email address at the service."""
    user_id: int | None = None
    """The linked Horde user ID, or None when the membership is unlinked or unreadable."""
    linked_by: SupporterLink | None = None
    """How the membership was linked to the user, or None without a user ID."""
    tier: str | None = None
    """The title of the Patreon tier or the name of the Stripe product."""
    months_between_charges: int | None = None
    """The number of months covered by one payment, or None when the service did not report a whole number of months."""
    reported_amount: float | None = None
    """Patreon entitlement for the billing period in currency units, or None for Stripe."""
    monthly_amount: float | None = None
    """Monthly amount used to calculate Patreon benefits, or None for Stripe."""
    in_effect: bool = False
    """True when the refresh wrote this membership to the cache of the service as the user's entry."""
    problems: tuple[SupporterProblem, ...] = ()
    """The problems found by the refresh. The view adds the problems that depend on the user or on another service."""


class SupporterRefreshFailure(BaseModel):
    """Most recent recorded refresh failure for one service."""

    model_config = ConfigDict(frozen=True, extra="ignore", use_attribute_docstrings=True)

    failed_at: datetime
    """When the refresh failed, in UTC."""
    error_class: str
    """The class name of the error. The message is not kept, because it can contain personal data."""


class _StoredSupporterReport(BaseModel):
    """Represents the value saved under the report key of a service."""

    model_config = ConfigDict(frozen=True, extra="ignore", use_attribute_docstrings=True)

    refreshed_at: datetime
    """When the entries were read from the service, in UTC."""
    entries: tuple[SupporterReportEntry, ...]
    """Active memberships in the order returned by the service."""


class SupporterReport(BaseModel):
    """Represents the saved report of one service, with the last failed refresh."""

    model_config = ConfigDict(frozen=True, use_attribute_docstrings=True)

    service: SupportService
    """Source of the membership records."""
    refreshed_at: datetime | None = None
    """When the entries were read from the service, in UTC, or None when the report was never saved or is unreadable."""
    entries: tuple[SupporterReportEntry, ...] = ()
    """The active memberships of the last successful refresh."""
    last_failure: SupporterRefreshFailure | None = None
    """The last failed refresh, which can be older than the entries."""
    is_readable: bool = True
    """False when a saved report exists and could not be read, so the entries are missing."""

    def is_stale_at(self, now: datetime) -> bool:
        """Return True for an unreadable report, a failure since the last success or an overdue refresh.

        Compare the report age with two refresh intervals to detect stopped jobs and missed Redis writes.
        If both the report and failure record are absent, return False. Pass `now` in UTC without a timezone.
        """
        if not self.is_readable:
            return True
        if self.last_failure is not None and (self.refreshed_at is None or self.last_failure.failed_at > self.refreshed_at):
            return True
        if self.refreshed_at is None:
            return False
        refresh_interval = timedelta(seconds=SUPPORTER_REFRESH_INTERVAL_SECONDS[self.service])
        return now - self.refreshed_at > STALE_AFTER_REFRESH_INTERVALS * refresh_interval


def _report_key(service: SupportService) -> str:
    """Return the Redis key of a service's report."""
    return f"{service.value}_report"


def _failure_key(service: SupportService) -> str:
    """Return the Redis key of a service's last failed refresh.

    The failure has its own key so that recording it does not read and rewrite the entries.
    """
    return f"{service.value}_report_failure"


def save_supporter_report(*, service: SupportService, build_entries: Callable[[], list[SupporterReportEntry]]) -> None:
    """Save the admin report after the job updates the benefits cache.

    Record exceptions without propagating them to the job. The Redis client can log a failed write without
    raising an exception. In that case the old report ages until `SupporterReport.is_stale_at` returns True.

    Args:
        service: The service that was refreshed.
        build_entries: Returns one entry for each active membership of the refresh.
    """
    try:
        report = _StoredSupporterReport(refreshed_at=naive_utcnow(), entries=tuple(build_entries()))
        hr.horde_r_set(_report_key(service), report.model_dump_json())
    except Exception as err:
        logger.error(f"The {service.value} supporter report could not be saved: {type(err).__name__}")
        record_refresh_failure(service=service, error_class=type(err).__name__)


def record_refresh_failure(*, service: SupportService, error_class: str) -> None:
    """Record a failed refresh without changing the saved report. Log any write exception and suppress it.

    Args:
        service: The service whose refresh failed.
        error_class: The class name of the error. An error message must not be passed, because it can contain personal
            data.
    """
    try:
        failure = SupporterRefreshFailure(failed_at=naive_utcnow(), error_class=error_class)
        hr.horde_r_set(_failure_key(service), failure.model_dump_json())
    except Exception as err:
        logger.error(f"The failed {service.value} supporter refresh could not be recorded: {type(err).__name__}")


def recording_refresh_failure[**Parameters, Result](
    service: SupportService,
) -> Callable[[Callable[Parameters, Result]], Callable[Parameters, Result]]:
    """Wrap a refresh job to record the exception class before re-raising the exception.

    Args:
        service: The service refreshed by the job.
    """

    def decorator(refresh: Callable[Parameters, Result]) -> Callable[Parameters, Result]:
        @functools.wraps(refresh)
        def wrapper(*args: Parameters.args, **kwargs: Parameters.kwargs) -> Result:
            try:
                return refresh(*args, **kwargs)
            except Exception as err:
                record_refresh_failure(service=service, error_class=type(err).__name__)
                raise

        return wrapper

    return decorator


def load_supporter_report(service: SupportService) -> SupporterReport:
    """Return the last saved memberships and failure record for this service.

    The local Redis cache can lag writes by a few seconds. Missing and unreadable reports both yield empty
    entries and a null refresh time. Only an unreadable report sets `is_readable` to False.
    """
    stored_report: _StoredSupporterReport | None = None
    last_failure: SupporterRefreshFailure | None = None
    is_readable = True
    raw_report = hr.horde_r_get(_report_key(service))
    if raw_report is not None:
        try:
            stored_report = _StoredSupporterReport.model_validate_json(raw_report)
        except ValidationError as err:
            # The message of a validation error quotes the stored values, which include names and email addresses.
            logger.error(f"The {service.value} supporter report could not be read: {type(err).__name__}")
            is_readable = False
    raw_failure = hr.horde_r_get(_failure_key(service))
    if raw_failure is not None:
        try:
            last_failure = SupporterRefreshFailure.model_validate_json(raw_failure)
        except ValidationError as err:
            logger.error(f"The failed {service.value} supporter refresh could not be read: {type(err).__name__}")
    return SupporterReport(
        service=service,
        refreshed_at=stored_report.refreshed_at if stored_report is not None else None,
        entries=stored_report.entries if stored_report is not None else (),
        last_failure=last_failure,
        is_readable=is_readable,
    )
