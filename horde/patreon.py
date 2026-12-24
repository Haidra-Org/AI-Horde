# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import os

from horde.horde_redis import horde_redis as hr
from horde.logger import logger
from horde.supporter_tiers import SupporterBenefits, SupporterCredit, patreon_benefits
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

    def is_patron(self, user_id):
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

    def get_benefits(self, user_id: int) -> SupporterBenefits | None:
        """Return the benefits of a member's tier, or None when the user is not in this cache."""
        if not self.is_patron(user_id):
            return None
        return patreon_benefits(self.patrons[user_id]["entitlement_amount"])

    def _get_credited(self, credit: SupporterCredit) -> list[dict[str, str | float]]:
        """Return the entries with the given credit, from the highest monthly amount to the lowest."""
        return [p for p in self.get_sorted_patrons() if patreon_benefits(p["entitlement_amount"]).credit is credit]

    def get_patron_names(self) -> list[str]:
        """Return the names of the members credited as patrons, from the highest monthly amount to the lowest.

        Returns:
            The alias from the member's note, or the member's name when the note does not have an alias.
        """
        return [p.get("alias", p["name"]) for p in self._get_credited(SupporterCredit.PATRON)]

    def get_sorted_patrons(self, **kwargs):
        all_patrons = self.get_patrons(**kwargs)
        return sorted(all_patrons.values(), key=lambda x: x["entitlement_amount"], reverse=True)

    def get_monthly_kudos(self, user_id):
        benefits = self.get_benefits(user_id)
        if benefits is None:
            return 0
        if not benefits.is_known_tier:
            logger.warning(
                f"Found patron '{user_id}' with non-standard entitlement: {int(self.patrons[user_id]['entitlement_amount'])}",
            )
        return benefits.monthly_kudos

    def get_sponsors(self):
        sponsors = []
        for p in self._get_credited(SupporterCredit.SPONSOR):
            sponsors.append(
                {
                    "name": p.get("alias", p["name"]),
                    "url": p.get("sponsor_link"),
                },
            )
        return sponsors


patrons = PatreonCache(3600, None)
# We call it now to ensure the cache if full when the monthly kudos assignment
# is done because the thread take a second longer to fire than the import
if hr.horde_r and os.environ.get("PATREON_CREATOR_ACCESS_TOKEN"):
    patrons.call_function()
    # logger.debug(json.dumps(patrons.patrons, indent=4))
    # logger.debug(json.dumps(patrons.get_ids(), indent=4))
    # logger.debug(len(patrons.patrons))
