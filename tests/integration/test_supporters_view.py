# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Test the admin endpoint after refreshing Stripe subscriptions against a local API stub.

Patreon fixtures populate the cache and report directly. Unit tests cover the Patreon refresh.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from flask import Flask
from flask.testing import FlaskClient

from horde.utils import naive_utcnow
from tests.dependency_runtime import create_schema, drop_schema, new_test_schema_name
from tests.fixture_types import ApiUser, MakeApiUser
from tests.integration._stripe_api_stub import (
    RECOGNISED_MONTHLY_KUDOS,
    SUPERIOR_PERSON_MONTHLY_KUDOS,
    customer,
    product,
    refreshing_from_stripe,
    subscription,
)

pytest.importorskip("stripe")

AGENT = "aihorde_ci_client:1.0:(test)ci"
SUPPORTERS_PATH = "/api/v2/operations/supporters"
PRODUCTS = [
    product("prod_superior", name="Superior Person"),
    product("prod_recognised", name="Recognised"),
    product("prod_sponsor", name="Sponsor"),
    product("prod_other", name="Unrelated Product"),
]
"""A tier without a public credit, a patron tier, the sponsor tier, and a product that is not a tier."""
MODERATOR_MONTHLY_KUDOS = 300_000
MISSING_USER_ID = 987_654_321
"""A user ID that does not exist in the test database."""


@pytest.fixture(autouse=True)
def _clean_supporter_state(app: Flask, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start each test without a saved report or cache, and without a rate limit."""
    from horde.database import threads
    from horde.horde_redis import horde_redis as hr
    from horde.limiter import limiter
    from horde.patreon import patrons
    from horde.stripe_subs import stripe_subs

    for key in ["patreon_cache", "stripe_cache", "patreon_report", "stripe_report", "patreon_report_failure", "stripe_report_failure"]:
        hr.horde_r_delete(key)
    monkeypatch.setattr(patrons, "patrons", {})
    monkeypatch.setattr(stripe_subs, "patrons", {})
    monkeypatch.setattr(threads, "_previous_supporter_problems", {})
    previous = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = previous


@pytest.fixture
def admin(make_api_user: MakeApiUser, monkeypatch: pytest.MonkeyPatch) -> ApiUser:
    """Return a user listed in ``ADMINS``, who is not a moderator."""
    admin_user = make_api_user()
    monkeypatch.setenv("ADMINS", json.dumps([admin_user.alias]))
    return admin_user


def _headers(api_key: str) -> dict[str, str]:
    return {"apikey": api_key, "Client-Agent": AGENT}


def _paying(
    subscription_id: str,
    *,
    product_id: str = "prod_superior",
    user: ApiUser | None = None,
    horde_id: str | None = None,
    alias: str | None = None,
    billing_interval: str = "month",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return an active subscription and its customer, linked by the metadata when a user or a ``horde_id`` is given.

    The customer has a name and an email address that contain the subscription ID, so a test can search for them.
    """
    metadata = {}
    if user is not None:
        metadata["horde_id"] = user.alias
    if horde_id is not None:
        metadata["horde_id"] = horde_id
    if alias is not None:
        metadata["alias"] = alias
    return (
        subscription(
            subscription_id,
            customer_id=f"cus_{subscription_id}",
            product_id=product_id,
            metadata=metadata,
            billing_interval=billing_interval,
        ),
        customer(f"cus_{subscription_id}", email=f"{subscription_id}@example.com", name=f"Private {subscription_id}"),
    )


def _refresh_stripe(
    monkeypatch: pytest.MonkeyPatch,
    paying: list[tuple[dict[str, Any], dict[str, Any]]],
    failing_paths: dict[str, int] | None = None,
) -> None:
    """Run the Stripe refresh for the given subscriptions and load the stored cache into this node."""
    from horde.stripe_subs import stripe_subs

    with refreshing_from_stripe(
        monkeypatch,
        subscriptions=[paid_subscription for paid_subscription, _ in paying],
        customers=[paying_customer for _, paying_customer in paying],
        products=PRODUCTS,
        failing_paths=failing_paths,
    ):
        stripe_subs.call_function()


def _set_user(user: ApiUser, **values: Any) -> None:
    """Set columns of a user, such as the contact field or the date of the last monthly grant."""
    from horde.classes.base.user import User
    from horde.flask import db

    db.session.query(User).filter_by(id=user.id).update(values)
    db.session.commit()


def _view(client: FlaskClient, admin: ApiUser, **query: str) -> dict[str, dict[str, Any]]:
    """Return the service blocks of the view by service."""
    response = client.get(SUPPORTERS_PATH, headers=_headers(admin.api_key), query_string=query)
    assert response.status_code == 200, response.get_data(as_text=True)
    return {service_view["service"]: service_view for service_view in response.get_json()["services"]}


def _rows(service_view: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return the rows of a service block by member or subscription ID."""
    return {row["source_id"]: row for row in service_view["supporters"]}


def _save_patreon_member(user_id: int, *, member_id: str, monthly_amount: float) -> None:
    """Save a Patreon report and cache with one linked member, as the Patreon refresh does."""
    from horde.patreon import patrons
    from horde.supporter_report import SupporterLink, SupporterReportEntry, save_supporter_report
    from horde.supporter_tiers import SupportService

    entry = SupporterReportEntry(
        source_id=member_id,
        name=f"Private {member_id}",
        email=f"{member_id}@example.com",
        user_id=user_id,
        linked_by=SupporterLink.NOTE,
        tier="Tier",
        months_between_charges=1,
        reported_amount=monthly_amount,
        monthly_amount=monthly_amount,
        in_effect=True,
    )
    save_supporter_report(service=SupportService.PATREON, build_entries=lambda: [entry])
    patrons.patrons = {user_id: {"name": entry.name, "email": entry.email, "entitlement_amount": monthly_amount}}


def test_admin_reads_the_view_without_caching(client: FlaskClient, admin: ApiUser, monkeypatch: pytest.MonkeyPatch) -> None:
    _refresh_stripe(monkeypatch, [_paying("sub_a")])

    response = client.get(SUPPORTERS_PATH, headers=_headers(admin.api_key))

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert "sub_a@example.com" in response.get_data(as_text=True)


@pytest.mark.parametrize(
    ("requester", "status", "return_code"),
    [
        pytest.param("moderator", 403, "NotAdmin", id="moderator"),
        pytest.param("ordinary user", 403, "NotAdmin", id="ordinary user"),
        pytest.param("invalid key", 401, "InvalidAPIKey", id="invalid key"),
        pytest.param("missing key", 400, None, id="missing key"),
    ],
)
def test_only_an_admin_reads_the_view(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
    requester: str,
    status: int,
    return_code: str | None,
) -> None:
    """A moderator without admin access should receive a denial without supporter data."""
    _refresh_stripe(monkeypatch, [_paying("sub_a")])
    headers = {
        "moderator": _headers(make_api_user(moderator=True).api_key),
        "ordinary user": _headers(make_api_user().api_key),
        "invalid key": _headers("a-key-of-nobody"),
        "missing key": {"Client-Agent": AGENT},
    }[requester]

    response = client.get(SUPPORTERS_PATH, headers=headers)

    assert response.status_code == status
    assert response.get_json().get("rc") == return_code
    assert "sub_a" not in response.get_data(as_text=True)


@pytest.mark.parametrize("admins", [None, "[]"])
def test_nobody_reads_the_view_when_admins_are_not_configured(
    client: FlaskClient,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
    admins: str | None,
) -> None:
    if admins is None:
        monkeypatch.delenv("ADMINS", raising=False)
    else:
        monkeypatch.setenv("ADMINS", admins)

    response = client.get(SUPPORTERS_PATH, headers=_headers(make_api_user(moderator=True).api_key))

    assert response.status_code == 403
    assert response.get_json()["rc"] == "NotAdmin"


def test_view_is_empty_before_the_first_refresh(client: FlaskClient, admin: ApiUser) -> None:
    response = client.get(SUPPORTERS_PATH, headers=_headers(admin.api_key))

    assert response.status_code == 200
    empty = {
        "refreshed_at": None,
        "last_failure_at": None,
        "last_failure_class": None,
        "is_stale": False,
        "supporter_count": 0,
        "problem_count": 0,
        "supporters": [],
    }
    assert response.get_json() == {"services": [{"service": "patreon", **empty}, {"service": "stripe", **empty}]}


def test_each_problem_is_shown_for_its_supporter_and_not_for_a_healthy_one(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check every row to catch labels assigned to the wrong subscription."""
    healthy, unknown_tier, no_alias, by_email, twice, both, behind, on_time, never_received = (make_api_user() for _ in range(9))
    _set_user(by_email, contact="sub_by_email@example.com")
    _set_user(healthy, monthly_kudos_last_received=naive_utcnow() - timedelta(days=10))
    _set_user(on_time, monthly_kudos_last_received=naive_utcnow() - timedelta(days=40))
    _set_user(behind, monthly_kudos_last_received=naive_utcnow() - timedelta(days=100))
    # An unknown product contributes zero kudos, so this account cannot accumulate overdue grants.
    _set_user(unknown_tier, monthly_kudos_last_received=naive_utcnow() - timedelta(days=100))
    _save_patreon_member(both.id, member_id="member_both", monthly_amount=1)

    _refresh_stripe(
        monkeypatch,
        [
            _paying("sub_healthy", product_id="prod_recognised", user=healthy, alias="Public Alias"),
            _paying("sub_unlinked"),
            _paying("sub_unreadable", horde_id="somebody"),
            _paying("sub_missing_user", horde_id=f"Ghost#{MISSING_USER_ID}"),
            _paying("sub_unknown_tier", product_id="prod_other", user=unknown_tier),
            _paying("sub_no_alias", product_id="prod_recognised", user=no_alias),
            _paying("sub_by_email"),
            _paying("sub_twice_first", user=twice),
            _paying("sub_twice_last", user=twice),
            _paying("sub_both", user=both),
            _paying("sub_behind", user=behind),
            _paying("sub_on_time", user=on_time),
            _paying("sub_never_received", user=never_received),
        ],
    )

    view = _view(client, admin)
    stripe_rows = _rows(view["stripe"])
    assert {subscription_id: row["problems"] for subscription_id, row in stripe_rows.items()} == {
        "sub_healthy": [],
        "sub_unlinked": ["unlinked"],
        "sub_unreadable": ["unreadable"],
        "sub_missing_user": ["user_not_found"],
        "sub_unknown_tier": ["unknown_tier"],
        "sub_no_alias": ["no_alias"],
        "sub_by_email": ["linked_by_email"],
        "sub_twice_first": ["duplicate"],
        "sub_twice_last": ["duplicate"],
        "sub_both": ["both_services"],
        "sub_behind": ["grants_behind"],
        "sub_on_time": [],
        "sub_never_received": [],
    }
    assert _rows(view["patreon"])["member_both"]["problems"] == ["both_services"]
    assert (view["stripe"]["supporter_count"], view["stripe"]["problem_count"]) == (13, 10)

    assert {subscription_id: row["linked_by"] for subscription_id, row in stripe_rows.items() if row["linked_by"] != "metadata"} == {
        "sub_unlinked": None,
        "sub_unreadable": None,
        "sub_by_email": "email",
    }
    assert {subscription_id for subscription_id, row in stripe_rows.items() if not row["in_effect"]} == {
        "sub_unlinked",
        "sub_unreadable",
        "sub_twice_first",
    }
    assert (stripe_rows["sub_twice_first"]["monthly_grant"], stripe_rows["sub_twice_last"]["monthly_grant"]) == (
        0,
        SUPERIOR_PERSON_MONTHLY_KUDOS,
    )
    assert (stripe_rows["sub_by_email"]["user_id"], stripe_rows["sub_by_email"]["username"]) == (by_email.id, by_email.username)
    assert (stripe_rows["sub_missing_user"]["user_id"], stripe_rows["sub_missing_user"]["username"]) == (MISSING_USER_ID, None)
    assert {subscription_id: row["grants_behind"] for subscription_id, row in stripe_rows.items()} == {
        "sub_healthy": 0,
        "sub_unlinked": None,
        "sub_unreadable": None,
        "sub_missing_user": None,
        "sub_unknown_tier": 0,
        "sub_no_alias": 0,
        "sub_by_email": 0,
        "sub_twice_first": 0,
        "sub_twice_last": 0,
        "sub_both": 0,
        "sub_behind": 2,
        "sub_on_time": 0,
        "sub_never_received": 0,
    }
    assert stripe_rows["sub_unknown_tier"]["next_due"] is None
    assert stripe_rows["sub_never_received"]["next_due"] is None
    assert datetime.fromisoformat(stripe_rows["sub_on_time"]["next_due"]) < datetime.now(UTC)
    assert datetime.fromisoformat(stripe_rows["sub_healthy"]["next_due"]) > datetime.now(UTC)


def test_view_shows_how_the_supporter_pays(client: FlaskClient, admin: ApiUser, monkeypatch: pytest.MonkeyPatch) -> None:
    _refresh_stripe(
        monkeypatch,
        [
            _paying("sub_monthly", product_id="prod_recognised"),
            _paying("sub_yearly", product_id="prod_sponsor", billing_interval="year"),
            _paying("sub_weekly", billing_interval="week"),
        ],
    )

    rows = _rows(_view(client, admin)["stripe"])

    assert {subscription_id: (row["tier"], row["months_between_charges"]) for subscription_id, row in rows.items()} == {
        "sub_monthly": ("Recognised", 1),
        "sub_yearly": ("Sponsor", 12),
        "sub_weekly": ("Superior Person", None),
    }
    assert (rows["sub_monthly"]["name"], rows["sub_monthly"]["email"]) == ("Private sub_monthly", "sub_monthly@example.com")


def test_grant_and_public_name_match_the_award_and_the_sponsors_page(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compare each reported grant with the kudos actually credited to that account."""
    from horde.classes.base.user import User
    from horde.flask import db
    from horde.supporters import get_supporter_credits

    plain, patron, unlisted_patron, sponsor, unknown_tier, twice = (make_api_user() for _ in range(6))
    moderator_with_manual_kudos = make_api_user(moderator=True)
    _set_user(moderator_with_manual_kudos, monthly_kudos=5_000)
    _refresh_stripe(
        monkeypatch,
        [
            _paying("sub_plain", user=plain, alias="Tier Without A Credit"),
            _paying("sub_patron", product_id="prod_recognised", user=patron, alias="Patron Alias"),
            _paying("sub_unlisted", product_id="prod_recognised", user=unlisted_patron),
            _paying("sub_sponsor", product_id="prod_sponsor", user=sponsor, alias="Sponsor Alias"),
            _paying("sub_unknown_tier", product_id="prod_other", user=unknown_tier, alias="Not A Tier"),
            _paying("sub_twice_first", product_id="prod_sponsor", user=twice, alias="Replaced Alias"),
            _paying("sub_twice_last", product_id="prod_recognised", user=twice, alias="Alias In Effect"),
            _paying("sub_moderator", user=moderator_with_manual_kudos),
        ],
    )

    rows = _rows(_view(client, admin)["stripe"])

    awarded: dict[int, int] = {}
    monkeypatch.setattr(User, "modify_kudos", lambda self, kudos, *args, **kwargs: awarded.__setitem__(self.id, kudos))
    for user in db.session.query(User).filter(User.id.in_([row["user_id"] for row in rows.values()])).all():
        user.receive_monthly_kudos()
    db.session.rollback()
    rows_in_effect = {row["user_id"]: row for row in rows.values() if row["in_effect"]}
    assert {user_id: row["total_monthly_grant"] for user_id, row in rows_in_effect.items() if row["total_monthly_grant"]} == awarded
    assert awarded == {
        plain.id: SUPERIOR_PERSON_MONTHLY_KUDOS,
        patron.id: RECOGNISED_MONTHLY_KUDOS,
        unlisted_patron.id: RECOGNISED_MONTHLY_KUDOS,
        sponsor.id: 1_500_000,
        twice.id: RECOGNISED_MONTHLY_KUDOS,
        moderator_with_manual_kudos.id: SUPERIOR_PERSON_MONTHLY_KUDOS + 5_000 + MODERATOR_MONTHLY_KUDOS,
    }
    assert (rows["sub_moderator"]["monthly_grant"], rows["sub_moderator"]["manual_monthly_kudos"]) == (
        SUPERIOR_PERSON_MONTHLY_KUDOS,
        5_000,
    )
    assert (rows["sub_unknown_tier"]["monthly_grant"], rows["sub_unknown_tier"]["total_monthly_grant"]) == (0, 0)
    assert rows["sub_twice_first"]["monthly_grant"] == 0

    supporter_credits = get_supporter_credits()
    assert supporter_credits.patron_names == ["Patron Alias", "Alias In Effect"]
    assert sorted(supporter_credits.patron_names) == sorted(
        row["public_name"] for row in rows.values() if row["credit"] == "patron" and row["public_name"]
    )
    assert [sponsor_credit["name"] for sponsor_credit in supporter_credits.sponsors] == [
        row["public_name"] for row in rows.values() if row["credit"] == "sponsor" and row["public_name"]
    ]
    assert {subscription_id: (row["credit"], row["public_name"]) for subscription_id, row in rows.items()} == {
        "sub_plain": ("none", None),
        "sub_patron": ("patron", "Patron Alias"),
        "sub_unlisted": ("patron", None),
        "sub_sponsor": ("sponsor", "Sponsor Alias"),
        "sub_unknown_tier": ("none", None),
        "sub_twice_first": ("none", None),
        "sub_twice_last": ("patron", "Alias In Effect"),
        "sub_moderator": ("none", None),
    }


@pytest.mark.parametrize(
    ("product_id", "days_since_last_grant"),
    [
        pytest.param("prod_superior", None, id="grant never received"),
        pytest.param("prod_superior", 10, id="grant received this month"),
        pytest.param("prod_superior", 40, id="one grant due"),
        pytest.param("prod_superior", 100, id="three grants due"),
        pytest.param("prod_superior", 400, id="a year of grants due"),
        pytest.param("prod_other", None, id="grant of zero never received"),
        pytest.param("prod_other", 100, id="grant of zero long overdue"),
    ],
)
def test_grants_behind_match_the_grants_the_award_gives(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
    product_id: str,
    days_since_last_grant: int | None,
) -> None:
    """Count grants after the first successful run to check `grants_behind`."""
    from horde.classes.base.user import User
    from horde.flask import db

    supporter = make_api_user()
    if days_since_last_grant is not None:
        _set_user(supporter, monthly_kudos_last_received=naive_utcnow() - timedelta(days=days_since_last_grant))
    _refresh_stripe(monkeypatch, [_paying("sub_a", product_id=product_id, user=supporter)])

    row = _rows(_view(client, admin)["stripe"])["sub_a"]

    grants: list[int] = []
    monkeypatch.setattr(User, "modify_kudos", lambda self, kudos, *args, **kwargs: grants.append(kudos))
    user = db.session.query(User).filter_by(id=supporter.id).one()
    grants_given = -1
    while grants_given != len(grants):
        grants_given = len(grants)
        user.receive_monthly_kudos()
    db.session.rollback()

    assert row["grants_behind"] == max(len(grants) - 1, 0)
    assert ("grants_behind" in row["problems"]) == (len(grants) > 1)


def test_failed_refresh_keeps_the_supporters_and_shows_the_failure(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horde.database import threads

    supporter = make_api_user()
    paying = [_paying("sub_a", user=supporter), _paying("sub_unlinked")]
    _refresh_stripe(monkeypatch, paying)
    before = _view(client, admin)["stripe"]
    assert (before["is_stale"], before["last_failure_at"], before["last_failure_class"]) == (False, None, None)

    with pytest.raises(threads.stripe.StripeError):
        _refresh_stripe(monkeypatch, paying, failing_paths={"/v1/subscriptions": 500})

    after = _view(client, admin)["stripe"]
    assert after["supporters"] == before["supporters"]
    assert after["refreshed_at"] == before["refreshed_at"]
    assert (after["is_stale"], after["last_failure_class"]) == (True, "APIError")
    assert datetime.fromisoformat(after["last_failure_at"]) >= datetime.fromisoformat(after["refreshed_at"])

    _refresh_stripe(monkeypatch, paying)
    recovered = _view(client, admin)["stripe"]
    assert (recovered["is_stale"], recovered["last_failure_class"]) == (False, "APIError")


def test_refresh_that_fails_before_any_report_shows_the_failure_without_supporters(
    client: FlaskClient,
    admin: ApiUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from horde.database import threads

    with pytest.raises(threads.stripe.StripeError):
        _refresh_stripe(monkeypatch, [_paying("sub_a")], failing_paths={"/v1/subscriptions": 503})

    view = _view(client, admin)
    assert (view["stripe"]["refreshed_at"], view["stripe"]["supporters"], view["stripe"]["is_stale"]) == (None, [], True)
    assert (view["patreon"]["is_stale"], view["patreon"]["last_failure_at"]) == (False, None)


def test_failing_report_does_not_stop_or_change_the_cache_write(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A report failure must leave the benefits cache unchanged."""
    from horde.database import threads
    from horde.horde_redis import horde_redis as hr

    first, second = make_api_user(), make_api_user()
    paying = [
        _paying("sub_a", user=first),
        _paying("sub_unlinked"),
        _paying("sub_b_first", user=second),
        _paying("sub_b_last", product_id="prod_recognised", user=second),
    ]
    _refresh_stripe(monkeypatch, paying)
    expected_cache = hr.horde_r.get("stripe_cache")
    saved_report = hr.horde_r.get("stripe_report")
    assert set(json.loads(expected_cache)) == {str(first.id), str(second.id)}
    hr.horde_r_delete("stripe_cache")

    def failing_entries(**kwargs: Any) -> list[Any]:
        raise RuntimeError("sub_a@example.com")

    monkeypatch.setattr(threads, "_stripe_report_entries", failing_entries)
    _refresh_stripe(monkeypatch, paying)

    assert hr.horde_r.get("stripe_cache") == expected_cache
    assert hr.horde_r.get("stripe_report") == saved_report
    stale = _view(client, admin)["stripe"]
    assert (stale["is_stale"], stale["last_failure_class"]) == (True, "RuntimeError")


def test_name_and_email_address_are_only_in_the_admin_response(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
    log_records: list[tuple[str, str]],
) -> None:
    """Keep Stripe billing names and email addresses out of logs and public pages."""
    from horde.database import threads

    sponsor, twice = make_api_user(), make_api_user()
    paying = [
        _paying("sub_sponsor", product_id="prod_sponsor", user=sponsor, alias="Sponsor Alias"),
        _paying("sub_unlinked", product_id="prod_recognised"),
        _paying("sub_unreadable", horde_id="somebody"),
        _paying("sub_missing_user", horde_id=f"Ghost#{MISSING_USER_ID}"),
        _paying("sub_twice_first", user=twice),
        _paying("sub_twice_last", user=twice),
    ]
    _refresh_stripe(monkeypatch, paying)

    admin_response = client.get(SUPPORTERS_PATH, headers=_headers(admin.api_key)).get_data(as_text=True)
    refused_response = client.get(SUPPORTERS_PATH, headers=_headers(make_api_user(moderator=True).api_key)).get_data(as_text=True)
    sponsors_document = client.get("/api/v2/documents/sponsors", headers={"Client-Agent": AGENT}).get_data(as_text=True)
    sponsors_page = client.get("/sponsors").get_data(as_text=True)
    monkeypatch.setattr(threads, "_stripe_report_entries", lambda **kwargs: 1 / 0)
    _refresh_stripe(monkeypatch, paying)
    with pytest.raises(threads.stripe.StripeError):
        _refresh_stripe(monkeypatch, paying, failing_paths={"/v1/subscriptions": 500})

    for paid_subscription, _ in paying:
        assert f"{paid_subscription['id']}@example.com" in admin_response
        assert f"Private {paid_subscription['id']}" in admin_response
    assert "Sponsor Alias" in sponsors_document
    assert "Sponsor Alias" in sponsors_page
    logged = "\n".join(message for _, message in log_records)
    assert "The stripe supporter report could not be saved: ZeroDivisionError" in logged
    for text in [refused_response, sponsors_document, sponsors_page, logged]:
        assert "@example.com" not in text
        assert "Private sub_" not in text


def test_membership_that_the_node_has_not_loaded_is_shown_without_a_grant(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new membership can appear in the report before the server reloads its cache."""
    from horde.stripe_subs import stripe_subs

    supporter = make_api_user()
    paying = [_paying("sub_new", product_id="prod_recognised", user=supporter, alias="New Alias")]
    with refreshing_from_stripe(
        monkeypatch,
        subscriptions=[paid_subscription for paid_subscription, _ in paying],
        customers=[paying_customer for _, paying_customer in paying],
        products=PRODUCTS,
    ):
        pass

    before_reload = _rows(_view(client, admin)["stripe"])["sub_new"]
    assert (before_reload["in_effect"], before_reload["problems"]) == (True, ["not_loaded"])
    assert (before_reload["monthly_grant"], before_reload["credit"], before_reload["public_name"]) == (0, "none", None)

    stripe_subs.call_function()

    after_reload = _rows(_view(client, admin)["stripe"])["sub_new"]
    assert after_reload["problems"] == []
    assert (after_reload["monthly_grant"], after_reload["credit"], after_reload["public_name"]) == (
        RECOGNISED_MONTHLY_KUDOS,
        "patron",
        "New Alias",
    )


def test_service_and_problem_filters_select_the_rows(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy, patreon_member = make_api_user(), make_api_user()
    _save_patreon_member(patreon_member.id, member_id="member_a", monthly_amount=1)
    _refresh_stripe(monkeypatch, [_paying("sub_healthy", user=healthy), _paying("sub_unlinked")])

    everything = _view(client, admin)
    assert list(everything) == ["patreon", "stripe"]
    assert set(_rows(everything["stripe"])) == {"sub_healthy", "sub_unlinked"}

    only_stripe = _view(client, admin, service="stripe")
    assert list(only_stripe) == ["stripe"]
    assert only_stripe["stripe"] == everything["stripe"]

    only_patreon = _view(client, admin, service="patreon")
    assert list(only_patreon) == ["patreon"]
    assert set(_rows(only_patreon["patreon"])) == {"member_a"}

    with_problems = _view(client, admin, problems_only="true")
    assert set(_rows(with_problems["stripe"])) == {"sub_unlinked"}
    assert with_problems["patreon"]["supporters"] == []
    assert (with_problems["stripe"]["supporter_count"], with_problems["stripe"]["problem_count"]) == (2, 1)
    assert (with_problems["patreon"]["supporter_count"], with_problems["patreon"]["problem_count"]) == (1, 0)


def test_user_with_both_services_is_found_when_one_service_is_requested(
    client: FlaskClient,
    admin: ApiUser,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    both, only_stripe = make_api_user(), make_api_user()
    _save_patreon_member(both.id, member_id="member_both", monthly_amount=1)
    _refresh_stripe(monkeypatch, [_paying("sub_both", user=both), _paying("sub_only_stripe", user=only_stripe)])

    rows = _rows(_view(client, admin, service="stripe")["stripe"])

    assert {subscription_id: row["problems"] for subscription_id, row in rows.items()} == {
        "sub_both": ["both_services"],
        "sub_only_stripe": [],
    }
    assert rows["sub_both"]["total_monthly_grant"] == SUPERIOR_PERSON_MONTHLY_KUDOS + 10_000


def test_unknown_service_is_refused(client: FlaskClient, admin: ApiUser) -> None:
    response = client.get(SUPPORTERS_PATH, headers=_headers(admin.api_key), query_string={"service": "paypal"})

    assert response.status_code == 400
    assert response.get_json()["rc"] == "InvalidSupportService"


def test_admin_can_patch_custom_sponsor_fields(
    app: Flask,
    client: FlaskClient,
    admin: ApiUser,
) -> None:
    from horde.classes.base.custom_sponsors import CustomSponsor
    from horde.flask import db

    with app.app_context():
        sponsor = CustomSponsor(
            name="Sponsor before",
            url="https://example.com/before",
            description="Old description",
            expires=datetime(2030, 1, 1),
        )
        db.session.add(sponsor)
        db.session.commit()
        sponsor_id = sponsor.id

    try:
        response = client.patch(
            "/api/v2/sponsors",
            headers=_headers(admin.api_key),
            query_string={"sponsor_id": sponsor_id},
            json={"description": "New description"},
        )

        assert response.status_code == 200, response.get_json()
        updated = response.get_json()
        assert updated["name"] == "Sponsor before"
        assert updated["url"] == "https://example.com/before"
        assert updated["description"] == "New description"
        assert updated["expires"] == "2030-01-01T00:00:00+00:00"

        response = client.patch(
            "/api/v2/sponsors",
            headers=_headers(admin.api_key),
            query_string={"sponsor_id": sponsor_id},
            json={"url": None, "expires": None},
        )

        assert response.status_code == 200, response.get_json()
        updated = response.get_json()
        assert "url" not in updated
        assert "expires" not in updated
        assert updated["description"] == "New description"
    finally:
        with app.app_context():
            db.session.query(CustomSponsor).filter_by(id=sponsor_id).delete()
            db.session.commit()


@pytest.fixture
def remove_custom_sponsors(app: Flask) -> Iterator[None]:
    """Delete the custom sponsors a test created."""
    from horde.classes.base.custom_sponsors import CustomSponsor
    from horde.flask import db

    with app.app_context():
        existing_ids = [sponsor_id for (sponsor_id,) in db.session.query(CustomSponsor.id)]
    yield
    with app.app_context():
        db.session.query(CustomSponsor).filter(CustomSponsor.id.not_in(existing_ids)).delete()
        db.session.commit()


@pytest.mark.usefixtures("remove_custom_sponsors")
def test_admin_can_create_a_custom_sponsor_with_null_optional_fields(client: FlaskClient, admin: ApiUser) -> None:
    response = client.post(
        "/api/v2/sponsors",
        headers=_headers(admin.api_key),
        json={"name": "Plain sponsor", "url": None, "description": None, "expires": None},
    )

    assert response.status_code == 200, response.get_json()
    created = response.get_json()
    assert created["name"] == "Plain sponsor"
    assert created.keys() == {"id", "name"}


@pytest.mark.usefixtures("remove_custom_sponsors")
@pytest.mark.parametrize(
    ("field", "value", "expected_code"),
    [
        ("name", "", "InvalidSponsorName"),
        ("name", " ", "InvalidSponsorName"),
        ("name", 5, "InvalidSponsorName"),
        ("name", None, "InvalidSponsorName"),
        ("name", "\ud800", "InvalidSponsorName"),
        ("url", 5, "InvalidSponsorURL"),
        ("url", "ftp://example.org", "InvalidSponsorURL"),
        ("url", "https://:443", "InvalidSponsorURL"),
        ("url", "https://example.org:invalid", "InvalidSponsorURL"),
        ("url", "https://a b", "InvalidSponsorURL"),
        ("url", "https://example.org/\ud800", "InvalidSponsorURL"),
        ("description", 5, "InvalidSponsorDescription"),
        ("description", "\ud800", "InvalidSponsorDescription"),
        ("expires", 5, "InvalidSponsorExpiry"),
        ("expires", "2030-01-01T00:00:00", "InvalidSponsorExpiry"),
        ("expires", "9999-12-31T23:59:59-05:00", "InvalidSponsorExpiry"),
        ("expire", "2030-01-01T00:00:00Z", "InvalidSponsorFields"),
    ],
)
def test_unusable_sponsor_field_is_refused(
    client: FlaskClient,
    admin: ApiUser,
    field: str,
    value: object,
    expected_code: str,
) -> None:
    response = client.post("/api/v2/sponsors", headers=_headers(admin.api_key), json={"name": "Sponsor", field: value})

    assert response.status_code == 400
    assert response.get_json()["rc"] == expected_code


@pytest.mark.usefixtures("remove_custom_sponsors")
@pytest.mark.parametrize(
    ("body", "expected_code"),
    [
        ({}, "NoSponsorFields"),
        (["Sponsor"], "NoSponsorFields"),
        ({"url": "https://example.org"}, "InvalidSponsorName"),
    ],
)
def test_sponsor_body_without_a_name_is_refused(client: FlaskClient, admin: ApiUser, body: object, expected_code: str) -> None:
    response = client.post("/api/v2/sponsors", headers=_headers(admin.api_key), json=body)

    assert response.status_code == 400
    assert response.get_json()["rc"] == expected_code


@pytest.mark.usefixtures("remove_custom_sponsors")
@pytest.mark.parametrize(
    ("body", "expected_code"),
    [
        ({}, "NoSponsorFields"),
        ({"name": None}, "InvalidSponsorName"),
        ({"url": 5}, "InvalidSponsorURL"),
        ({"description": {"text": "x"}}, "InvalidSponsorDescription"),
        ({"expire": None}, "InvalidSponsorFields"),
    ],
)
def test_unusable_sponsor_update_is_refused(client: FlaskClient, admin: ApiUser, body: object, expected_code: str) -> None:
    created = client.post(
        "/api/v2/sponsors",
        headers=_headers(admin.api_key),
        json={"name": "Sponsor", "url": "https://example.org"},
    ).get_json()

    response = client.patch("/api/v2/sponsors", headers=_headers(admin.api_key), query_string={"sponsor_id": created["id"]}, json=body)

    assert response.status_code == 400
    assert response.get_json()["rc"] == expected_code
    listed = [sponsor for sponsor in client.get("/api/v2/sponsors").get_json() if sponsor.get("id") == created["id"]]
    assert listed == [created]


@pytest.mark.usefixtures("remove_custom_sponsors")
def test_deleted_custom_sponsor_is_no_longer_listed(client: FlaskClient, admin: ApiUser) -> None:
    created = client.post(
        "/api/v2/sponsors",
        headers=_headers(admin.api_key),
        json={"name": "Short-lived sponsor", "url": "https://example.org:8443/path", "expires": "2999-01-01T02:00:00+02:00"},
    ).get_json()
    assert created["expires"] == "2999-01-01T00:00:00+00:00"
    assert created["id"] in [sponsor.get("id") for sponsor in client.get("/api/v2/sponsors").get_json()]

    response = client.delete("/api/v2/sponsors", headers=_headers(admin.api_key), query_string={"sponsor_id": created["id"]})

    assert response.status_code == 200, response.get_json()
    assert created["id"] not in [sponsor.get("id") for sponsor in client.get("/api/v2/sponsors").get_json()]


@pytest.mark.usefixtures("admin", "remove_custom_sponsors")
@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE"])
def test_only_admins_can_change_custom_sponsors(client: FlaskClient, make_api_user: MakeApiUser, method: str) -> None:
    for api_key, status, return_code in (
        (make_api_user(moderator=True).api_key, 403, "NotAdmin"),
        ("a-key-of-nobody", 401, "InvalidAPIKey"),
    ):
        response = client.open(
            "/api/v2/sponsors",
            method=method,
            headers=_headers(api_key),
            query_string={"sponsor_id": 1},
            json={"name": "Sponsor"},
        )

        assert response.status_code == status
        assert response.get_json()["rc"] == return_code


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
def test_unknown_custom_sponsor_is_not_found(client: FlaskClient, admin: ApiUser, method: str) -> None:
    response = client.open(
        "/api/v2/sponsors",
        method=method,
        headers=_headers(admin.api_key),
        query_string={"sponsor_id": 2_000_000_000},
        json={"name": "Renamed"},
    )

    assert response.status_code == 404
    assert response.get_json()["rc"] == "SponsorNotFound"


def test_sponsor_migration_builds_the_model_table_and_adds_the_default_sponsors_once(pg_dsn: str) -> None:
    import sqlalchemy
    import sqlparse

    from horde.classes.base.custom_sponsors import DEFAULT_CUSTOM_SPONSORS, CustomSponsor

    migration = (Path(__file__).resolve().parents[2] / "sql_statements" / "6.1.5.txt").read_text()
    described = []
    for uses_migration in (True, False):
        schema_name = new_test_schema_name("horde_sponsor_migration")
        create_schema(pg_dsn, schema_name)
        engine = sqlalchemy.create_engine(pg_dsn, isolation_level="AUTOCOMMIT", connect_args={"options": f"-c search_path={schema_name}"})
        try:
            with engine.connect() as connection:
                if not uses_migration:
                    CustomSponsor.__table__.create(connection)
                # The model's table is migrated too: the application creates it when it starts before the file is applied.
                for _ in range(2):
                    for statement in sqlparse.split(migration):
                        connection.execute(sqlalchemy.text(statement))
                rows = connection.execute(sqlalchemy.text("SELECT name, url FROM custom_sponsors ORDER BY id")).all()
                assert [tuple(row) for row in rows] == list(DEFAULT_CUSTOM_SPONSORS)
                columns = sqlalchemy.inspect(connection).get_columns("custom_sponsors")
                described.append([(column["name"], str(column["type"]), column["nullable"]) for column in columns])
        finally:
            engine.dispose()
            drop_schema(pg_dsn, schema_name)
    assert described[0] == described[1]


def test_users_are_read_with_the_same_number_of_queries_for_any_number_of_supporters(
    app: Flask,
    make_api_user: MakeApiUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import event

    from horde.flask import db
    from horde.supporter_tiers import SupportService
    from horde.supporters import get_supporters_view

    def count_view_queries(supporter_count: int) -> int:
        _refresh_stripe(
            monkeypatch,
            [_paying(f"sub_{index}", user=make_api_user(moderator=index % 2 == 0)) for index in range(supporter_count)],
        )
        db.session.remove()
        statements: list[str] = []

        def record(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", record)
        try:
            (stripe_view,) = get_supporters_view(services=[SupportService.STRIPE])
        finally:
            event.remove(db.engine, "before_cursor_execute", record)
        assert len(stripe_view.supporters) == supporter_count
        assert all(row.username is not None for row in stripe_view.supporters)
        return len(statements)

    assert count_view_queries(2) == count_view_queries(9) == 2
