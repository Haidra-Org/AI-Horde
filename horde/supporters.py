# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Build public supporter credits and the admin membership view.

The admin view combines saved membership reports with account data and this server's cached benefits.
After a refresh, the report can show a new tier before the local cache reflects the change.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import selectinload

from horde.classes.base.user import User, next_monthly_grant_due
from horde.flask import db
from horde.supporter_caches import SUPPORTER_CACHES
from horde.supporter_report import (
    SupporterProblem,
    SupporterReport,
    SupporterReportEntry,
    load_supporter_report,
    order_problems,
)
from horde.supporter_tiers import SupporterCredit, SupportService
from horde.utils import naive_utcnow


@dataclass(frozen=True)
class SupporterCredits:
    """Represents the financial supporters to credit in public."""

    patron_names: list[str]
    """The names of the supporters whose tier is credited as a patron."""
    sponsors: list[dict[str, str | None]]
    """The `name` and `url` of each supporter whose tier is credited as a sponsor. The `url` is None without a link."""


def get_supporter_credits() -> SupporterCredits:
    """Return public credits from this server's supporter caches.

    Returns:
        Patrons and sponsors grouped by service in `SUPPORTER_CACHES` order.
    """
    return SupporterCredits(
        patron_names=[patron_name for cache in SUPPORTER_CACHES.values() for patron_name in cache.get_patron_names()],
        sponsors=[sponsor for cache in SUPPORTER_CACHES.values() for sponsor in cache.get_sponsors()],
    )


class SupporterRow(SupporterReportEntry):
    """One active membership with cached benefits and account totals. Several rows can share the same account."""

    service: SupportService
    """The service of the membership."""
    problems: tuple[SupporterProblem, ...] = ()
    """Problems detected during refresh and at request time, in the order of `SupporterProblem`."""
    username: str | None = None
    """The name of the linked user, or None when the membership does not have a user or the user does not exist."""
    monthly_grant: int = 0
    """Monthly kudos from this membership, or zero if it is missing from the local cache or is not in effect."""
    credit: SupporterCredit = SupporterCredit.NONE
    """The section of the sponsors page for this membership."""
    public_name: str | None = None
    """The name listed on the sponsors page, or None when the supporter is not listed."""
    manual_monthly_kudos: int | None = None
    """The monthly kudos set on the user by an admin."""
    total_monthly_grant: int | None = None
    """Monthly kudos from all sources. This account total repeats on each membership row."""
    last_received: datetime | None = None
    """When the user's last monthly grant was due."""
    next_due: datetime | None = None
    """When the user's next monthly grant is due. It is None before the first grant and for a user without a grant."""
    grants_behind: int | None = None
    """Additional grants due after the next one. Zero means at most one grant is due."""


class SupporterServiceView(BaseModel):
    """Memberships from one service with report timestamps and counts before filtering."""

    model_config = ConfigDict(frozen=True, use_attribute_docstrings=True)

    service: SupportService
    """The service."""
    refreshed_at: datetime | None
    """When the supporters were read from the service, or None when a report was never saved or is unreadable."""
    last_failure_at: datetime | None
    """When a refresh last failed, or None when a failure was never recorded."""
    last_failure_class: str | None
    """Error class of the last recorded failure."""
    is_stale: bool
    """True for an unreadable or outdated report. Check `refreshed_at` separately for a missing report."""
    supporter_count: int
    """The number of active memberships in the report, before `problems_only` is applied."""
    problem_count: int
    """The number of active memberships with a problem."""
    supporters: tuple[SupporterRow, ...] = ()
    """Matching memberships in the order returned by the service."""


@dataclass(frozen=True)
class _UserGrantStatus:
    """Monthly grant amount and schedule for one Horde account."""

    total_monthly_grant: int
    """Kudos per grant, calculated by `User.calculate_monthly_kudos`."""
    grants_due: int
    """Number of grants due now, including the next one."""
    next_due: datetime | None
    """When the next grant is due, or None before the first grant and for a grant of 0."""


def count_monthly_grants_due(*, total_monthly_grant: int, last_received: datetime | None, now: datetime) -> int:
    """Count the grants due at `now` under the schedule in `User.receive_monthly_kudos`.

    The calculation uses the current grant amount for the entire period, including any gaps in support.

    Args:
        total_monthly_grant: Kudos per month. A zero total leaves the schedule unchanged.
        last_received: When the user's last grant was due, or None before the first grant.
        now: The current time in UTC, without a timezone.

    Returns:
        Zero for a zero total. Otherwise, the first grant is due immediately and starts the monthly schedule.
    """
    if total_monthly_grant == 0:
        return 0
    if last_received is None:
        return 1
    grants_due = 0
    # Advance one month per grant. In a non-leap year, January 31 advances to February 28 and then March 28.
    # Adding two months in one step would give March 31.
    while now > next_monthly_grant_due(last_received):
        last_received = next_monthly_grant_due(last_received)
        grants_due += 1
    return grants_due


def _load_linked_users(reports: Collection[SupporterReport]) -> dict[int, User]:
    """Return linked users by ID with their roles loaded for the moderator grant calculation."""
    linked_user_ids = {entry.user_id for report in reports for entry in report.entries if entry.user_id is not None}
    if not linked_user_ids:
        return {}
    users = db.session.query(User).options(selectinload(User.roles)).filter(User.id.in_(linked_user_ids)).all()
    return {user.id: user for user in users}


def _user_grant_status(user: User, now: datetime) -> _UserGrantStatus:
    """Return the grant status of a user at the given time, in UTC without a timezone."""
    total_monthly_grant = user.calculate_monthly_kudos()
    last_received = user.monthly_kudos_last_received
    has_next_grant = last_received is not None and total_monthly_grant != 0
    return _UserGrantStatus(
        total_monthly_grant=total_monthly_grant,
        grants_due=count_monthly_grants_due(total_monthly_grant=total_monthly_grant, last_received=last_received, now=now),
        next_due=next_monthly_grant_due(last_received) if has_next_grant else None,
    )


def _supporter_row(
    *,
    service: SupportService,
    entry: SupporterReportEntry,
    user: User | None,
    grant_status: _UserGrantStatus | None,
    has_several_services: bool,
) -> SupporterRow:
    """Combine a saved membership with local benefits and the linked account's grant schedule.

    Args:
        service: The service of the entry.
        entry: The entry saved by the refresh.
        user: The linked user, or None when the entry does not have a user ID or the user does not exist.
        grant_status: The grant status of the linked user, or None without a user.
        has_several_services: True when the linked user has a membership in effect at more than one service.
    """
    problems = set(entry.problems)
    monthly_grant = 0
    credit = SupporterCredit.NONE
    public_name = None
    # A membership that is not in effect was replaced in the cache by another one of the same user, or never written.
    if entry.in_effect and entry.user_id is not None:
        cache = SUPPORTER_CACHES[service]
        benefits = cache.get_benefits(entry.user_id)
        if benefits is None:
            # Each node reloads its cache on a timer, so a membership of the latest refresh can be missing for a while.
            problems.add(SupporterProblem.NOT_LOADED)
        else:
            monthly_grant = benefits.monthly_kudos
            credit = benefits.credit
            public_name = cache.get_credited_name(entry.user_id)
        if has_several_services:
            problems.add(SupporterProblem.BOTH_SERVICES)
    if entry.user_id is not None and user is None:
        problems.add(SupporterProblem.USER_NOT_FOUND)
    grants_behind = None
    if grant_status is not None:
        grants_behind = max(grant_status.grants_due - 1, 0)
        if entry.in_effect and grants_behind > 0:
            problems.add(SupporterProblem.GRANTS_BEHIND)
    return SupporterRow(
        **entry.model_dump(exclude={"problems"}),
        service=service,
        problems=order_problems(problems),
        username=user.username if user is not None else None,
        monthly_grant=monthly_grant,
        credit=credit,
        public_name=public_name,
        manual_monthly_kudos=user.monthly_kudos if user is not None else None,
        total_monthly_grant=grant_status.total_monthly_grant if grant_status is not None else None,
        last_received=user.monthly_kudos_last_received if user is not None else None,
        next_due=grant_status.next_due if grant_status is not None else None,
        grants_behind=grants_behind,
    )


def get_supporters_view(
    *,
    services: Collection[SupportService] = tuple(SupportService),
    problems_only: bool = False,
) -> list[SupporterServiceView]:
    """Build the admin view for the requested services.

    Read both reports even for a single service to detect accounts with benefits from both. The rows contain
    private names and email addresses. Return them only to admins and keep them out of logs.

    Args:
        services: The services to return.
        problems_only: When True, the rows without a problem are left out. The counts still cover every row.

    Returns:
        One block for each service, in the order of `SupportService`. A service whose report was never saved has an
        empty block without a refresh time.
    """
    reports = {service: load_supporter_report(service) for service in SupportService}
    users = _load_linked_users(reports.values())
    now = naive_utcnow()
    grant_statuses = {user_id: _user_grant_status(user, now) for user_id, user in users.items()}
    services_in_effect_by_user = Counter(
        entry.user_id for report in reports.values() for entry in report.entries if entry.in_effect and entry.user_id is not None
    )
    service_views = []
    for service in SupportService:
        if service not in services:
            continue
        report = reports[service]
        rows = [
            _supporter_row(
                service=service,
                entry=entry,
                user=users.get(entry.user_id) if entry.user_id is not None else None,
                grant_status=grant_statuses.get(entry.user_id) if entry.user_id is not None else None,
                has_several_services=services_in_effect_by_user[entry.user_id] > 1,
            )
            for entry in report.entries
        ]
        rows_with_problems = [row for row in rows if row.problems]
        service_views.append(
            SupporterServiceView(
                service=service,
                refreshed_at=report.refreshed_at,
                last_failure_at=report.last_failure.failed_at if report.last_failure is not None else None,
                last_failure_class=report.last_failure.error_class if report.last_failure is not None else None,
                is_stale=report.is_stale_at(now),
                supporter_count=len(rows),
                problem_count=len(rows_with_problems),
                supporters=tuple(rows_with_problems if problems_only else rows),
            ),
        )
    return service_views
