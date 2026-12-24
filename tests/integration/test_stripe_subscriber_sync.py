# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""End-to-end coverage for the Stripe supporter cache.

These exercise ``store_stripe_members`` against the installed Stripe SDK talking
to a loopback server that speaks Stripe's wire format, so the SDK's own paging
and resource deserialization are part of what is under test. Assertions are on
the horde-visible outcome: which users land in the ``stripe_cache`` redis key,
and what monthly kudos those cached records grant.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from tests.integration._stripe_api_stub import (
    STRIPE_DEFAULT_PAGE_SIZE,
    StripeAPIStub,
    customer,
    product,
    serving_stripe_api,
    subscription,
)

pytest.importorskip("stripe")

RECOGNISED_MONTHLY_KUDOS = 75_000
SUPERIOR_PERSON_MONTHLY_KUDOS = 20_000


@contextmanager
def _sync_from_stripe(
    monkeypatch: pytest.MonkeyPatch,
    *,
    subscriptions: list[dict[str, Any]],
    customers: list[dict[str, Any]],
    products: list[dict[str, Any]],
    failing_paths: dict[str, int] | None = None,
) -> Iterator[StripeAPIStub]:
    """Run one supporter-cache refresh against a stubbed Stripe API."""
    from horde.database import threads

    if threads.stripe is None:
        pytest.skip("stripe SDK is not installed")

    with serving_stripe_api(
        subscriptions=subscriptions,
        customers=customers,
        products=products,
        failing_paths=failing_paths,
    ) as stub:
        monkeypatch.setenv("STRIPE_API_KEY", "sk_test_loopback")
        monkeypatch.setattr(threads.stripe, "api_base", stub.api_base)
        monkeypatch.setattr(threads.stripe, "max_network_retries", 0)
        threads.store_stripe_members()
        yield stub


def _cached_supporters() -> dict[str, dict[str, Any]]:
    from horde.horde_redis import horde_redis as hr

    raw = hr.horde_r_get("stripe_cache")
    assert raw is not None, "the refresh did not write a stripe_cache entry"
    return json.loads(raw)


def _make_supporter(app: Any, *, user_id: int, username: str, contact: str | None = None) -> None:
    from horde.classes.base.user import User
    from horde.flask import db
    from horde.utils import hash_api_key

    with app.app_context():
        user = User(
            id=user_id,
            username=username,
            oauth_id=f"stripe_sync_{user_id}",
            api_key=hash_api_key(f"stripe-sync-key-{user_id}"),
            contact=contact,
        )
        db.session.add(user)
        db.session.commit()


def test_every_active_subscriber_is_cached_regardless_of_api_page_count(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Supporters beyond Stripe's first response page still receive their kudos.

    Stripe returns list endpoints one page at a time. A refresh that reads only
    the page it was handed drops every supporter after the first page, so this
    uses a subscriber count spanning several pages.
    """
    subscriber_count = (STRIPE_DEFAULT_PAGE_SIZE * 2) + 5
    subscriptions = [
        subscription(
            f"sub_{index}",
            customer_id=f"cus_{index}",
            product_id="prod_recognised",
            metadata={"horde_id": f"Supporter{index}#{1000 + index}"},
        )
        for index in range(subscriber_count)
    ]
    customers = [
        customer(f"cus_{index}", email=f"supporter{index}@example.com", name=f"Supporter {index}") for index in range(subscriber_count)
    ]

    with _sync_from_stripe(
        monkeypatch,
        subscriptions=subscriptions,
        customers=customers,
        products=[product("prod_recognised", name="Recognised")],
    ):
        cached = _cached_supporters()

    expected_ids = {str(1000 + index) for index in range(subscriber_count)}
    assert set(cached) == expected_ids


def test_supporter_record_is_built_from_stripe_resource_objects(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supporter's cached record carries the fields the horde reads later.

    The SDK hands back resource objects rather than dictionaries, and the
    product name and contact details live on separate resources that must be
    fetched and merged into one record.
    """
    with _sync_from_stripe(
        monkeypatch,
        subscriptions=[
            subscription(
                "sub_solo",
                customer_id="cus_solo",
                product_id="prod_recognised",
                metadata={
                    "horde_id": "Supporter#42",
                    "alias": "The Supporter",
                    "sponsor_link": "https://example.com/supporter",
                },
            ),
        ],
        customers=[customer("cus_solo", email="supporter@example.com", name="Supporter Name")],
        products=[product("prod_recognised", name="Recognised")],
    ):
        cached = _cached_supporters()

    assert cached == {
        "42": {
            "product_name": "Recognised",
            "email": "supporter@example.com",
            "name": "Supporter Name",
            "horde_id": "Supporter#42",
            "alias": "The Supporter",
            "sponsor_link": "https://example.com/supporter",
            "status": "active",
        },
    }


def test_subscriber_is_matched_to_a_horde_account_by_contact_email(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subscription with no horde metadata is matched on the customer's email."""
    _make_supporter(app, user_id=4242, username="EmailMatched", contact="matched@example.com")

    with _sync_from_stripe(
        monkeypatch,
        subscriptions=[
            subscription("sub_by_email", customer_id="cus_by_email", product_id="prod_superior", metadata={}),
        ],
        customers=[customer("cus_by_email", email="matched@example.com", name="Email Matched")],
        products=[product("prod_superior", name="Superior Person")],
    ):
        cached = _cached_supporters()

    assert set(cached) == {"4242"}
    assert cached["4242"]["horde_id"] == "EmailMatched#4242"


def test_legacy_horde_metadata_key_still_identifies_the_supporter(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subscriptions tagged with the older ``horde`` key resolve the same way."""
    with _sync_from_stripe(
        monkeypatch,
        subscriptions=[
            subscription(
                "sub_legacy",
                customer_id="cus_legacy",
                product_id="prod_recognised",
                metadata={"horde": "Legacy#77"},
            ),
        ],
        customers=[customer("cus_legacy", email="legacy@example.com", name="Legacy")],
        products=[product("prod_recognised", name="Recognised")],
    ):
        cached = _cached_supporters()

    assert set(cached) == {"77"}


def test_unidentifiable_and_lapsed_subscriptions_are_left_out_of_the_cache(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only subscriptions that are active and resolve to an account are cached.

    A lapsed subscription must stop granting kudos, and a subscription whose
    customer matches no horde account cannot be attributed to anyone. Neither
    may abort the refresh for the supporters that do resolve.
    """
    with _sync_from_stripe(
        monkeypatch,
        subscriptions=[
            subscription(
                "sub_cancelled",
                customer_id="cus_cancelled",
                product_id="prod_recognised",
                status="canceled",
                metadata={"horde_id": "Lapsed#11"},
            ),
            subscription("sub_stranger", customer_id="cus_stranger", product_id="prod_recognised", metadata={}),
            subscription("sub_anonymous", customer_id="cus_anonymous", product_id="prod_recognised", metadata={}),
            subscription(
                "sub_good",
                customer_id="cus_good",
                product_id="prod_recognised",
                metadata={"horde_id": "Good#12"},
            ),
        ],
        customers=[
            customer("cus_cancelled", email="lapsed@example.com", name="Lapsed"),
            customer("cus_stranger", email="nobody@example.com", name="Stranger"),
            customer("cus_anonymous", email=None, name=None),
            customer("cus_good", email="good@example.com", name="Good"),
        ],
        products=[product("prod_recognised", name="Recognised")],
    ):
        cached = _cached_supporters()

    assert set(cached) == {"12"}


def test_cached_supporters_grant_their_tier_monthly_kudos(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refreshed cache is what the monthly kudos award reads from.

    This is the behaviour the whole sync exists to serve: a supporter's product
    tier decides the kudos they are granted each month.
    """
    from horde.stripe_subs import stripe_subs

    with _sync_from_stripe(
        monkeypatch,
        subscriptions=[
            subscription(
                "sub_recognised",
                customer_id="cus_recognised",
                product_id="prod_recognised",
                metadata={"horde_id": "Recognised#21"},
            ),
            subscription(
                "sub_superior",
                customer_id="cus_superior",
                product_id="prod_superior",
                metadata={"horde_id": "Superior#22"},
            ),
        ],
        customers=[
            customer("cus_recognised", email="recognised@example.com", name="Recognised Person"),
            customer("cus_superior", email="superior@example.com", name="Superior Person"),
        ],
        products=[product("prod_recognised", name="Recognised"), product("prod_superior", name="Superior Person")],
    ):
        stripe_subs.patrons = {}
        stripe_subs.call_function()

    assert stripe_subs.get_monthly_kudos(21) == RECOGNISED_MONTHLY_KUDOS
    assert stripe_subs.get_monthly_kudos(22) == SUPERIOR_PERSON_MONTHLY_KUDOS
    assert stripe_subs.get_monthly_kudos(999) == 0


def test_refreshed_supporters_are_credited_by_tier_and_alias(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The records written by the refresh can be read for the public credits.

    Most subscriptions do not have an alias or a sponsor link. A subscriber without an alias is not credited, because
    the name of the Stripe customer is not published.
    """
    from horde.patreon import patrons
    from horde.stripe_subs import stripe_subs
    from horde.supporters import get_supporter_credits

    monkeypatch.setattr(patrons, "patrons", {})
    monkeypatch.setattr(stripe_subs, "patrons", {})

    with _sync_from_stripe(
        monkeypatch,
        subscriptions=[
            subscription("sub_a", customer_id="cus_named", product_id="prod_recognised", metadata={"horde_id": "A#31"}),
            subscription(
                "sub_b",
                customer_id="cus_aliased",
                product_id="prod_recognised",
                metadata={"horde_id": "B#32", "alias": "Public Alias"},
            ),
            subscription("sub_c", customer_id="cus_unnamed", product_id="prod_recognised", metadata={"horde_id": "C#33"}),
            subscription("sub_d", customer_id="cus_sponsor", product_id="prod_sponsor", metadata={"horde_id": "D#34"}),
            subscription(
                "sub_e",
                customer_id="cus_superior",
                product_id="prod_superior",
                metadata={"horde_id": "E#35", "alias": "Uncredited Tier"},
            ),
            subscription(
                "sub_f",
                customer_id="cus_aliased_sponsor",
                product_id="prod_sponsor",
                metadata={"horde_id": "F#36", "alias": "Sponsor Alias", "sponsor_link": "https://example.com/sponsor"},
            ),
        ],
        customers=[
            customer("cus_named", email="named@example.com", name="Billing Name Of A Patron"),
            customer("cus_aliased", email="aliased@example.com", name="Private Name"),
            customer("cus_unnamed", email="unnamed@example.com", name=None),
            customer("cus_sponsor", email="sponsor@example.com", name="Billing Name Of A Sponsor"),
            customer("cus_superior", email="superior@example.com", name="Private Name"),
            customer("cus_aliased_sponsor", email="aliased-sponsor@example.com", name="Private Name"),
        ],
        products=[
            product("prod_recognised", name="Recognised"),
            product("prod_sponsor", name="Sponsor"),
            product("prod_superior", name="Superior Person"),
        ],
    ):
        stripe_subs.call_function()

    assert stripe_subs.get_member_ids() == {31, 32, 33, 34, 35, 36}
    supporter_credits = get_supporter_credits()
    assert supporter_credits.patron_names == ["Public Alias"]
    assert supporter_credits.sponsors == [{"name": "Sponsor Alias", "url": "https://example.com/sponsor"}]


@pytest.fixture
def logged_problems(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Collect the warnings logged by the refresh."""
    from horde.database import threads

    warnings: list[str] = []
    monkeypatch.setattr(threads.logger, "warning", warnings.append)
    # The refresh compares its problems with the previous refresh in the process, which another test may have run.
    monkeypatch.setattr(threads, "_previous_supporter_problems", {})
    return warnings


def test_unreadable_and_unlinked_subscribers_do_not_affect_the_others(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    logged_problems: list[str],
) -> None:
    """A subscriber with a problem is logged by subscription ID, without a name or email address."""
    with _sync_from_stripe(
        monkeypatch,
        subscriptions=[
            subscription("sub_bad_id", customer_id="cus_a", product_id="prod_recognised", metadata={"horde_id": "somebody"}),
            subscription("sub_no_match", customer_id="cus_b", product_id="prod_recognised"),
            subscription("sub_no_email", customer_id="cus_c", product_id="prod_recognised"),
            subscription("sub_other", customer_id="cus_d", product_id="prod_other", metadata={"horde_id": "D#44"}),
            subscription(
                "sub_good",
                customer_id="cus_e",
                product_id="prod_recognised",
                metadata={"horde_id": "E#45", "alias": "Public Alias"},
            ),
        ],
        customers=[
            customer("cus_a", email="private-a@example.com", name="Private A"),
            customer("cus_b", email="private-b@example.com", name="Private B"),
            customer("cus_c", name="Private C"),
            customer("cus_d", email="private-d@example.com", name="Private D"),
            customer("cus_e", email="private-e@example.com", name="Private E"),
        ],
        products=[product("prod_recognised", name="Recognised"), product("prod_other", name="Unrelated Product")],
    ):
        cached = _cached_supporters()

    assert set(cached) == {"44", "45"}
    assert logged_problems == [
        "Stripe supporters who may not get their benefits: "
        "unlinked ['sub_no_email', 'sub_no_match'], unreadable ['sub_bad_id'], unknown tier ['sub_other']",
    ]


def test_subscription_that_cannot_be_read_does_not_affect_the_others(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    logged_problems: list[str],
) -> None:
    """A subscription without an item, or with a product or customer that Stripe does not have, is skipped and logged.

    A lapsed subscription is not a paying supporter, so it is not logged when it cannot be read.
    """
    without_items = subscription("sub_no_items", customer_id="cus_a", product_id="prod_recognised", metadata={"horde_id": "A#51"})
    without_items["items"]["data"] = []
    lapsed_without_items = subscription(
        "sub_lapsed",
        customer_id="cus_a",
        product_id="prod_recognised",
        status="canceled",
        metadata={"horde_id": "A#51"},
    )
    lapsed_without_items["items"]["data"] = []

    with _sync_from_stripe(
        monkeypatch,
        subscriptions=[
            subscription("sub_first", customer_id="cus_a", product_id="prod_recognised", metadata={"horde_id": "A#52", "alias": "A"}),
            without_items,
            lapsed_without_items,
            subscription("sub_no_customer", customer_id="cus_missing", product_id="prod_recognised", metadata={"horde_id": "B#53"}),
            subscription("sub_no_product", customer_id="cus_a", product_id="prod_missing", metadata={"horde_id": "C#54"}),
            subscription("sub_last", customer_id="cus_a", product_id="prod_recognised", metadata={"horde_id": "D#55", "alias": "D"}),
        ],
        customers=[customer("cus_a", email="private-a@example.com", name="Private A")],
        products=[product("prod_recognised", name="Recognised")],
    ):
        cached = _cached_supporters()

    assert set(cached) == {"52", "55"}
    assert logged_problems == [
        "Stripe supporters who may not get their benefits: unreadable ['sub_no_customer', 'sub_no_items', 'sub_no_product']",
    ]


@pytest.mark.parametrize(
    ("failing_path", "status"),
    [
        pytest.param("/v1/customers/cus_b", 429, id="rate limit on a customer"),
        pytest.param("/v1/customers/cus_b", 401, id="authentication on a customer"),
        pytest.param("/v1/customers/cus_b", 500, id="server error on a customer"),
        pytest.param("/v1/products/prod_recognised", 503, id="server error on a product"),
    ],
)
def test_stripe_outage_stops_the_refresh_and_keeps_the_previous_cache(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    failing_path: str,
    status: int,
) -> None:
    """A subscriber skipped because Stripe could not be reached would lose their benefits until the next refresh."""
    from horde.database import threads

    subscriptions = [
        subscription("sub_a", customer_id="cus_a", product_id="prod_recognised", metadata={"horde_id": "A#61"}),
        subscription("sub_b", customer_id="cus_b", product_id="prod_recognised", metadata={"horde_id": "B#62"}),
    ]
    customers = [customer("cus_a", email="a@example.com", name="A"), customer("cus_b", email="b@example.com", name="B")]
    products = [product("prod_recognised", name="Recognised")]
    with _sync_from_stripe(monkeypatch, subscriptions=subscriptions, customers=customers, products=products):
        assert set(_cached_supporters()) == {"61", "62"}

    with (
        pytest.raises(threads.stripe.StripeError) as raised,
        _sync_from_stripe(
            monkeypatch,
            subscriptions=subscriptions,
            customers=customers,
            products=products,
            failing_paths={failing_path: status},
        ),
    ):
        pass

    assert not isinstance(raised.value, threads.stripe.InvalidRequestError)
    assert set(_cached_supporters()) == {"61", "62"}


def test_subscriber_of_a_credited_tier_without_an_alias_is_logged(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    logged_problems: list[str],
) -> None:
    """The subscriber keeps the kudos and the allowances. Only the public credit needs the alias."""
    with _sync_from_stripe(
        monkeypatch,
        subscriptions=[
            subscription("sub_patron", customer_id="cus_a", product_id="prod_recognised", metadata={"horde_id": "A#71"}),
            subscription("sub_sponsor", customer_id="cus_a", product_id="prod_sponsor", metadata={"horde_id": "B#72", "alias": ""}),
            subscription(
                "sub_aliased",
                customer_id="cus_a",
                product_id="prod_recognised",
                metadata={"horde_id": "C#73", "alias": "Public Alias"},
            ),
            subscription("sub_uncredited_tier", customer_id="cus_a", product_id="prod_superior", metadata={"horde_id": "D#74"}),
        ],
        customers=[customer("cus_a", email="private-a@example.com", name="Private A")],
        products=[
            product("prod_recognised", name="Recognised"),
            product("prod_sponsor", name="Sponsor"),
            product("prod_superior", name="Superior Person"),
        ],
    ):
        cached = _cached_supporters()

    assert set(cached) == {"71", "72", "73", "74"}
    assert logged_problems == [
        "Stripe supporters who may not get their benefits: credited tier without an alias ['sub_patron', 'sub_sponsor']",
    ]


def test_unchanged_problems_are_logged_as_a_warning_once(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    logged_problems: list[str],
) -> None:
    def refresh(*subscription_ids: str) -> None:
        with _sync_from_stripe(
            monkeypatch,
            subscriptions=[
                subscription(subscription_id, customer_id="cus_a", product_id="prod_recognised") for subscription_id in subscription_ids
            ],
            customers=[customer("cus_a", name="Private A")],
            products=[product("prod_recognised", name="Recognised")],
        ):
            pass

    refresh("sub_unlinked")
    refresh("sub_unlinked")
    assert logged_problems == ["Stripe supporters who may not get their benefits: unlinked ['sub_unlinked']"]

    refresh("sub_unlinked", "sub_new")
    assert logged_problems[1:] == ["Stripe supporters who may not get their benefits: unlinked ['sub_new', 'sub_unlinked']"]
