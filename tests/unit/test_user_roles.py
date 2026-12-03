# SPDX-FileCopyrightText: 2026 Tazlin <tazlin.on.github@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the user role reads and for ``User.is_trustworthy``.

The seven role hybrid_property getters (``trusted``/``flagged``/``moderator``/
``customizer``/``vpn``/``service``/``education``) read ``self.roles`` through
``has_role``, so reading every role costs one query. A query per role adds
5–15 ms to a request under load through 6–7 round trips.

``User.is_trustworthy`` combines the stored trusted role with the financial
supporter caches, which are not stored on the user.
"""

from __future__ import annotations

import importlib
import json

import pytest

from horde.classes.base.user import User
from horde.enums import UserRoleTypes
from tests.fixture_types import MakeUser, MakeUserRole, SetSupporterCaches

pytestmark = pytest.mark.unit


@pytest.fixture
def user_with_roles(make_user, make_user_role, db_session):
    """Yield a user with TRUSTED + MODERATOR set true, FLAGGED set false."""
    user = make_user()
    make_user_role(user, UserRoleTypes.TRUSTED, value=True)
    make_user_role(user, UserRoleTypes.MODERATOR, value=True)
    make_user_role(user, UserRoleTypes.FLAGGED, value=False)
    db_session.flush()
    return user


class TestRoleTruthiness:
    def test_role_set_true_is_true(self, user_with_roles):
        assert user_with_roles.trusted is True
        assert user_with_roles.moderator is True

    def test_role_explicitly_false_is_false(self, user_with_roles):
        assert user_with_roles.flagged is False

    def test_role_absent_is_false(self, user_with_roles):
        # No CUSTOMIZER / VPN / SERVICE / EDUCATION rows exist for this user.
        assert user_with_roles.customizer is False
        assert user_with_roles.vpn is False
        assert user_with_roles.service is False
        assert user_with_roles.education is False

    def test_user_without_any_roles(self, make_user):
        user = make_user()
        assert user.trusted is False
        assert user.flagged is False
        assert user.moderator is False


def test_trusted_hybrid_filters_to_true_roles(make_user, make_user_role, db_session):
    trusted_user = make_user()
    explicitly_untrusted_user = make_user()
    user_without_role = make_user()
    make_user_role(trusted_user, UserRoleTypes.TRUSTED, value=True)
    make_user_role(explicitly_untrusted_user, UserRoleTypes.TRUSTED, value=False)

    candidate_ids = [trusted_user.id, explicitly_untrusted_user.id, user_without_role.id]
    matched_ids = {user_id for (user_id,) in db_session.query(User.id).filter(User.id.in_(candidate_ids), User.trusted.is_(True)).all()}

    assert matched_ids == {trusted_user.id}


class TestRoleAccessQueryCount:
    """Lock in the single-SELECT behaviour for the roles relationship.

    Reading all seven role properties on a user with a freshly-expired ORM
    cache should issue at most ONE SELECT against ``user_roles`. The
    ``self.roles`` collection load. Anything more means a regression to the
    per-role query pattern.
    """

    def test_all_seven_role_props_issue_one_user_roles_select(
        self,
        user_with_roles,
        db_session,
        assert_query_count,
    ):
        # Force the roles relationship to be re-fetched from the DB on next
        # access by expiring the user. Without this, the session may already
        # have the roles cached from the fixture's flush.
        db_session.expire(user_with_roles)

        with assert_query_count() as queries:
            _ = user_with_roles.trusted
            _ = user_with_roles.flagged
            _ = user_with_roles.moderator
            _ = user_with_roles.customizer
            _ = user_with_roles.vpn
            _ = user_with_roles.service
            _ = user_with_roles.education

        # Exactly one SELECT against user_roles is allowed (the relationship
        # collection load on first access). Counting *any* SELECT against the
        # user_roles table guards against the regression more reliably than
        # counting all SELECTs (which may include unrelated identity-map loads
        # for the User row itself).
        user_roles_selects = [s for s in queries.of_kind("SELECT") if "user_roles" in s.lower()]
        assert len(user_roles_selects) <= 1, (
            f"Expected ≤1 SELECT against user_roles for 7 role property reads; "
            f"got {len(user_roles_selects)}:\n" + "\n---\n".join(user_roles_selects)
        )

    def test_role_props_use_cached_collection_on_repeat_access(
        self,
        user_with_roles,
        assert_query_count,
    ):
        # Prime the roles cache.
        _ = user_with_roles.trusted

        # Subsequent reads against the warm cache should hit zero queries.
        with assert_query_count() as queries:
            for _ in range(5):
                _ = user_with_roles.trusted
                _ = user_with_roles.moderator
                _ = user_with_roles.flagged

        user_roles_selects = [s for s in queries.of_kind("SELECT") if "user_roles" in s.lower()]
        assert user_roles_selects == [], f"Cached role reads should not re-query user_roles; got {len(user_roles_selects)} queries"


class TestHasRoleHelper:
    """Direct tests on the consolidated ``has_role`` helper."""

    def test_returns_false_when_no_roles_loaded(self, make_user):
        user = make_user()
        assert user.has_role(UserRoleTypes.TRUSTED) is False

    def test_returns_value_when_role_present(self, user_with_roles):
        assert user_with_roles.has_role(UserRoleTypes.TRUSTED) is True
        assert user_with_roles.has_role(UserRoleTypes.FLAGGED) is False

    def test_returns_false_when_role_absent(self, user_with_roles):
        assert user_with_roles.has_role(UserRoleTypes.SERVICE) is False


def test_roles_are_stored_under_their_uppercase_names() -> None:
    """The ``userroletypes`` database type has the uppercase member names as labels, whatever the members' values are.

    A member's value is the role's lowercase name in the API. The column must keep storing the member name, because
    existing rows hold it.
    """
    from horde.classes.base.user import UserRole

    assert UserRole.__table__.c.user_role.type.enums == [role.name for role in UserRoleTypes]
    assert all(role.name == role.value.upper() for role in UserRoleTypes)


class TestIsTrustworthy:
    """``User.is_trustworthy`` is true for a trusted user or a current financial supporter.

    A financial supporter gets the allowances without the trusted role, and only while the supporter caches list them.
    """

    def test_a_trusted_user_is_trustworthy(
        self,
        make_user: MakeUser,
        make_user_role: MakeUserRole,
        set_supporter_caches: SetSupporterCaches,
    ) -> None:
        user = make_user()
        make_user_role(user, UserRoleTypes.TRUSTED, value=True)
        set_supporter_caches()

        assert user.is_supporter() is False
        assert user.is_trustworthy() is True

    @pytest.mark.parametrize("service", ["patreon", "stripe"])
    def test_a_financial_supporter_is_trustworthy_without_the_trusted_role(
        self,
        make_user: MakeUser,
        set_supporter_caches: SetSupporterCaches,
        service: str,
    ) -> None:
        user = make_user()
        if service == "patreon":
            set_supporter_caches(patreon_ids=(user.id,))
        else:
            set_supporter_caches(stripe_ids=(user.id,))

        assert user.is_supporter() is True
        assert user.is_trustworthy() is True
        assert user.trusted is False

    def test_a_user_who_is_neither_trusted_nor_a_financial_supporter_is_not_trustworthy(
        self,
        make_user: MakeUser,
        set_supporter_caches: SetSupporterCaches,
    ) -> None:
        user = make_user()
        other_user = make_user()
        set_supporter_caches(patreon_ids=(other_user.id,), stripe_ids=(other_user.id,))

        assert user.is_supporter() is False
        assert user.is_trustworthy() is False

    def test_a_financial_supporter_whose_support_stops_is_no_longer_trustworthy(
        self,
        make_user: MakeUser,
        set_supporter_caches: SetSupporterCaches,
    ) -> None:
        """A cache refresh that no longer lists the user ends the allowances, and leaves no trusted role behind."""
        user = make_user()
        set_supporter_caches(patreon_ids=(user.id,), stripe_ids=(user.id,))
        assert user.is_trustworthy() is True

        set_supporter_caches()

        assert user.is_supporter() is False
        assert user.is_trustworthy() is False
        assert user.trusted is False

    def test_supporter_ids_list_exactly_the_users_for_whom_is_supporter_is_true(
        self,
        make_user: MakeUser,
        set_supporter_caches: SetSupporterCaches,
    ) -> None:
        patreon_member = make_user()
        stripe_subscriber = make_user()
        both = make_user()
        neither = make_user()
        set_supporter_caches(patreon_ids=(patreon_member.id, both.id), stripe_ids=(stripe_subscriber.id, both.id))

        users = [patreon_member, stripe_subscriber, both, neither]

        assert User.get_supporter_ids() == {user.id for user in users if user.is_supporter()}
        assert User.get_supporter_ids() == {patreon_member.id, stripe_subscriber.id, both.id}

    def test_supporter_ids_include_members_whose_entitlement_is_unusual_or_missing(
        self,
        make_user: MakeUser,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Membership is the only test. A Patreon member with a negative, very large or missing entitlement and a Stripe
        subscriber without a product name are listed, as ``is_supporter`` accepts them."""
        from horde.patreon import patrons
        from horde.stripe_subs import stripe_subs

        negative, above_cap, missing, subscriber = make_user(), make_user(), make_user(), make_user()
        monkeypatch.setattr(
            patrons,
            "patrons",
            {
                negative.id: {"name": "negative", "entitlement_amount": -5},
                above_cap.id: {"name": "above cap", "entitlement_amount": 5000},
                missing.id: {"name": "missing"},
            },
        )
        monkeypatch.setattr(stripe_subs, "patrons", {subscriber.id: {"name": "subscriber"}})

        users = [negative, above_cap, missing, subscriber]

        assert all(user.is_supporter() for user in users)
        assert User.get_supporter_ids() == {user.id for user in users}

    def test_monthly_kudos_supporter_ids_use_the_entitlement_filtered_lists(
        self,
        make_user: MakeUser,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The monthly kudos assignment leaves out a Patreon member with a negative entitlement, and includes a member
        above the front page cap and every Stripe subscriber."""
        from horde.patreon import patrons
        from horde.stripe_subs import stripe_subs

        negative, zero, above_cap, subscriber = make_user(), make_user(), make_user(), make_user()
        monkeypatch.setattr(
            patrons,
            "patrons",
            {
                negative.id: {"name": "negative", "entitlement_amount": -5},
                zero.id: {"name": "zero", "entitlement_amount": 0},
                above_cap.id: {"name": "above cap", "entitlement_amount": 5000},
            },
        )
        monkeypatch.setattr(stripe_subs, "patrons", {subscriber.id: {"name": "subscriber"}})

        assert User.get_monthly_kudos_supporter_ids() == {zero.id, above_cap.id, subscriber.id}


SUPPORTER_CACHES = [
    pytest.param("horde.patreon", "patrons", "PATREON_CREATOR_ACCESS_TOKEN", "patreon_cache", id="patreon"),
    pytest.param("horde.stripe_subs", "stripe_subs", "STRIPE_API_KEY", "stripe_cache", id="stripe"),
]
"""Each supporter cache: its module, its instance, the setting that enables it and the Redis key it reads."""


class TestSupporterCacheRefresh:
    """A supporter cache refresh replaces the cache with what Redis holds, so a user who is no longer listed loses the
    allowances at that refresh."""

    @pytest.mark.parametrize(("module_name", "cache_name", "env_var", "redis_key"), SUPPORTER_CACHES)
    def test_a_refresh_drops_a_supporter_who_is_no_longer_listed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        module_name: str,
        cache_name: str,
        env_var: str,
        redis_key: str,
    ) -> None:
        module = importlib.import_module(module_name)
        cache = getattr(module, cache_name)
        stored = {redis_key: json.dumps({"1": {"name": "one"}, "2": {"name": "two"}})}
        monkeypatch.setenv(env_var, "configured")
        monkeypatch.setattr(module.hr, "horde_r_get", stored.get)
        monkeypatch.setattr(cache, "patrons", {})

        cache.call_function()
        assert set(cache.patrons) == {1, 2}

        stored[redis_key] = json.dumps({"2": {"name": "two"}})
        cache.call_function()

        assert set(cache.patrons) == {2}
        assert cache.is_patron(1) is False

    @pytest.mark.parametrize(("module_name", "cache_name", "env_var", "redis_key"), SUPPORTER_CACHES)
    def test_an_unreadable_cache_keeps_the_last_refresh(
        self,
        monkeypatch: pytest.MonkeyPatch,
        module_name: str,
        cache_name: str,
        env_var: str,
        redis_key: str,
    ) -> None:
        """A missing Redis entry does not empty the cache, so an outage does not end every supporter's allowances."""
        module = importlib.import_module(module_name)
        cache = getattr(module, cache_name)
        stored = {redis_key: json.dumps({"1": {"name": "one"}})}
        monkeypatch.setenv(env_var, "configured")
        monkeypatch.setattr(module.hr, "horde_r_get", stored.get)
        monkeypatch.setattr(cache, "patrons", {})
        cache.call_function()

        del stored[redis_key]
        cache.call_function()

        assert set(cache.patrons) == {1}
