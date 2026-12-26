# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Record and read moderator decisions about one user of a service."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, and_, exists, false, func, or_, select
from sqlalchemy.orm import aliased

from horde.classes.base.proxied_account import ProxiedAccountRestriction, RestrictionLevel
from horde.countermeasures import CounterMeasures
from horde.flask import db
from horde.telemetry import emit_log_event

__all__ = [
    "RESTRICTION_EVENT",
    "current_level",
    "find_restriction",
    "list_restrictions",
    "restrict_proxied_account",
]

RESTRICTION_EVENT: str = "horde.moderation.proxied_account.restriction"
"""The structured event emitted for each decision."""


def current_level(service_user_id: ColumnElement[int], proxied_account: ColumnElement[str]) -> ColumnElement[str]:
    """Return the level that applies to the user in the enclosing query's row.

    It is the level of the user's newest decision, or ``none`` without one. For example, after the decisions flagged,
    blocked and none about one user, it is ``none``.
    """
    decision = aliased(ProxiedAccountRestriction)
    newest = (
        select(decision.level)
        .where(decision.service_user_id == service_user_id, decision.proxied_account == proxied_account)
        .order_by(decision.id.desc())
        .limit(1)
        .correlate_except(decision)
        .scalar_subquery()
    )
    return func.coalesce(newest, RestrictionLevel.NONE.value)


def find_restriction(service_user_id: int, proxied_account: str) -> ProxiedAccountRestriction | None:
    """Return the newest decision about a user when it restricts the user, or None."""
    newest = db.session.execute(
        select(ProxiedAccountRestriction)
        .where(
            ProxiedAccountRestriction.service_user_id == service_user_id,
            ProxiedAccountRestriction.proxied_account == proxied_account,
        )
        .order_by(ProxiedAccountRestriction.id.desc())
        .limit(1),
    ).scalar_one_or_none()
    return newest if newest is not None and newest.level != RestrictionLevel.NONE else None


def restrict_proxied_account(
    *,
    service_user_id: int,
    proxied_account: str,
    level: RestrictionLevel,
    reason: str,
    moderator_id: int,
) -> ProxiedAccountRestriction:
    """Record a decision about a user, commit, and emit ``RESTRICTION_EVENT``.

    Returns:
        The new decision.
    """
    decision = ProxiedAccountRestriction(
        service_user_id=service_user_id,
        proxied_account=proxied_account,
        proxied_account_key=CounterMeasures.proxied_account_key(service_user_id, proxied_account),
        level=level.value,
        reason=reason,
        moderator_id=moderator_id,
    )
    db.session.add(decision)
    db.session.commit()
    attributes: dict[str, Any] = {
        "restriction_id": decision.id,
        "service_user_id": service_user_id,
        "proxied_account": proxied_account,
        "moderator_id": moderator_id,
        # Log backends read an attribute named `level` as the record's severity, which would replace INFO.
        "restriction_level": level.value,
        "reason": reason,
    }
    emit_log_event(RESTRICTION_EVENT, attributes)
    return decision


def list_restrictions(
    *,
    limit: int,
    before_id: int | None = None,
    service_user_id: int | None = None,
    proxied_account: str | None = None,
    history: bool = False,
) -> list[ProxiedAccountRestriction]:
    """Return decisions, newest first.

    Args:
        limit: The maximum number of decisions to return.
        before_id: Exclusive descending cursor.
        service_user_id: Only users of this service.
        proxied_account: Only this user of ``service_user_id``, including decisions from which the user's ID was cleared.
        history: Whether to also return superseded decisions and decisions that lifted a restriction.
    """
    decision = ProxiedAccountRestriction
    statement = select(decision).order_by(decision.id.desc()).limit(limit)
    if before_id is not None:
        statement = statement.where(decision.id < before_id)
    if service_user_id is not None:
        statement = statement.where(decision.service_user_id == service_user_id)
        if proxied_account is not None:
            key = CounterMeasures.proxied_account_key(service_user_id, proxied_account)
            by_key = decision.proxied_account_key == key if key is not None else false()
            statement = statement.where(or_(decision.proxied_account == proxied_account, by_key))
    if not history:
        newer = aliased(decision)
        same_user = and_(newer.service_user_id == decision.service_user_id, newer.proxied_account == decision.proxied_account)
        statement = statement.where(
            decision.level != RestrictionLevel.NONE.value,
            # Retention clears the ID only of users who are not restricted.
            decision.proxied_account.is_not(None),
            ~exists().where(same_user, newer.id > decision.id),
        )
    return list(db.session.execute(statement).scalars())
