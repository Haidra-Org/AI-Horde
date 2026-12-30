# SPDX-FileCopyrightText: 2026 db0 <db0@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The sponsors page and the sponsors document credit the same supporters, from Patreon and Stripe alike.

The tests fill the supporter caches and read the rendered output, so the tier rules, the names and the template are all
covered. Stripe entries have the shape written by the refresh, which stores None for a missing alias, name or link.
A Stripe subscriber is credited only by their alias, and a Patreon member by their alias or their name.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from flask import Flask
from flask.testing import FlaskClient

from horde.utils import naive_utcnow

CUSTOM_SPONSOR_COUNT = 2
"""The custom sponsors populated in the test database."""

ReadCredits = Callable[[], tuple[str, str]]
"""Fetches one output and returns its sponsors section and its patrons section."""


def _patreon_member(name: str | None, entitlement_amount: float, **note_fields: Any) -> dict[str, Any]:
    """Create a Patreon cache entry, where the alias and link exist only when the member's note has them."""
    return {"name": name, "email": "patreon@example.com", "entitlement_amount": entitlement_amount, **note_fields}


def _stripe_subscriber(
    alias: str | None,
    product_name: str,
    *,
    name: str | None = "Billing Name",
    sponsor_link: str | None = None,
) -> dict[str, Any]:
    """Create a Stripe cache entry with every field written by the refresh."""
    return {
        "product_name": product_name,
        "email": "stripe@example.com",
        "name": name,
        "horde_id": "1",
        "alias": alias,
        "sponsor_link": sponsor_link,
        "status": "active",
    }


@pytest.fixture
def fill_caches(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Factory: replace the entries of both supporter caches for the test."""
    from horde.patreon import patrons
    from horde.stripe_subs import stripe_subs

    def _fill(*, patreon: list[dict[str, Any]] | None = None, stripe: list[dict[str, Any]] | None = None) -> None:
        monkeypatch.setattr(patrons, "patrons", dict(enumerate(patreon or [], start=1)))
        monkeypatch.setattr(stripe_subs, "patrons", dict(enumerate(stripe or [], start=1001)))

    return _fill


@pytest.fixture
def custom_sponsors(db_session: Any) -> None:
    """Create the custom sponsors managed in the database."""
    from horde.classes.base.custom_sponsors import DEFAULT_CUSTOM_SPONSORS, CustomSponsor

    sponsors = [CustomSponsor(name=name, url=url) for name, url in DEFAULT_CUSTOM_SPONSORS]
    sponsors[0].description = "Sponsor description for rendering tests."
    sponsors.append(
        CustomSponsor(name="Expired custom sponsor", url=None, expires=naive_utcnow() - timedelta(days=1)),
    )
    db_session.add_all(sponsors)
    db_session.commit()


@pytest.fixture(params=["page", "html document"])
def read_credits(
    request: pytest.FixtureRequest,
    app: Flask,
    client: FlaskClient,
    custom_sponsors: None,
) -> ReadCredits:
    """Read the credits from the web page or from the API's HTML document."""
    from horde.flask import cache

    def _read() -> tuple[str, str]:
        # The page is cached for longer than a test takes, so an earlier test's page would be returned.
        with app.app_context():
            cache.clear()
        if request.param == "page":
            response = client.get("/sponsors")
            assert response.status_code == 200, response.get_data(as_text=True)
            html = response.get_data(as_text=True)
        else:
            response = client.get("/api/v2/documents/sponsors", query_string={"format": "html"})
            assert response.status_code == 200, response.get_data(as_text=True)
            html = response.get_json()["html"]
        sponsors_section, separator, patrons_section = html.partition(">Patrons</a></h1>")
        assert separator, "the patrons heading is missing"
        return sponsors_section, patrons_section

    return _read


def _patron_names(patrons_section: str) -> list[str]:
    """Return the names in the comma-separated list below the patrons heading."""
    listed_text = patrons_section.split("<", maxsplit=1)[0].strip()
    return listed_text.split(", ") if listed_text else []


def test_patrons_of_both_services_are_listed_from_the_highest_tier(
    fill_caches: Callable[..., None],
    read_credits: ReadCredits,
) -> None:
    fill_caches(
        patreon=[_patreon_member("Patreon Small", 3), _patreon_member("Patreon Large", 99)],
        stripe=[
            _stripe_subscriber("Stripe Recognised", "Recognised"),
            _stripe_subscriber("Stripe Celebrated", "Celebrated"),
            _stripe_subscriber("Stripe Cherished", "Cherished"),
            _stripe_subscriber("Stripe Treasured", "Treasured"),
        ],
    )

    sponsors_section, patrons_section = read_credits()

    assert _patron_names(patrons_section) == [
        "Patreon Large",
        "Patreon Small",
        "Stripe Celebrated",
        "Stripe Treasured",
        "Stripe Cherished",
        "Stripe Recognised",
    ]
    assert sponsors_section.count("<li><a") - sponsors_section.count("<!-- <li><a") == CUSTOM_SPONSOR_COUNT


def test_sponsors_of_both_services_are_linked_and_not_repeated_as_patrons(
    fill_caches: Callable[..., None],
    read_credits: ReadCredits,
) -> None:
    fill_caches(
        patreon=[_patreon_member("Patreon Sponsor", 100, sponsor_link="https://example.com/patreon")],
        stripe=[_stripe_subscriber("Stripe Sponsor", "Sponsor", sponsor_link="https://example.com/stripe")],
    )

    sponsors_section, patrons_section = read_credits()

    assert '<li><a href="https://example.com/patreon">Patreon Sponsor</a></li>' in sponsors_section
    assert '<li><a href="https://example.com/stripe">Stripe Sponsor</a></li>' in sponsors_section
    assert _patron_names(patrons_section) == []


def test_sponsor_without_a_link_is_listed_as_plain_text(
    fill_caches: Callable[..., None],
    read_credits: ReadCredits,
) -> None:
    fill_caches(
        patreon=[_patreon_member("Patreon Sponsor", 100)],
        stripe=[_stripe_subscriber("Stripe Sponsor", "Sponsor")],
    )

    sponsors_section, _ = read_credits()

    assert "<li>Patreon Sponsor</li>" in sponsors_section
    assert "<li>Stripe Sponsor</li>" in sponsors_section
    assert 'href="None"' not in sponsors_section


def test_alias_replaces_the_real_name(fill_caches: Callable[..., None], read_credits: ReadCredits) -> None:
    fill_caches(
        patreon=[_patreon_member("Private Patreon Name", 10, alias="Patreon Alias")],
        stripe=[
            _stripe_subscriber("Patron Alias", "Recognised", name="Private Patron Name"),
            _stripe_subscriber("Sponsor Alias", "Sponsor", name="Private Sponsor Name"),
        ],
    )

    sponsors_section, patrons_section = read_credits()

    assert _patron_names(patrons_section) == ["Patreon Alias", "Patron Alias"]
    assert "<li>Sponsor Alias</li>" in sponsors_section
    assert "Private" not in sponsors_section + patrons_section


def test_supporters_below_the_credited_tiers_or_on_unknown_products_are_not_listed(
    fill_caches: Callable[..., None],
    read_credits: ReadCredits,
) -> None:
    fill_caches(
        patreon=[_patreon_member("Uncredited Pledge", 2)],
        stripe=[
            _stripe_subscriber("Uncredited Tier", "Superior Person"),
            _stripe_subscriber("Uncredited Product", "Unrelated Product"),
        ],
    )

    sponsors_section, patrons_section = read_credits()

    assert "Uncredited" not in sponsors_section + patrons_section
    assert _patron_names(patrons_section) == []


@pytest.mark.parametrize("missing_alias", [None, ""])
@pytest.mark.parametrize("billing_name", ["Billing Name", None])
def test_stripe_subscribers_without_an_alias_are_left_out(
    fill_caches: Callable[..., None],
    read_credits: ReadCredits,
    missing_alias: str | None,
    billing_name: str | None,
) -> None:
    """The name and the email address of the Stripe customer must not stand in for the missing alias."""
    fill_caches(
        stripe=[
            _stripe_subscriber(missing_alias, "Recognised", name=billing_name),
            _stripe_subscriber(missing_alias, "Sponsor", name=billing_name, sponsor_link="https://example.com/unnamed"),
            _stripe_subscriber("Aliased Patron", "Recognised", name=billing_name),
            _stripe_subscriber("Aliased Sponsor", "Sponsor", name=billing_name),
        ],
    )

    sponsors_section, patrons_section = read_credits()

    assert _patron_names(patrons_section) == ["Aliased Patron"]
    assert "<li>Aliased Sponsor</li>" in sponsors_section
    assert "https://example.com/unnamed" not in sponsors_section
    assert not re.search(r"Billing|None|@example\.com", sponsors_section + patrons_section)


def test_patreon_member_without_an_alias_is_listed_by_name(fill_caches: Callable[..., None], read_credits: ReadCredits) -> None:
    fill_caches(patreon=[_patreon_member("Patreon Patron", 10), _patreon_member("Patreon Sponsor", 100)])

    sponsors_section, patrons_section = read_credits()

    assert _patron_names(patrons_section) == ["Patreon Patron"]
    assert "<li>Patreon Sponsor</li>" in sponsors_section


@pytest.mark.parametrize("unusable_alias", [None, "", "   ", 1234, ["Listed", "Twice"], {"name": "Nested"}, True])
def test_patreon_alias_that_is_not_text_leaves_only_that_member_out(
    fill_caches: Callable[..., None],
    read_credits: ReadCredits,
    unusable_alias: Any,
) -> None:
    """The note is written by hand. The member's name must not stand in for an alias that cannot be published."""
    fill_caches(
        patreon=[
            _patreon_member("Private Patron Name", 10, alias=unusable_alias),
            _patreon_member("Private Sponsor Name", 100, alias=unusable_alias, sponsor_link="https://example.com/unnamed"),
            _patreon_member("Named Patron", 10),
            _patreon_member("Named Sponsor", 100),
        ],
    )

    sponsors_section, patrons_section = read_credits()

    assert _patron_names(patrons_section) == ["Named Patron"]
    assert "<li>Named Sponsor</li>" in sponsors_section
    assert "https://example.com/unnamed" not in sponsors_section
    assert not re.search(r"Private|None|1234|Listed|Nested|True", sponsors_section + patrons_section)


def test_patreon_member_without_a_name_or_an_alias_is_left_out(fill_caches: Callable[..., None], read_credits: ReadCredits) -> None:
    fill_caches(
        patreon=[
            _patreon_member(None, 10),
            _patreon_member(None, 100),
            _patreon_member(None, 10, alias="Aliased Patron"),
            _patreon_member("Named Sponsor", 100),
        ],
    )

    sponsors_section, patrons_section = read_credits()

    assert _patron_names(patrons_section) == ["Aliased Patron"]
    assert "<li>Named Sponsor</li>" in sponsors_section
    assert "None" not in sponsors_section + patrons_section


def test_patreon_sponsor_link_that_is_not_text_is_not_rendered(fill_caches: Callable[..., None], read_credits: ReadCredits) -> None:
    fill_caches(patreon=[_patreon_member("Patreon Sponsor", 100, sponsor_link=["https://example.com/listed"])])

    sponsors_section, _ = read_credits()

    assert "<li>Patreon Sponsor</li>" in sponsors_section
    assert "example.com/listed" not in sponsors_section


def test_empty_caches_leave_only_the_fixed_sponsors(
    fill_caches: Callable[..., None],
    read_credits: ReadCredits,
) -> None:
    fill_caches()

    sponsors_section, patrons_section = read_credits()

    assert "NLNet: NGI Zero Core Fund" in sponsors_section
    assert _patron_names(patrons_section) == []


def test_expired_custom_sponsors_are_not_listed(
    custom_sponsors: None,
    read_credits: ReadCredits,
) -> None:
    sponsors_section, _ = read_credits()

    assert "Expired custom sponsor" not in sponsors_section


def test_custom_sponsor_description_is_displayed(read_credits: ReadCredits) -> None:
    sponsors_section, _ = read_credits()

    name_index = sponsors_section.index("GetIPIntel.net - Free Proxy/VPN Detection")
    description_index = sponsors_section.index("Sponsor description for rendering tests.")
    assert name_index < description_index


def test_sponsors_api_returns_json_records_with_custom_sponsor_details(
    client: FlaskClient,
    custom_sponsors: None,
) -> None:
    response = client.get("/api/v2/sponsors")

    assert response.status_code == 200, response.get_data(as_text=True)
    sponsors = response.get_json()
    custom_sponsor = next(sponsor for sponsor in sponsors if sponsor["name"] == "GetIPIntel.net - Free Proxy/VPN Detection")
    assert isinstance(custom_sponsor["id"], int)
    assert custom_sponsor["description"] == "Sponsor description for rendering tests."
    assert all(sponsor["name"] != "Expired custom sponsor" for sponsor in sponsors)


def test_sponsors_api_includes_subscription_sponsors(
    fill_caches: Callable[..., None],
    client: FlaskClient,
    custom_sponsors: None,
) -> None:
    fill_caches(
        patreon=[_patreon_member("Patreon Sponsor", 100, sponsor_link="https://example.com/patreon")],
        stripe=[_stripe_subscriber("Stripe Sponsor", "Sponsor", sponsor_link="https://example.com/stripe")],
    )

    response = client.get("/api/v2/sponsors")

    assert response.status_code == 200, response.get_data(as_text=True)
    sponsors = response.get_json()
    assert any(sponsor["name"] == "Patreon Sponsor" for sponsor in sponsors)
    assert any(sponsor["name"] == "Stripe Sponsor" for sponsor in sponsors)


def test_markdown_document_credits_both_services(
    fill_caches: Callable[..., None],
    client: FlaskClient,
    custom_sponsors: None,
) -> None:
    fill_caches(
        patreon=[_patreon_member("Patreon Patron", 10)],
        stripe=[
            _stripe_subscriber("Stripe Patron", "Recognised"),
            _stripe_subscriber("Linked Sponsor", "Sponsor", sponsor_link="https://example.com/stripe"),
            _stripe_subscriber("Plain Sponsor", "Sponsor"),
        ],
    )

    response = client.get("/api/v2/documents/sponsors", query_string={"format": "markdown"})

    assert response.status_code == 200, response.get_json()
    markdown = response.get_json()["markdown"]
    assert "Patreon Patron, Stripe Patron" in markdown
    assert "[Linked Sponsor](https://example.com/stripe)" in markdown
    assert "* Plain Sponsor" in markdown
    assert "[NLNet: NGI Zero Core Fund](https://nlnet.nl/project/AI-Horde/)" in markdown
