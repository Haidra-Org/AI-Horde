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
    stored = _refresh_stored(monkeypatch, pages)
    return {int(user_id): entry for user_id, entry in json.loads(stored["patreon_cache"]).items()}


def _refresh_stored(
    monkeypatch: pytest.MonkeyPatch,
    pages: list[list[dict[str, Any]]],
    stored: dict[str, str] | None = None,
) -> dict[str, str]:
    """Run one refresh against the given pages of members and return every stored value by Redis key.

    Args:
        monkeypatch: The patcher of the test.
        pages: The members served by the stubbed API, one list for each page.
        stored: The values stored by earlier refreshes, which this refresh adds to. A new store is used by default.
    """
    import patreon.api

    from horde.database import threads

    class StubResponse:
        def __init__(self, url: str) -> None:
            self.query = parse_qs(urlparse(url).query)

        def json(self) -> dict[str, Any]:
            page_index = int(self.query.get("page[cursor]", ["0"])[0])
            body: dict[str, Any] = {"data": [_requested(member, self.query) for member in pages[page_index]]}
            if "currently_entitled_tiers" in self.query.get("include", [""])[0].split(","):
                tiers = [
                    {"type": "tier", "id": key, "attributes": {"amount_cents": price, "title": f"Tier {key}"}}
                    for key, price in TIER_PRICES_CENTS.items()
                ]
                body["included"] = [_requested(tier, self.query) for tier in tiers]
            if page_index + 1 < len(pages):
                body["links"] = {"next": f"https://patreon.invalid/members?page%5Bcursor%5D={page_index + 1}"}
            return body

    stored = {} if stored is None else stored
    monkeypatch.setenv("PATREON_CREATOR_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(patreon.api.requests, "get", lambda url, **kwargs: StubResponse(url))
    monkeypatch.setattr(threads.hr, "horde_r_set", stored.__setitem__)
    monkeypatch.setattr(threads.hr, "horde_r_get", stored.get)
    threads.store_patreon_members()
    return stored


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


@pytest.mark.parametrize("unusable_alias", [None, "", 1234, ["Listed", "Twice"]])
def test_member_of_a_credited_tier_with_an_unusable_alias_keeps_the_benefits_and_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    logged_problems: list[str],
    unusable_alias: Any,
) -> None:
    """Only the public credit needs the alias. The alias of a tier without a credit is never published."""
    credited = _member(5, 1000, 1, "cherished")
    credited["attributes"]["note"] = json.dumps({"stable_id": 5, "alias": unusable_alias})
    uncredited = _member(6, 100, 1, "superior")
    uncredited["attributes"]["note"] = json.dumps({"stable_id": 6, "alias": unusable_alias})

    stored = _refresh_stored(monkeypatch, [[credited, uncredited, _member(7, 1000, 1, "cherished")]])

    cached = {int(user_id): entry for user_id, entry in json.loads(stored["patreon_cache"]).items()}
    assert {user_id: patreon_benefits(entry["entitlement_amount"]).monthly_kudos for user_id, entry in cached.items()} == {
        5: 150_000,
        6: 10_000,
        7: 150_000,
    }
    assert {member_id: entry["problems"] for member_id, entry in _report_entries(stored).items()} == {
        "member-5-1000": ["no_alias"],
        "member-6-100": [],
        "member-7-1000": [],
    }
    assert logged_problems == ["Patreon supporters who may not get their benefits: credited tier without an alias ['member-5-1000']"]


@pytest.mark.parametrize("unusable_alias", [None, 1234, ["Listed", "Twice"]])
def test_view_lists_every_member_when_one_alias_is_unusable(monkeypatch: pytest.MonkeyPatch, unusable_alias: Any) -> None:
    """One member's note must not hide the other members from the admins."""
    from horde import supporters
    from horde.patreon import patrons
    from horde.stripe_subs import stripe_subs
    from horde.supporter_report import SupporterProblem

    unusable = _member(5, 1000, 1, "cherished")
    unusable["attributes"]["note"] = json.dumps({"stable_id": 5, "alias": unusable_alias})
    stored = _refresh_stored(monkeypatch, [[unusable, _member(7, 1000, 1, "cherished")]])
    monkeypatch.setattr(patrons, "patrons", {int(user_id): entry for user_id, entry in json.loads(stored["patreon_cache"]).items()})
    monkeypatch.setattr(stripe_subs, "patrons", {})
    # The users are read from the database, which a unit test does not have.
    monkeypatch.setattr(supporters, "_load_linked_users", lambda reports: {})

    (patreon_view,) = supporters.get_supporters_view(services=[SupportService.PATREON])

    assert [(row.user_id, row.credit, row.public_name, SupporterProblem.NO_ALIAS in row.problems) for row in patreon_view.supporters] == [
        (5, SupporterCredit.PATRON, None, True),
        (7, SupporterCredit.PATRON, "Member 7", False),
    ]
    assert supporters.get_supporter_credits().patron_names == ["Member 7"]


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
    from horde.supporter_report import SupporterProblem

    for service in [SupportService.PATREON, SupportService.STRIPE, SupportService.STRIPE]:
        problems = SupporterRefreshProblems()
        problems.add(SupporterProblem.UNLINKED, "a")
        problems.log(service)

    assert logged_problems == [
        "Patreon supporters who may not get their benefits: unlinked ['a']",
        "Stripe supporters who may not get their benefits: unlinked ['a']",
    ]


def test_refresh_without_problems_does_not_log_a_warning(monkeypatch: pytest.MonkeyPatch, logged_problems: list[str]) -> None:
    former_member = _member(None, 0, None, None)
    former_member["attributes"]["patron_status"] = "former_patron"

    _refresh(monkeypatch, [[_member(5, 1000, 1, "cherished"), former_member]])

    assert logged_problems == []


def _report_entries(stored: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Return the entries of the stored Patreon report by member ID."""
    return {entry["source_id"]: entry for entry in json.loads(stored["patreon_report"])["entries"]}


def test_report_lists_every_active_member_with_what_patreon_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cache holds only linked members. The report also holds the unlinked and unreadable ones."""
    former_member = _member(4, 1000, 1, "cherished")
    former_member["attributes"]["patron_status"] = "former_patron"
    unreadable_member = _member(7, 300, 1, "recognised")
    unreadable_member["attributes"]["note"] = "a generous person"

    stored = _refresh_stored(
        monkeypatch,
        [[_member(5, 10638, 12, "cherished"), _member(None, 300, 1, "recognised"), former_member], [unreadable_member]],
    )

    assert set(json.loads(stored["patreon_cache"])) == {"5"}
    assert _report_entries(stored) == {
        "member-5-10638": {
            "source_id": "member-5-10638",
            "name": "Member 5",
            "email": "member@example.com",
            "user_id": 5,
            "linked_by": "note",
            "tier": "Tier cherished",
            "months_between_charges": 12,
            "reported_amount": 106.38,
            "monthly_amount": 10,
            "in_effect": True,
            "problems": [],
        },
        "member-None-300": {
            "source_id": "member-None-300",
            "name": "Member None",
            "email": "member@example.com",
            "user_id": None,
            "linked_by": None,
            "tier": "Tier recognised",
            "months_between_charges": 1,
            "reported_amount": 3,
            "monthly_amount": 3,
            "in_effect": False,
            "problems": ["unlinked"],
        },
        "member-7-300": {
            "source_id": "member-7-300",
            "name": "Member 7",
            "email": "member@example.com",
            "user_id": None,
            "linked_by": None,
            "tier": "Tier recognised",
            "months_between_charges": 1,
            "reported_amount": 3,
            "monthly_amount": 3,
            "in_effect": False,
            "problems": ["unreadable"],
        },
    }


def test_report_labels_only_the_members_with_a_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    without_amount = _member(8, 1000, 1, "cherished")
    without_amount["attributes"]["currently_entitled_amount_cents"] = None

    stored = _refresh_stored(
        monkeypatch,
        [[_member(5, 1000, 1, "cherished"), _member(None, 1000, 1, "cherished"), _member(9, 1500, 1, None), without_amount]],
    )

    assert {member_id: entry["problems"] for member_id, entry in _report_entries(stored).items()} == {
        "member-5-1000": [],
        "member-None-1000": ["unlinked"],
        "member-9-1500": ["unknown_tier"],
        "member-8-1000": ["unreadable"],
    }
    assert _report_entries(stored)["member-8-1000"]["reported_amount"] is None


def test_report_shows_both_memberships_of_one_user_and_which_one_is_in_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cache keeps the last membership read for a user, so the report marks the same one as in effect."""
    stored = _refresh_stored(
        monkeypatch,
        [[_member(5, 300, 1, "recognised"), _member(6, 1000, 1, "cherished")], [_member(5, 1000, 1, "cherished")]],
    )

    assert json.loads(stored["patreon_cache"])["5"]["entitlement_amount"] == 10
    assert {member_id: (entry["problems"], entry["in_effect"]) for member_id, entry in _report_entries(stored).items()} == {
        "member-5-300": (["duplicate"], False),
        "member-6-1000": ([], True),
        "member-5-1000": (["duplicate"], True),
    }


def test_duplicate_memberships_do_not_change_the_log_warning(monkeypatch: pytest.MonkeyPatch, logged_problems: list[str]) -> None:
    _refresh_stored(monkeypatch, [[_member(5, 300, 1, "recognised"), _member(5, 1000, 1, "cherished")]])

    assert logged_problems == []


def test_problems_of_a_supporter_are_listed_in_one_order_whatever_the_order_found() -> None:
    from horde.database.threads import SupporterRefreshProblems
    from horde.supporter_report import SupporterProblem

    problems = SupporterRefreshProblems()
    problems.add(SupporterProblem.NO_ALIAS, "b")
    problems.add(SupporterProblem.UNKNOWN_TIER, "a")
    problems.add(SupporterProblem.UNKNOWN_TIER, "b")
    problems.add(SupporterProblem.UNLINKED, "a")

    assert problems.of_supporter("a") == (SupporterProblem.UNLINKED, SupporterProblem.UNKNOWN_TIER)
    assert problems.of_supporter("b") == (SupporterProblem.UNKNOWN_TIER, SupporterProblem.NO_ALIAS)
    assert problems.of_supporter("c") == ()


def test_unlinked_member_without_a_readable_amount_is_reported_as_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The report checks billing data even when the cache skips a member without a note."""
    without_amount = _member(None, 1000, 1, "cherished")
    without_amount["attributes"]["currently_entitled_amount_cents"] = None

    stored = _refresh_stored(monkeypatch, [[without_amount, _member(None, 300, 1, "recognised")]])

    assert {member_id: entry["problems"] for member_id, entry in _report_entries(stored).items()} == {
        "member-None-1000": ["unlinked", "unreadable"],
        "member-None-300": ["unlinked"],
    }


@pytest.mark.parametrize(
    "failing_step",
    [
        pytest.param("build", id="the report cannot be built"),
        pytest.param("save", id="the report cannot be saved"),
    ],
)
def test_failing_report_does_not_stop_or_change_the_cache_write(monkeypatch: pytest.MonkeyPatch, failing_step: str) -> None:
    from horde.database import threads

    pages = [[_member(5, 1000, 1, "cherished"), _member(None, 300, 1, "recognised"), _member(5, 300, 1, "recognised")]]
    expected_cache = _refresh_stored(monkeypatch, pages)["patreon_cache"]

    stored: dict[str, str] = {}

    def failing_set(key: str, value: str) -> None:
        if key == "patreon_report":
            raise ConnectionError("member@example.com")
        stored[key] = value

    def failing_entries(**kwargs: Any) -> list[Any]:
        raise RuntimeError("member@example.com")

    if failing_step == "build":
        monkeypatch.setattr(threads, "_patreon_report_entries", failing_entries)
    _refresh_stored(monkeypatch, pages, stored)
    if failing_step == "save":
        # _refresh_stored installs its own store, so the failing one is installed for a second refresh.
        stored.clear()
        monkeypatch.setattr(threads.hr, "horde_r_set", failing_set)
        threads.store_patreon_members()

    assert stored["patreon_cache"] == expected_cache
    assert "patreon_report" not in stored
    failure = json.loads(stored["patreon_report_failure"])
    assert failure["error_class"] == ("RuntimeError" if failing_step == "build" else "ConnectionError")
    assert "member@example.com" not in stored["patreon_report_failure"]


def test_failed_refresh_keeps_the_report_and_records_the_error_class(monkeypatch: pytest.MonkeyPatch) -> None:
    """An error message can contain personal data, so only the class of the error is recorded."""
    import patreon.api

    from horde.database import threads
    from horde.supporter_report import load_supporter_report
    from horde.utils import naive_utcnow

    stored = _refresh_stored(monkeypatch, [[_member(5, 1000, 1, "cherished")]])
    saved_report = stored["patreon_report"]
    assert "patreon_report_failure" not in stored
    assert load_supporter_report(SupportService.PATREON).is_stale_at(naive_utcnow()) is False

    def unreachable(url: str, **kwargs: Any) -> None:
        raise ConnectionError("Could not read the page of member@example.com")

    monkeypatch.setattr(patreon.api.requests, "get", unreachable)
    with pytest.raises(ConnectionError):
        threads.store_patreon_members()

    assert stored["patreon_report"] == saved_report
    assert json.loads(stored["patreon_report_failure"])["error_class"] == "ConnectionError"
    assert "member@example.com" not in stored["patreon_report_failure"]
    report = load_supporter_report(SupportService.PATREON)
    assert [entry.source_id for entry in report.entries] == ["member-5-1000"]
    assert report.is_stale_at(naive_utcnow()) is True
    assert report.last_failure is not None and report.last_failure.error_class == "ConnectionError"


def test_error_response_from_patreon_keeps_the_report_and_is_recorded_as_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import patreon.api

    from horde.database import threads

    class ErrorResponse:
        def json(self) -> dict[str, Any]:
            return {"errors": [{"status": "401"}]}

    stored = _refresh_stored(monkeypatch, [[_member(5, 1000, 1, "cherished")]])
    saved = dict(stored)

    monkeypatch.setattr(patreon.api.requests, "get", lambda url, **kwargs: ErrorResponse())
    monkeypatch.setattr(threads.logger, "error", lambda message: None)
    threads.store_patreon_members()

    assert stored["patreon_cache"] == saved["patreon_cache"]
    assert stored["patreon_report"] == saved["patreon_report"]
    assert json.loads(stored["patreon_report_failure"])["error_class"] == "UnexpectedResponse"


def test_refresh_after_a_failure_is_not_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    import patreon.api

    from horde.database import threads
    from horde.supporter_report import load_supporter_report
    from horde.utils import naive_utcnow

    stored: dict[str, str] = {}
    monkeypatch.setenv("PATREON_CREATOR_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(threads.hr, "horde_r_set", stored.__setitem__)
    monkeypatch.setattr(threads.hr, "horde_r_get", stored.get)

    def unreachable(url: str, **kwargs: Any) -> None:
        raise ConnectionError

    monkeypatch.setattr(patreon.api.requests, "get", unreachable)
    with pytest.raises(ConnectionError):
        threads.store_patreon_members()
    never_refreshed = load_supporter_report(SupportService.PATREON)
    assert (never_refreshed.refreshed_at, never_refreshed.entries, never_refreshed.is_stale_at(naive_utcnow())) == (None, (), True)

    _refresh_stored(monkeypatch, [[_member(5, 1000, 1, "cherished")]], stored)

    report = load_supporter_report(SupportService.PATREON)
    assert report.is_stale_at(naive_utcnow()) is False
    assert report.last_failure is not None


def test_report_that_was_never_saved_or_cannot_be_read_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    from horde import supporter_report
    from horde.supporter_report import load_supporter_report
    from horde.utils import naive_utcnow

    stored: dict[str, str] = {}
    monkeypatch.setattr(supporter_report.hr, "horde_r_get", stored.get)
    monkeypatch.setattr(supporter_report.logger, "error", lambda message: None)

    never_saved = load_supporter_report(SupportService.STRIPE)
    assert (never_saved.refreshed_at, never_saved.entries, never_saved.last_failure) == (None, (), None)
    assert never_saved.is_stale_at(naive_utcnow()) is False

    stored["stripe_report"] = '{"entries": [{"name": "A report entry without an ID"}]}'
    unreadable = load_supporter_report(SupportService.STRIPE)
    assert (unreadable.refreshed_at, unreadable.entries) == (None, ())
    assert unreadable.is_stale_at(naive_utcnow()) is True


@pytest.mark.parametrize(
    ("service", "age_in_minutes", "is_stale"),
    [
        pytest.param(SupportService.PATREON, 61, False, id="one Patreon interval old"),
        pytest.param(SupportService.PATREON, 121, True, id="more than two Patreon intervals old"),
        pytest.param(SupportService.STRIPE, 59, False, id="less than two Stripe intervals old"),
        pytest.param(SupportService.STRIPE, 61, True, id="more than two Stripe intervals old"),
    ],
)
def test_report_of_a_refresh_that_stopped_running_is_stale(
    monkeypatch: pytest.MonkeyPatch,
    service: SupportService,
    age_in_minutes: int,
    is_stale: bool,
) -> None:
    """The report must expire even if a stopped job never records a failure."""
    from datetime import timedelta

    from horde import supporter_report
    from horde.supporter_report import load_supporter_report, save_supporter_report
    from horde.utils import naive_utcnow

    stored: dict[str, str] = {}
    monkeypatch.setattr(supporter_report.hr, "horde_r_set", stored.__setitem__)
    monkeypatch.setattr(supporter_report.hr, "horde_r_get", stored.get)
    save_supporter_report(service=service, build_entries=list)

    report = load_supporter_report(service)

    assert report.last_failure is None
    assert report.is_stale_at(naive_utcnow() + timedelta(minutes=age_in_minutes)) is is_stale


def test_refresh_does_not_log_a_name_or_an_email_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep names and email addresses out of logs even when a membership record is unreadable."""
    from horde.database import threads
    from horde.logger import logger

    unreadable_member = _member(7, 300, 1, "recognised")
    unreadable_member["attributes"]["note"] = "a generous person"
    pages = [[_member(5, 1000, 1, "cherished"), _member(None, 300, 1, "recognised"), unreadable_member, _member(5, 100, 1, "superior")]]
    monkeypatch.setattr(threads, "_previous_supporter_problems", {})
    messages: list[str] = []
    handler_id = logger.add(lambda message: messages.append(message.record["message"]), level="TRACE")
    try:
        stored = _refresh_stored(monkeypatch, pages)
        monkeypatch.setattr(threads, "_patreon_report_entries", lambda **kwargs: 1 / 0)
        _refresh_stored(monkeypatch, pages)
    finally:
        logger.remove(handler_id)

    assert "member@example.com" in stored["patreon_report"]
    assert any("supporter report could not be saved: ZeroDivisionError" in message for message in messages)
    assert not any("member@example.com" in message or "Member " in message for message in messages)


@pytest.mark.parametrize(
    ("amount_cents", "cadence", "tier", "alias"),
    [
        pytest.param(100, 1, "superior", None, id="tier without a credit"),
        pytest.param(1000, 1, "cherished", None, id="patron credited by name"),
        pytest.param(1000, 1, "cherished", "Public Alias", id="patron credited by alias"),
        pytest.param(107755, 12, "sponsor", "Sponsor Alias", id="yearly sponsor"),
        pytest.param(1500, 1, None, None, id="amount that is not a tier"),
    ],
)
def test_view_shows_the_grant_of_the_award_and_the_credit_of_the_sponsors_page(
    monkeypatch: pytest.MonkeyPatch,
    amount_cents: int,
    cadence: int,
    tier: str | None,
    alias: str | None,
) -> None:
    """Compare the reported grant and public name with the award calculation and sponsors page."""
    from horde import supporters
    from horde.patreon import patrons
    from horde.stripe_subs import stripe_subs

    member = _member(5, amount_cents, cadence, tier)
    if alias is not None:
        member["attributes"]["note"] = json.dumps({"stable_id": 5, "alias": alias})
    stored = _refresh_stored(monkeypatch, [[member, _member(None, 10000, 1, "sponsor")]])
    monkeypatch.setattr(patrons, "patrons", {int(user_id): entry for user_id, entry in json.loads(stored["patreon_cache"]).items()})
    monkeypatch.setattr(stripe_subs, "patrons", {})
    # The users are read from the database, which a unit test does not have. A row without a user still shows the grant
    # and the credit of its membership.
    monkeypatch.setattr(supporters, "_load_linked_users", lambda reports: {})

    (patreon_view,) = supporters.get_supporters_view(services=[SupportService.PATREON])
    linked_row, unlinked_row = patreon_view.supporters

    assert linked_row.monthly_grant == patrons.get_monthly_kudos(5)
    supporter_credits = supporters.get_supporter_credits()
    listed_names = {
        SupporterCredit.NONE: [],
        SupporterCredit.PATRON: supporter_credits.patron_names,
        SupporterCredit.SPONSOR: [sponsor["name"] for sponsor in supporter_credits.sponsors],
    }
    assert listed_names[linked_row.credit] == ([linked_row.public_name] if linked_row.public_name is not None else [])
    assert len(supporter_credits.patron_names) + len(supporter_credits.sponsors) == (linked_row.credit is not SupporterCredit.NONE)
    assert (unlinked_row.monthly_grant, unlinked_row.credit, unlinked_row.public_name) == (0, SupporterCredit.NONE, None)


@pytest.mark.parametrize(
    ("total_monthly_grant", "last_received", "now", "grants_due"),
    [
        pytest.param(0, None, "2030-06-15", 0, id="grant of zero without a date"),
        pytest.param(0, "2030-01-15", "2030-06-15", 0, id="grant of zero long overdue"),
        pytest.param(1000, None, "2030-06-15", 1, id="first grant"),
        pytest.param(1000, "2030-06-01", "2030-06-15", 0, id="within the month"),
        pytest.param(1000, "2030-05-15", "2030-06-15", 0, id="exactly one month"),
        pytest.param(1000, "2030-05-14", "2030-06-15", 1, id="one month passed"),
        pytest.param(1000, "2030-03-14", "2030-06-15", 3, id="three months passed"),
        pytest.param(1000, "2030-01-31", "2030-03-30", 2, id="date moved to the end of a shorter month"),
    ],
)
def test_grants_due_are_counted_one_month_at_a_time(
    total_monthly_grant: int,
    last_received: str | None,
    now: str,
    grants_due: int,
) -> None:
    """Advance one month per grant to preserve the effect of shorter months."""
    from datetime import datetime

    from horde.supporters import count_monthly_grants_due

    assert (
        count_monthly_grants_due(
            total_monthly_grant=total_monthly_grant,
            last_received=datetime.fromisoformat(last_received) if last_received else None,
            now=datetime.fromisoformat(now),
        )
        == grants_due
    )
