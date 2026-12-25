# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Register the local caches used for supporter checks, monthly grants and public credits.

Keeping the registry separate from `horde.supporters` lets `User` import it without a circular import.
"""

from __future__ import annotations

from typing import Protocol

from horde.patreon import patrons
from horde.stripe_subs import stripe_subs
from horde.supporter_tiers import SupporterBenefits, SupportService


class SupporterCache(Protocol):
    """Look up memberships for one service by Horde user ID."""

    def is_patron(self, user_id: int) -> bool:
        """Return True when the user is a supporter in this cache."""
        ...

    def get_member_ids(self) -> frozenset[int]:
        """Return the user IDs of every supporter in this cache."""
        ...

    def get_monthly_kudos_member_ids(self) -> set[int]:
        """Return the user IDs of the supporters considered by the monthly kudos award."""
        ...

    def get_benefits(self, user_id: int) -> SupporterBenefits | None:
        """Return the benefits of a supporter's tier, or None when the user is not in this cache."""
        ...

    def get_monthly_kudos(self, user_id: int) -> int:
        """Return the monthly kudos of a supporter's tier, or 0 when the user is not in this cache."""
        ...

    def get_credited_name(self, user_id: int) -> str | None:
        """Return the public name for the sponsors page, or None if the user is unlisted."""
        ...

    def get_patron_names(self) -> list[str]:
        """Return the names of the supporters credited as patrons."""
        ...

    def get_sponsors(self) -> list[dict[str, str | None]]:
        """Return the `name` and `url` of each supporter credited as a sponsor."""
        ...


SUPPORTER_CACHES: dict[SupportService, SupporterCache] = {
    SupportService.PATREON: patrons,
    SupportService.STRIPE: stripe_subs,
}
"""The cache of each support service on this node. Patreon is first, so its supporters are credited first."""
