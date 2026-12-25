# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The financial support tiers and the benefits of each one.

Patreon reports the amount a member is entitled to and Stripe reports a product name. `patreon_benefits` and
`stripe_benefits` convert them to `SupporterBenefits`, which the monthly kudos award and the sponsors page read for both
services.

`SupportService` lists the services, and `SUPPORTER_REFRESH_INTERVAL_SECONDS` holds how often each one is read.

The per-request allowances of a supporter do not depend on the tier. `User.is_trustworthy` grants them to every member.
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass


class SupportService(enum.StrEnum):
    """The services through which a supporter pays."""

    PATREON = "patreon"
    """Patreon memberships."""
    STRIPE = "stripe"
    """Stripe subscriptions."""


SUPPORTER_REFRESH_INTERVAL_SECONDS: dict[SupportService, int] = {
    SupportService.PATREON: 3600,
    SupportService.STRIPE: 1800,
}
"""Refresh interval in seconds for each service. The background job and local cache reloads run on separate
timers with the same interval.
"""


class SupporterCredit(enum.StrEnum):
    """The section of the sponsors page that lists a supporter."""

    NONE = "none"
    """The supporter is not listed, because a public credit is not advertised for their tier."""
    PATRON = "patron"
    """The supporter's name is listed with the patrons."""
    SPONSOR = "sponsor"
    """The supporter's name is listed with the sponsors, with a link when they provided one."""


class StripeProduct(enum.StrEnum):
    """The names of the Stripe products sold as support tiers. The values must match the names in Stripe."""

    SUPERIOR_PERSON = "Superior Person"
    RECOGNISED = "Recognised"
    CHERISHED = "Cherished"
    TREASURED = "Treasured"
    CELEBRATED = "Celebrated"
    SPONSOR = "Sponsor"


@dataclass(frozen=True)
class SupporterBenefits:
    """Represents what a supporter receives for their tier."""

    monthly_kudos: int
    """The kudos awarded each month."""
    credit: SupporterCredit
    """Where the supporter is listed on the sponsors page."""
    is_known_tier: bool = True
    """False when the reported amount or product does not match a tier with a kudos award."""


STRIPE_BENEFITS: dict[StripeProduct, SupporterBenefits] = {
    StripeProduct.SUPERIOR_PERSON: SupporterBenefits(monthly_kudos=20_000, credit=SupporterCredit.NONE),
    StripeProduct.RECOGNISED: SupporterBenefits(monthly_kudos=75_000, credit=SupporterCredit.PATRON),
    StripeProduct.CHERISHED: SupporterBenefits(monthly_kudos=200_000, credit=SupporterCredit.PATRON),
    StripeProduct.TREASURED: SupporterBenefits(monthly_kudos=700_000, credit=SupporterCredit.PATRON),
    StripeProduct.CELEBRATED: SupporterBenefits(monthly_kudos=1_500_000, credit=SupporterCredit.PATRON),
    StripeProduct.SPONSOR: SupporterBenefits(monthly_kudos=1_500_000, credit=SupporterCredit.SPONSOR),
}
"""The benefits of each Stripe product, as advertised where the subscription is sold."""

PATREON_MONTHLY_KUDOS: dict[int, int] = {
    10: 150_000,
    24: 600_000,
    25: 900_000,
    50: 1_500_000,
    100: 1_500_000,
}
"""The monthly kudos for each Patreon tier amount of 10 or more. Smaller amounts are awarded per unit of currency."""

PATREON_KUDOS_PER_UNIT_BELOW_TIERS: int = 10_000
"""The monthly kudos for each whole unit of currency in a Patreon amount below the smallest listed tier."""

PATREON_MINIMUM_KUDOS_AMOUNT: int = 1
"""The smallest Patreon amount with a kudos award. A smaller amount does not match a tier."""

PATREON_MINIMUM_PATRON_AMOUNT: int = 3
"""The amount of the smallest Patreon tier with an advertised public credit."""

PATREON_MAXIMUM_PATRON_AMOUNT: int = 99
"""The largest Patreon amount credited as a patron, below the sponsor tier."""

PATREON_MINIMUM_SPONSOR_AMOUNT: int = 100
"""The amount of the Patreon sponsor tier."""

PATREON_MAXIMUM_SPONSOR_AMOUNT: int = 1000
"""The largest Patreon amount credited as a sponsor."""


def stripe_benefits(product_name: str) -> SupporterBenefits:
    """Return the benefits of a Stripe subscription.

    Args:
        product_name: The name of the subscribed product, as reported by Stripe.

    Returns:
        The benefits. A product that is not a support tier does not grant kudos or a public credit.
    """
    if product_name not in StripeProduct:
        return SupporterBenefits(monthly_kudos=0, credit=SupporterCredit.NONE, is_known_tier=False)
    return STRIPE_BENEFITS[StripeProduct(product_name)]


def patreon_monthly_amount(reported_amount: float, months_between_charges: int, tier_amounts: Sequence[float]) -> float:
    """Return the monthly amount that decides the benefits of a Patreon member.

    Patreon reports the price of the whole period for a member who pays for several months at once. The price is
    discounted and varies between members, so the tier cannot be found from it.

    Args:
        reported_amount: The amount the member is entitled to, in units of currency.
        months_between_charges: The number of months covered by one payment.
        tier_amounts: The listed monthly price of each tier the member is entitled to.

    Returns:
        The reported amount for a member who pays monthly, which can be more than the price of the tier. For a longer
        period, the highest listed price, or 0 when the member does not have a paid tier. The reported amount of a
        longer period is not divided by the months, because the discount puts the result below the price of the tier
        and a kudos award cannot be taken back.
    """
    if months_between_charges <= 1:
        return reported_amount
    return max(tier_amounts, default=0)


def patreon_benefits(entitlement_amount: float) -> SupporterBenefits:
    """Return the benefits of a Patreon membership.

    Args:
        entitlement_amount: The member's monthly amount from `patreon_monthly_amount`, in units of currency.

    Returns:
        The benefits. An amount without a kudos award can still have a credit, because the credit depends only on the
        range of the amount.
    """
    monthly_kudos = _patreon_monthly_kudos(int(entitlement_amount))
    return SupporterBenefits(
        monthly_kudos=monthly_kudos or 0,
        credit=_patreon_credit(entitlement_amount),
        is_known_tier=monthly_kudos is not None,
    )


def _patreon_monthly_kudos(whole_amount: int) -> int | None:
    """Return the monthly kudos for a Patreon amount, or None when the amount does not match a tier."""
    if whole_amount < PATREON_MINIMUM_KUDOS_AMOUNT:
        return None
    if whole_amount < min(PATREON_MONTHLY_KUDOS):
        return whole_amount * PATREON_KUDOS_PER_UNIT_BELOW_TIERS
    return PATREON_MONTHLY_KUDOS.get(whole_amount)


def _patreon_credit(entitlement_amount: float) -> SupporterCredit:
    """Return the credit for a Patreon amount."""
    if PATREON_MINIMUM_PATRON_AMOUNT <= entitlement_amount <= PATREON_MAXIMUM_PATRON_AMOUNT:
        return SupporterCredit.PATRON
    if PATREON_MINIMUM_SPONSOR_AMOUNT <= entitlement_amount <= PATREON_MAXIMUM_SPONSOR_AMOUNT:
        return SupporterCredit.SPONSOR
    return SupporterCredit.NONE
