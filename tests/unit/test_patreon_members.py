# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Patreon refresh stores the monthly amount that decides each member's kudos and public credit.

The responses have Patreon's JSON:API format and go through the installed Patreon library. As in the real API, a response
includes only the fields and related resources in the request.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from horde.supporter_tiers import SupporterBenefits, SupporterCredit, SupportService, patreon_benefits

pytest.importorskip("patreon")

TIER_PRICES_CENTS = {"free": 0, "superior": 100, "recognised": 300, "cherished": 1000, "early_bird": 2500, "sponsor": 10000}
"""The listed monthly price of each tier in the stubbed campaign, by tier ID."""


def _member(user_id: int | None, amount_cents: int, cadence: int | None, tier: str | None) -> dict[str, Any]:
    """Create an active member, linked to a Horde user by the note when a user ID is given."""
    return {
        "type": "member",
        "id": f"member-{user_id}-{amount_cents}",
        "attributes": {
            "patron_status": "active_patron",
            "full_name": f"Member {user_id}",
            "email": "member@example.com",
            "currently_entitled_amount_cents": amount_cents,
            "pledge_cadence": cadence,
            "note": json.dumps({"stable_id": f"member#{user_id}"}) if user_id is not None else "",
        },
        "relationships": {"currently_entitled_tiers": {"data": [{"type": "tier", "id": tier}] if tier else []}},
    }


def _requested(resource: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
    """Return the resource with only the attributes in the request's field list."""
    fields = query.get(f"fields[{resource['type']}]", [""])[0].split(",")
    return {**resource, "attributes": {name: value for name, value in resource["attributes"].items() if name in fields}}


def _refresh(monkeypatch: pytest.MonkeyPatch, pages: list[list[dict[str, Any]]]) -> dict[int, dict[str, Any]]:
    """Run one refresh against the given pages of members and return the stored cache by user ID."""
    import patreon.api

    from horde.database import threads

    class StubResponse:
        def __init__(self, url: str) -> None:
            self.query = parse_qs(urlparse(url).query)

        def json(self) -> dict[str, Any]:
            page_index = int(self.query.get("page[cursor]", ["0"])[0])
            body: dict[str, Any] = {"data": [_requested(member, self.query) for member in pages[page_index]]}
            if "currently_entitled_tiers" in self.query.get("include", [""])[0].split(","):
                tiers = [{"type": "tier", "id": key, "attributes": {"amount_cents": price}} for key, price in TIER_PRICES_CENTS.items()]
                body["included"] = [_requested(tier, self.query) for tier in tiers]
            if page_index + 1 < len(pages):
                body["links"] = {"next": f"https://patreon.invalid/members?page%5Bcursor%5D={page_index + 1}"}
            return body

    stored: dict[str, str] = {}
    monkeypatch.setenv("PATREON_CREATOR_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(patreon.api.requests, "get", lambda url, **kwargs: StubResponse(url))
    monkeypatch.setattr(threads.hr, "horde_r_set", stored.__setitem__)
    threads.store_patreon_members()
    return {int(user_id): entry for user_id, entry in json.loads(stored["patreon_cache"]).items()}


@pytest.mark.parametrize(
    ("amount_cents", "cadence", "tier", "monthly_kudos", "credit"),
    [
        pytest.param(1000, 1, "cherished", 150_000, SupporterCredit.PATRON, id="monthly"),
        pytest.param(1000, None, "cherished", 150_000, SupporterCredit.PATRON, id="cadence not reported"),
        pytest.param(700, 1, "recognised", 70_000, SupporterCredit.PATRON, id="monthly above the tier price"),
        pytest.param(10638, 12, "cherished", 150_000, SupporterCredit.PATRON, id="yearly 10 tier"),
        pytest.param(1020, 12, "superior", 10_000, SupporterCredit.NONE, id="yearly 1 tier near the 10 tier price"),
        pytest.param(1326, 12, "superior", 10_000, SupporterCredit.NONE, id="yearly 1 tier between tier prices"),
        pytest.param(3332, 12, "recognised", 30_000, SupporterCredit.PATRON, id="yearly 3 tier"),
        pytest.param(26100, 12, "early_bird", 900_000, SupporterCredit.PATRON, id="yearly 25 tier"),
        pytest.param(107755, 12, "sponsor", 1_500_000, SupporterCredit.SPONSOR, id="yearly sponsor"),
    ],
)
def test_member_gets_the_benefits_of_their_tier(
    monkeypatch: pytest.MonkeyPatch,
    amount_cents: int,
    cadence: int | None,
    tier: str,
    monthly_kudos: int,
    credit: SupporterCredit,
) -> None:
    cached = _refresh(monkeypatch, [[_member(5, amount_cents, cadence, tier)]])

    benefits = patreon_benefits(cached[5]["entitlement_amount"])
    assert (benefits.monthly_kudos, benefits.credit) == (monthly_kudos, credit)


def test_every_page_is_read_and_unlinked_members_are_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    cached = _refresh(
        monkeypatch,
        [
            [_member(5, 1000, 1, "cherished"), _member(None, 107755, 12, "sponsor")],
            [_member(6, 1020, 12, "superior")],
        ],
    )

    assert {user_id: entry["entitlement_amount"] for user_id, entry in cached.items()} == {5: 10, 6: 1}


@pytest.mark.parametrize("tier", [None, "free"])
def test_yearly_member_without_a_paid_tier_stays_in_the_cache_without_benefits(
    monkeypatch: pytest.MonkeyPatch,
    tier: str | None,
) -> None:
    """The yearly price does not show the tier, so it must not be read as a monthly amount or divided by the months."""
    cached = _refresh(monkeypatch, [[_member(5, 10638, 12, tier), _member(6, 500, 1, tier), _member(7, 10638, 12, "cherished")]])

    assert {user_id: entry["entitlement_amount"] for user_id, entry in cached.items()} == {5: 0, 6: 5, 7: 10}
    assert patreon_benefits(cached[5]["entitlement_amount"]) == SupporterBenefits(
        monthly_kudos=0,
        credit=SupporterCredit.NONE,
        is_known_tier=False,
    )


@pytest.fixture
def logged_problems(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Collect the warnings logged by the refresh."""
    from horde.database import threads

    warnings: list[str] = []
    monkeypatch.setattr(threads.logger, "warning", warnings.append)
    # The refresh compares its problems with the previous refresh in the process, which another test may have run.
    monkeypatch.setattr(threads, "_previous_supporter_problems", {})
    return warnings


@pytest.mark.parametrize(
    "bad_attributes",
    [
        pytest.param({"note": "a generous person"}, id="plain text note"),
        pytest.param({"note": '"5"'}, id="note is not an object"),
        pytest.param({"note": '{"stable_id": "somebody"}'}, id="user ID is not a number"),
        pytest.param({"note": '{"stable_id": "name#"}'}, id="user ID without a number"),
        pytest.param({"currently_entitled_amount_cents": None}, id="no amount"),
        pytest.param({"pledge_cadence": "yearly"}, id="billing period is not a number"),
    ],
)
def test_unreadable_member_does_not_affect_the_other_members(
    monkeypatch: pytest.MonkeyPatch,
    logged_problems: list[str],
    bad_attributes: dict[str, Any],
) -> None:
    unreadable_member = _member(6, 1000, 1, "cherished")
    unreadable_member["attributes"].update(bad_attributes)

    cached = _refresh(monkeypatch, [[_member(5, 1000, 1, "cherished"), unreadable_member, _member(7, 300, 1, "recognised")]])

    assert set(cached) == {5, 7}
    assert len(logged_problems) == 1
    assert "unreadable ['member-6-1000']" in logged_problems[0]
    assert "member@example.com" not in logged_problems[0]
    assert "Member 6" not in logged_problems[0]


@pytest.mark.parametrize("stable_id", ["5", 5, "name#5", "name#with#hashes#5"])
def test_user_id_is_read_from_each_written_form(monkeypatch: pytest.MonkeyPatch, stable_id: str | int) -> None:
    member = _member(5, 1000, 1, "cherished")
    member["attributes"]["note"] = json.dumps({"stable_id": stable_id})

    assert set(_refresh(monkeypatch, [[member]])) == {5}


def test_unlinked_members_and_unknown_amounts_are_logged(monkeypatch: pytest.MonkeyPatch, logged_problems: list[str]) -> None:
    unlinked_note = _member(8, 300, 1, "recognised")
    unlinked_note["attributes"]["note"] = '{"alias": "Somebody"}'

    cached = _refresh(monkeypatch, [[_member(None, 1000, 1, "cherished"), unlinked_note, _member(9, 1500, 1, None)]])

    assert set(cached) == {9}
    assert logged_problems == [
        "Patreon supporters who may not get their benefits: unlinked ['member-8-300', 'member-None-1000'], unknown tier ['member-9-1500']",
    ]


def test_yearly_member_without_a_paid_tier_is_logged(monkeypatch: pytest.MonkeyPatch, logged_problems: list[str]) -> None:
    cached = _refresh(monkeypatch, [[_member(5, 10638, 12, None), _member(6, 6000, 12, "free"), _member(7, 10638, 12, "cherished")]])

    assert set(cached) == {5, 6, 7}
    assert logged_problems == [
        "Patreon supporters who may not get their benefits: unknown tier ['member-5-10638', 'member-6-6000']",
    ]


def test_problems_are_logged_as_a_warning_only_when_they_change(
    monkeypatch: pytest.MonkeyPatch,
    logged_problems: list[str],
) -> None:
    from horde.database import threads

    debug_messages: list[str] = []
    monkeypatch.setattr(threads.logger, "debug", debug_messages.append)
    unlinked_member = _member(None, 1000, 1, "cherished")
    unknown_amount_member = _member(9, 1500, 1, None)
    first_warning = "Patreon supporters who may not get their benefits: unlinked ['member-None-1000']"
    second_warning = first_warning + ", unknown tier ['member-9-1500']"

    _refresh(monkeypatch, [[unlinked_member]])
    assert logged_problems == [first_warning]

    _refresh(monkeypatch, [[unlinked_member]])
    assert logged_problems == [first_warning]
    assert debug_messages == [first_warning]

    _refresh(monkeypatch, [[unlinked_member, unknown_amount_member]])
    assert logged_problems == [first_warning, second_warning]

    _refresh(monkeypatch, [[_member(5, 1000, 1, "cherished")]])
    _refresh(monkeypatch, [[unlinked_member]])
    assert logged_problems == [first_warning, second_warning, first_warning]


def test_problems_of_one_service_do_not_hide_the_same_problems_of_another(logged_problems: list[str]) -> None:
    from horde.database.threads import SupporterRefreshProblems

    SupporterRefreshProblems(unlinked=["a"]).log(SupportService.PATREON)
    SupporterRefreshProblems(unlinked=["a"]).log(SupportService.STRIPE)
    SupporterRefreshProblems(unlinked=["a"]).log(SupportService.STRIPE)

    assert logged_problems == [
        "Patreon supporters who may not get their benefits: unlinked ['a']",
        "Stripe supporters who may not get their benefits: unlinked ['a']",
    ]


def test_refresh_without_problems_does_not_log_a_warning(monkeypatch: pytest.MonkeyPatch, logged_problems: list[str]) -> None:
    former_member = _member(None, 0, None, None)
    former_member["attributes"]["patron_status"] = "former_patron"

    _refresh(monkeypatch, [[_member(5, 1000, 1, "cherished"), former_member]])

    assert logged_problems == []
