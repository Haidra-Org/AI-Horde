# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Store moderator decisions about one user of a service."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint
from sqlalchemy.orm import Mapped

from horde.classes.base.sql_constructs import UtcNow
from horde.classes.base.waiting_prompt import MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS
from horde.flask import db

__all__ = [
    "MAX_RESTRICTION_REASON_CHARACTERS",
    "ProxiedAccountRestriction",
    "RestrictionLevel",
]

MAX_RESTRICTION_REASON_CHARACTERS: int = 255
"""The maximum length of a moderator's reason, which is also the maximum for the reason of a shared key's status."""


class RestrictionLevel(StrEnum):
    """The effect of a decision on the user's requests. Every level except ``none`` keeps the user's evidence."""

    NONE = "none"
    """The user is not restricted."""
    FLAGGED = "flagged"
    """Image prompts are always filtered, and requests get the lowest priority."""
    BLOCKED = "blocked"
    """Requests are refused."""


class ProxiedAccountRestriction(db.Model):
    """Represents one decision about one user of a service. The user's newest row applies, and older ones are history.

    A user is the pair of a service account and a ``proxied_account`` sent by it. Like the evidence tables, this table does
    not have foreign keys, so its rows are kept when an account is removed.
    """

    __tablename__ = "proxied_account_restrictions"
    __table_args__ = (
        db.Index("ix_proxied_account_restrictions_user", "service_user_id", "proxied_account", "id"),
        db.Index("ix_proxied_account_restrictions_key", "proxied_account_key"),
        CheckConstraint("level IN ('none', 'flagged', 'blocked')", name="ck_proxied_account_restrictions_level"),
    )

    id: Mapped[int] = db.Column(db.BigInteger().with_variant(db.Integer, "sqlite"), primary_key=True)
    """The decision's ID, which notices show in place of the user's ID."""
    service_user_id: Mapped[int] = db.Column(db.Integer, nullable=False)
    """The service account that sends the user's requests."""
    proxied_account: Mapped[str | None] = db.Column(db.String(MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS), nullable=True)
    """The service's ID for the user. It is null once retention cleared it."""
    proxied_account_key: Mapped[str | None] = db.Column(db.String(64), nullable=True)
    """The user's pseudonym (``CounterMeasures.proxied_account_key``), used to search for decisions whose ID was cleared."""
    level: Mapped[str] = db.Column(db.String(16), nullable=False)
    """A ``RestrictionLevel`` value."""
    reason: Mapped[str] = db.Column(db.String(MAX_RESTRICTION_REASON_CHARACTERS), nullable=False)
    """The moderator's reason for the decision."""
    moderator_id: Mapped[int] = db.Column(db.Integer, nullable=False)
    """The moderator who made the decision."""
    created: Mapped[datetime] = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, server_default=UtcNow())
    """The naive UTC time of the decision."""
