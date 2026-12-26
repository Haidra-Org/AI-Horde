# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import math
import os
from typing import Any

from horde.horde_redis import horde_redis as hr
from horde.logger import logger
from horde.supporter_tiers import (
    SUPPORTER_REFRESH_INTERVAL_SECONDS,
    SupporterBenefits,
    SupporterCredit,
    SupportService,
    patreon_benefits,
)
from horde.threads import PrimaryTimedFunction


class PatreonCache(PrimaryTimedFunction):
    patrons = {}

    def call_function(self):
        if not os.environ.get("PATREON_CREATOR_ACCESS_TOKEN"):
            logger.warning("PATREON_CREATOR_ACCESS_TOKEN not set. No patreon cache will be retrieved.")
            return
        try:
            patrons_json = json.loads(hr.horde_r_get("patreon_cache"))
            # json keys are always strings, so we need to convert them to ints to easily index user ids later.
            # The refresh replaces the cache instead of merging into it, so a supporter whose support stopped is dropped.
            self.patrons = {int(pid): patron for pid, patron in patrons_json.items()}
            # logger.debug(self.patrons)
        except (TypeError, AttributeError):
            logger.warning("Patreon cache could not be retrieved from redis. Leaving existing cache.")
        except Exception as e:
            logger.error(f"Error retrieving patreon cache from redis: {e}")

    def is_patron(self, user_id: int) -> bool:
        """Return True when the user is a member in this cache."""
        return user_id in self.patrons

    def get_member_ids(self) -> frozenset[int]:
        """Return the user ids of every member in this cache, the users for whom ``is_patron`` returns True.

        The ids are read from one version of the cache, because a refresh replaces the cache instead of changing it.
        Unlike ``get_ids``, this does not read any field of an entry, so a malformed entry does not change the result.

        Returns:
            The ids, as a snapshot that a later refresh does not change.
        """
        return frozenset(self.patrons)

    def get_patrons(self, min_entitlement=0, max_entitlement=1000, exact_entitlement=None):
        matching_patrons = {}
        for pid in self.patrons:
            if exact_entitlement is not None:
                if self.patrons[pid]["entitlement_amount"] == exact_entitlement:
                    matching_patrons[pid] = self.patrons[pid]
            elif self.patrons[pid]["entitlement_amount"] >= min_entitlement and self.patrons[pid]["entitlement_amount"] <= max_entitlement:
                matching_patrons[pid] = self.patrons[pid]
        return matching_patrons

    def get_ids(self, **kwargs):
        return list(self.get_patrons(**kwargs).keys())

    def get_monthly_kudos_member_ids(self) -> set[int]:
        """Return the user IDs of the members considered by the monthly kudos award.

        Returns:
            The IDs of the members with an entitlement of 0 or more. A member's monthly kudos are computed from the
            entitlement, so a member whose entitlement is negative is left out.
        """
        # The ID list is capped at an entitlement of 1000 by default, for the name lists on the front page.
        return set(self.get_ids(max_entitlement=math.inf))

    @staticmethod
    def credited_name(patron: dict[str, Any]) -> str | None:
        """Return the name to publish for a member, or None when the member cannot be listed.

        The note is written by hand, so the alias can be null, empty or a value that is not text. Such an alias does not
        fall back to the member's name, because the member may have asked for an alias to keep that name private.

        Returns:
            The alias from the note. Without an `alias` key in the note, the member's name at Patreon. None when the
            value to use is missing, empty or not text.
        """
        credited_name = patron["alias"] if "alias" in patron else patron.get("name")
        if isinstance(credited_name, str) and credited_name.strip():
            return credited_name
        return None

    def get_benefits(self, user_id: int) -> SupporterBenefits | None:
        """Return the benefits of a member's tier, or None when the user is not in this cache."""
        patron = self.patrons.get(user_id)
        if patron is None:
            return None
        return patreon_benefits(patron["entitlement_amount"])

    def get_credited_name(self, user_id: int) -> str | None:
        """Return the public name for the sponsors page, or None if the user is unlisted."""
        # The entry is read once, because a reload replaces the cache while requests are served.
        patron = self.patrons.get(user_id)
        if patron is None or patreon_benefits(patron["entitlement_amount"]).credit is SupporterCredit.NONE:
            return None
        return self.credited_name(patron)

    def _get_credited(self, credit: SupporterCredit) -> list[dict[str, str | float]]:
        """Return the entries with the given credit, from the highest monthly amount to the lowest."""
        return [p for p in self.get_sorted_patrons() if patreon_benefits(p["entitlement_amount"]).credit is credit]

    def get_patron_names(self) -> list[str]:
        """Return the names of the members credited as patrons, from the highest monthly amount to the lowest.

        Returns:
            The alias from the member's note, or the member's name when the note does not have an alias. A member
            without a name that can be published is left out.
        """
        credited_names = [self.credited_name(p) for p in self._get_credited(SupporterCredit.PATRON)]
        return [credited_name for credited_name in credited_names if credited_name is not None]

    def get_sorted_patrons(self, **kwargs):
        all_patrons = self.get_patrons(**kwargs)
        return sorted(all_patrons.values(), key=lambda x: x["entitlement_amount"], reverse=True)

    def get_monthly_kudos(self, user_id: int) -> int:
        """Return the monthly kudos of a member's tier.

        Returns:
            The kudos. It is 0 for a user who is not in this cache and for an amount that does not match a tier. The
            refresh job logs the members with such an amount, so they are not logged again here for each read.
        """
        benefits = self.get_benefits(user_id)
        if benefits is None:
            return 0
        return benefits.monthly_kudos

    def get_sponsors(self) -> list[dict[str, str | None]]:
        """Return the `name` and `url` of each member credited as a sponsor.

        Returns:
            The sponsors. The `url` is None without a link, and a sponsor without a name that can be published is left
            out.
        """
        sponsors = []
        for p in self._get_credited(SupporterCredit.SPONSOR):
            credited_name = self.credited_name(p)
            if credited_name is None:
                continue
            sponsor_link = p.get("sponsor_link")
            sponsors.append(
                {
                    "name": credited_name,
                    # The link is typed by hand in the same note as the alias, so a value that is not text is not linked.
                    "url": sponsor_link if isinstance(sponsor_link, str) else None,
                },
            )
        return sponsors


patrons = PatreonCache(SUPPORTER_REFRESH_INTERVAL_SECONDS[SupportService.PATREON], None)
# We call it now to ensure the cache if full when the monthly kudos assignment
# is done because the thread take a second longer to fire than the import
if hr.horde_r and os.environ.get("PATREON_CREATOR_ACCESS_TOKEN"):
    patrons.call_function()
    # logger.debug(json.dumps(patrons.patrons, indent=4))
    # logger.debug(json.dumps(patrons.get_ids(), indent=4))
    # logger.debug(len(patrons.patrons))
