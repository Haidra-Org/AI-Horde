# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The benefits of each support tier are the advertised ones, and other products and amounts do not grant them."""

from __future__ import annotations

import pytest

from horde.supporter_tiers import (
    STRIPE_BENEFITS,
    StripeProduct,
    SupporterBenefits,
    SupporterCredit,
    patreon_benefits,
    patreon_monthly_amount,
    stripe_benefits,
)


@pytest.mark.parametrize(
    ("product_name", "monthly_kudos", "credit"),
    [
        ("Superior Person", 20_000, SupporterCredit.NONE),
        ("Recognised", 75_000, SupporterCredit.PATRON),
        ("Cherished", 200_000, SupporterCredit.PATRON),
        ("Treasured", 700_000, SupporterCredit.PATRON),
        ("Celebrated", 1_500_000, SupporterCredit.PATRON),
        ("Sponsor", 1_500_000, SupporterCredit.SPONSOR),
    ],
)
def test_stripe_product_grants_its_advertised_benefits(
    product_name: str,
    monthly_kudos: int,
    credit: SupporterCredit,
) -> None:
    assert stripe_benefits(product_name) == SupporterBenefits(monthly_kudos=monthly_kudos, credit=credit)


def test_every_stripe_product_has_benefits() -> None:
    assert set(STRIPE_BENEFITS) == set(StripeProduct)


@pytest.mark.parametrize("product_name", ["", "Cherised", "sponsor", "SPONSOR", "Unrelated Product"])
def test_product_that_is_not_an_exact_tier_name_does_not_grant_benefits(product_name: str) -> None:
    assert stripe_benefits(product_name) == SupporterBenefits(
        monthly_kudos=0,
        credit=SupporterCredit.NONE,
        is_known_tier=False,
    )


@pytest.mark.parametrize(
    ("entitlement_amount", "monthly_kudos"),
    [
        (1, 10_000),
        (3, 30_000),
        (9.99, 90_000),
        (10, 150_000),
        (24, 600_000),
        (25, 900_000),
        (50, 1_500_000),
        (100, 1_500_000),
    ],
)
def test_patreon_tier_amount_grants_kudos(entitlement_amount: float, monthly_kudos: int) -> None:
    benefits = patreon_benefits(entitlement_amount)

    assert benefits.monthly_kudos == monthly_kudos
    assert benefits.is_known_tier


@pytest.mark.parametrize("entitlement_amount", [0, 0.99, 11, 23, 26, 49, 99, 101, 104.40, 108, 5000])
def test_patreon_amount_that_does_not_match_a_tier_does_not_grant_kudos(entitlement_amount: float) -> None:
    benefits = patreon_benefits(entitlement_amount)

    assert benefits.monthly_kudos == 0
    assert not benefits.is_known_tier


@pytest.mark.parametrize(
    ("entitlement_amount", "credit"),
    [
        (-5, SupporterCredit.NONE),
        (0, SupporterCredit.NONE),
        (2.99, SupporterCredit.NONE),
        (3, SupporterCredit.PATRON),
        (99, SupporterCredit.PATRON),
        (100, SupporterCredit.SPONSOR),
        (1000, SupporterCredit.SPONSOR),
        (1001, SupporterCredit.NONE),
    ],
)
def test_patreon_credit_changes_at_the_tier_boundaries(entitlement_amount: float, credit: SupporterCredit) -> None:
    assert patreon_benefits(entitlement_amount).credit is credit


@pytest.mark.parametrize(
    ("reported_amount", "months_between_charges", "tier_amounts", "monthly_amount"),
    [
        pytest.param(10, 1, [10], 10, id="monthly payment"),
        pytest.param(7, 1, [3], 7, id="monthly payment above the tier price"),
        pytest.param(5, 1, [], 5, id="monthly payment without a tier"),
        pytest.param(106.38, 12, [10], 10, id="yearly payment"),
        pytest.param(10.20, 12, [1], 1, id="yearly payment equal to another tier's monthly price"),
        pytest.param(1077.55, 12, [100], 100, id="yearly sponsor payment"),
        pytest.param(270, 12, [0, 3, 25], 25, id="yearly payment with several tiers"),
        pytest.param(60, 12, [], 0, id="yearly payment without a tier"),
        pytest.param(60, 12, [0], 0, id="yearly payment with only a free tier"),
    ],
)
def test_patreon_monthly_amount(
    reported_amount: float,
    months_between_charges: int,
    tier_amounts: list[float],
    monthly_amount: float,
) -> None:
    assert patreon_monthly_amount(reported_amount, months_between_charges, tier_amounts) == monthly_amount
