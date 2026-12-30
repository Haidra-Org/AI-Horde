# SPDX-FileCopyrightText: 2026 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Store sponsors managed outside the subscription services."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import or_
from sqlalchemy.orm import Mapped

from horde.flask import db
from horde.utils import naive_utcnow

__all__ = ["CustomSponsor", "DEFAULT_CUSTOM_SPONSORS", "get_custom_sponsors"]

DEFAULT_CUSTOM_SPONSORS: tuple[tuple[str, str], ...] = (
    ("GetIPIntel.net - Free Proxy/VPN Detection", "https://getipintel.net"),
    ("NLNet: NGI Zero Core Fund", "https://nlnet.nl/project/AI-Horde/"),
)
"""The name and link of each sponsor the database migration adds to an empty table."""


class CustomSponsor(db.Model):
    """A sponsor listed independently of a Patreon or Stripe subscription."""

    __tablename__ = "custom_sponsors"

    id: Mapped[int] = db.Column(db.Integer, primary_key=True)
    name: Mapped[str] = db.Column(db.String(255), nullable=False)
    url: Mapped[str | None] = db.Column(db.String(2048), nullable=True)
    description: Mapped[str | None] = db.Column(db.String(2048), nullable=True)
    created: Mapped[datetime] = db.Column(db.DateTime, default=naive_utcnow, nullable=False)
    expires: Mapped[datetime | None] = db.Column(db.DateTime, nullable=True)


def get_custom_sponsors() -> list[dict[str, int | str | datetime | None]]:
    """Return unexpired custom sponsors in the order they were added."""
    return [
        {
            "id": sponsor.id,
            "name": sponsor.name,
            "url": sponsor.url,
            "description": sponsor.description,
            "expires": sponsor.expires,
        }
        for sponsor in CustomSponsor.query.filter(
            or_(CustomSponsor.expires.is_(None), CustomSponsor.expires > naive_utcnow()),
        )
        .order_by(CustomSponsor.id)
        .all()
    ]
