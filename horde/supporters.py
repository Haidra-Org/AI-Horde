# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The public credits for financial supporters, combined from every support method.

`get_supporter_credits` is the one source for the pages that credit supporters, so that each page lists the same people.
"""

from __future__ import annotations

from dataclasses import dataclass

from horde.supporter_caches import SUPPORTER_CACHES


@dataclass(frozen=True)
class SupporterCredits:
    """Represents the supporters credited by name on the sponsors page."""

    patron_names: list[str]
    """The names of the supporters credited as patrons. Sponsors are not repeated here."""
    sponsors: list[dict[str, str | None]]
    """The `name` and `url` of each sponsor. The `url` is None for a sponsor without a link."""


def get_supporter_credits() -> SupporterCredits:
    """Return public credits from this server's supporter caches.

    Returns:
        Patrons and sponsors grouped by service in `SUPPORTER_CACHES` order.
    """
    return SupporterCredits(
        patron_names=[patron_name for cache in SUPPORTER_CACHES.values() for patron_name in cache.get_patron_names()],
        sponsors=[sponsor for cache in SUPPORTER_CACHES.values() for sponsor in cache.get_sponsors()],
    )
