# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import os

from horde.horde_redis import horde_redis as hr
from horde.logger import logger
from horde.supporter_tiers import (
    SUPPORTER_REFRESH_INTERVAL_SECONDS,
    SupporterBenefits,
    SupporterCredit,
    SupportService,
    stripe_benefits,
)
from horde.threads import PrimaryTimedFunction


class StripeCache(PrimaryTimedFunction):
    patrons = {}

    def call_function(self):
        if not os.environ.get("STRIPE_API_KEY"):
            logger.warning("STRIPE_API_KEY not set. No stripe cache will be retrieved.")
            return
        try:
            patrons_json = json.loads(hr.horde_r_get("stripe_cache"))
            # json keys are always strings, so we need to convert them to ints to easily index user ids later.
            # The refresh replaces the cache instead of merging into it, so a supporter whose support stopped is dropped.
            self.patrons = {int(pid): patron for pid, patron in patrons_json.items()}
            # logger.debug(self.patrons)
        except (TypeError, AttributeError):
            logger.warning("Stripe cache could not be retrieved from redis. Leaving existing cache.")
        except Exception as e:
            logger.error(f"Error retrieving stripe cache from redis: {e}")

    def is_patron(self, user_id: int) -> bool:
        """Return True when the user is a subscriber in this cache."""
        return user_id in self.patrons

    def get_member_ids(self) -> frozenset[int]:
        """Return the user ids of every member in this cache, the users for whom ``is_patron`` returns True.

        The ids are read from one version of the cache, because a refresh replaces the cache instead of changing it.
        Unlike ``get_ids``, this does not read any field of an entry, so a malformed entry does not change the result.

        Returns:
            The ids, as a snapshot that a later refresh does not change.
        """
        return frozenset(self.patrons)

    def get_patrons(self, product_name=None):
        matching_patrons = {}
        for pid in self.patrons:
            if product_name is None or self.patrons[pid]["product_name"] == product_name:
                matching_patrons[pid] = self.patrons[pid]
        return matching_patrons

    def get_ids(self, **kwargs):
        return list(self.get_patrons(**kwargs).keys())

    def get_monthly_kudos_member_ids(self) -> set[int]:
        """Return the user IDs of the subscribers considered by the monthly kudos award, which is every subscriber."""
        return set(self.get_ids())

    @staticmethod
    def credited_name(patron: dict[str, str | None]) -> str | None:
        """Return the public alias or None. The customer's billing name is private."""
        return patron.get("alias") or None

    def get_benefits(self, user_id: int) -> SupporterBenefits | None:
        """Return the benefits of a subscriber's tier, or None when the user is not in this cache."""
        patron = self.patrons.get(user_id)
        if patron is None:
            return None
        return stripe_benefits(patron["product_name"])

    def get_credited_name(self, user_id: int) -> str | None:
        """Return the public name for the sponsors page, or None if the user is unlisted."""
        # The entry is read once, because a reload replaces the cache while requests are served.
        patron = self.patrons.get(user_id)
        if patron is None or stripe_benefits(patron["product_name"]).credit is SupporterCredit.NONE:
            return None
        return self.credited_name(patron)

    def _get_credited(self, credit: SupporterCredit) -> list[dict[str, str | None]]:
        """Return the entries with the given credit, from the most monthly kudos to the least."""
        entries_with_benefits = [(patron, stripe_benefits(patron["product_name"])) for patron in self.patrons.values()]
        credited = [(patron, benefits) for patron, benefits in entries_with_benefits if benefits.credit is credit]
        credited.sort(key=lambda entry: entry[1].monthly_kudos, reverse=True)
        return [patron for patron, _ in credited]

    def get_patron_names(self) -> list[str]:
        """Return the aliases of the subscribers credited as patrons, from the highest tier to the lowest.

        Returns:
            The aliases. A subscriber without an alias is left out.
        """
        credited_names = [self.credited_name(patron) for patron in self._get_credited(SupporterCredit.PATRON)]
        return [credited_name for credited_name in credited_names if credited_name]

    def get_monthly_kudos(self, user_id: int) -> int:
        """Return the monthly kudos of a subscriber's tier.

        Returns:
            The kudos. It is 0 for a user who is not in this cache and for a product that is not a tier. The refresh
            job logs the subscribers with such a product, so they are not logged again here for each read.
        """
        benefits = self.get_benefits(user_id)
        if benefits is None:
            return 0
        return benefits.monthly_kudos

    def get_sponsors(self) -> list[dict[str, str | None]]:
        """Return the `name` and `url` of each subscriber credited as a sponsor.

        Returns:
            The sponsors. The `url` is None without a link, and a sponsor without an alias is left out.
        """
        sponsors = []
        for patron in self._get_credited(SupporterCredit.SPONSOR):
            credited_name = self.credited_name(patron)
            if credited_name:
                sponsors.append({"name": credited_name, "url": patron.get("sponsor_link")})
        return sponsors


stripe_subs = StripeCache(SUPPORTER_REFRESH_INTERVAL_SECONDS[SupportService.STRIPE], None)
# We call it now to ensure the cache if full when the monthly kudos assignment
# is done because the thread take a second longer to fire than the import
if hr.horde_r and os.environ.get("STRIPE_API_KEY"):
    stripe_subs.call_function()
    # logger.debug(json.dumps(stripe_subs.patrons, indent=4))
    # logger.debug(json.dumps(stripe_subs.get_ids(), indent=4))
    # logger.debug(json.dumps(stripe_subs.get_sponsors(), indent=4))
    # logger.debug(len(stripe_subs.patrons))
