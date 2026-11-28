# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Test the rules for what a request made with a shared key may do, without the database.

An owner hands a shared key to people outside the owner's control, such as a class or a community bot. The rules keep
the owner's privileges off the key unless the owner granted them. A key loses a role when its owner loses it, and an
owner cannot grant a role that the owner does not hold.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from horde import exceptions as e
from horde.access_control import (
    SHAREDKEY_GRANTABLE_ROLES,
    RequestPrincipal,
    check_owner_policy,
    default_sharedkey_roles,
    parse_policy_input,
)
from horde.classes.base.user import User
from horde.enums import UserRoleTypes
from tests.fixture_types import SetSupporterCaches

pytestmark = pytest.mark.unit


@dataclass
class StubOwner:
    """Represents the account fields read by the access rules, without a database row."""

    id: int = 41
    trusted: bool = False
    education: bool = False
    special: bool = False
    moderator: bool = False
    service: bool = False

    def has_role(self, role_type: UserRoleTypes) -> bool:
        """Return whether the account holds the role, read from the field with the role's name."""
        return bool(getattr(self, role_type.value))

    def is_supporter(self) -> bool:
        """Return whether the account is in a supporter cache, by the rule of ``User.is_supporter``."""
        return User.is_supporter(self)  # type: ignore[arg-type]

    def is_trustworthy(self) -> bool:
        """Return whether the account gets the trusted allowances, by the rule of ``User.is_trustworthy``."""
        return User.is_trustworthy(self)  # type: ignore[arg-type]


@dataclass
class StubSharedKey:
    """Represents the shared key fields read by the access rules, without a database row."""

    id: str = "6f1c9d0e-0000-4000-8000-000000000001"
    roles: list[UserRoleTypes] = field(default_factory=list)

    def get_roles(self) -> list[UserRoleTypes]:
        return self.roles


@pytest.fixture
def no_supporters(set_supporter_caches: SetSupporterCaches) -> None:
    """Make every account a non-supporter."""
    set_supporter_caches()


def _rc_of(exc_info: pytest.ExceptionInfo[e.Forbidden] | pytest.ExceptionInfo[e.BadRequest]) -> str:
    return exc_info.value.rc


def _owner_check(body: dict[str, Any], owner: StubOwner) -> None:
    check_owner_policy(parse_policy_input(body), owner=owner)


class TestEffectiveRoles:
    """A request through a shared key gets only the owner's allowances that the owner granted to the key.

    It does not get the moderator exemptions.
    """

    @pytest.mark.usefixtures("no_supporters")
    def test_a_key_without_grants_has_none_of_the_owners_allowances(self) -> None:
        """A key with an empty role list shares only the owner's kudos, however privileged the owner is."""
        owner = StubOwner(trusted=True, education=True, special=True)
        principal = RequestPrincipal(user=owner, sharedkey=StubSharedKey(roles=[]))

        assert (principal.trusted, principal.education, principal.special, principal.is_trustworthy) == (False, False, False, False)

    @pytest.mark.usefixtures("no_supporters")
    def test_a_granted_role_lapses_as_soon_as_the_owner_loses_it(self) -> None:
        """A moderator who removes an owner's trust removes it from every key of the owner at once, without changing each key."""
        owner = StubOwner(trusted=True)
        principal = RequestPrincipal(user=owner, sharedkey=StubSharedKey(roles=[UserRoleTypes.TRUSTED]))
        assert principal.trusted

        owner.trusted = False

        assert not principal.trusted

    @pytest.mark.parametrize("roles", [[], list(SHAREDKEY_GRANTABLE_ROLES), [UserRoleTypes.MODERATOR]])
    def test_a_key_never_acts_with_the_moderator_role(self, roles: list[UserRoleTypes]) -> None:
        """Moderator exemptions stay with the owner, whatever roles the key was granted."""
        owner = StubOwner(moderator=True, service=True, trusted=True)
        principal = RequestPrincipal(user=owner, sharedkey=StubSharedKey(roles=roles))

        assert not principal.moderator

    @pytest.mark.parametrize(
        "roles",
        [[], list(SHAREDKEY_GRANTABLE_ROLES), [UserRoleTypes.SPECIAL, UserRoleTypes.SERVICE]],
        ids=["no roles", "every grantable role", "stored special and service"],
    )
    def test_a_key_never_acts_with_the_special_or_service_role(self, roles: list[UserRoleTypes]) -> None:
        """A holder of the key cannot use special models or attribute requests to other people, even when the key's
        stored role list includes the special and service roles."""
        owner = StubOwner(special=True, service=True, trusted=True, education=True)
        principal = RequestPrincipal(user=owner, sharedkey=StubSharedKey(roles=roles))

        assert (principal.special, principal.service) == (False, False)

    @pytest.mark.usefixtures("no_supporters")
    def test_a_key_granted_every_role_acts_only_with_the_roles_its_owner_holds(self) -> None:
        """A grant applies only while the owner holds the role, so a key granted every role does not gain any role that
        the owner lacks."""
        owner = StubOwner(trusted=True, moderator=True)
        principal = RequestPrincipal(user=owner, sharedkey=StubSharedKey(roles=list(SHAREDKEY_GRANTABLE_ROLES)))

        assert principal.trusted
        assert (principal.education, principal.moderator) == (False, False)

    def test_a_personal_key_acts_with_every_role_of_its_account(self) -> None:
        owner = StubOwner(trusted=True, moderator=True, service=True)
        principal = RequestPrincipal(user=owner)

        assert (principal.trusted, principal.moderator, principal.service) == (True, True, True)

    def test_supporter_allowances_travel_only_with_the_trusted_grant(self, set_supporter_caches: SetSupporterCaches) -> None:
        """Supporters get the same allowances as trusted users, so the trusted grant also controls them on a key."""
        owner = StubOwner(trusted=False)
        set_supporter_caches(stripe_ids=(owner.id,))

        assert RequestPrincipal(user=owner, sharedkey=StubSharedKey(roles=[UserRoleTypes.TRUSTED])).is_trustworthy
        assert not RequestPrincipal(user=owner, sharedkey=StubSharedKey(roles=[])).is_trustworthy

    def test_the_principal_acts_for_the_owner_so_owner_restrictions_still_apply(self) -> None:
        """An education account's forced SFW is read from the account, so leaving the role out of the grant does not lift it."""
        owner = StubOwner(education=True)
        principal = RequestPrincipal(user=owner, sharedkey=StubSharedKey(roles=[]))

        assert not principal.education
        assert principal.user.education


class TestOwnerPolicyValidation:
    """The owner can widen a key only up to the roles that the owner holds."""

    @pytest.mark.usefixtures("no_supporters")
    def test_an_owner_cannot_grant_a_role_they_do_not_hold(self) -> None:
        with pytest.raises(e.Forbidden) as refused:
            _owner_check({"roles": ["trusted"]}, StubOwner())

        assert _rc_of(refused) == "SharedKeyRoleNotHeld"

    @pytest.mark.parametrize("role", ["special", "service", "moderator"])
    def test_a_role_outside_the_grantable_roles_is_refused_whatever_roles_the_owner_holds(self, role: str) -> None:
        """The policy is refused before the owner's roles are read, and the refusal lists only the grantable roles."""
        with pytest.raises(e.BadRequest) as refused:
            parse_policy_input({"roles": [role]})

        assert _rc_of(refused) == "InvalidSharedKeyPolicy"
        assert "trusted, education" in refused.value.specific
        assert role not in refused.value.specific

    @pytest.mark.parametrize("service", ["patreon", "stripe"])
    def test_a_supporter_may_grant_the_trusted_role(self, set_supporter_caches: SetSupporterCaches, service: str) -> None:
        owner = StubOwner()
        if service == "patreon":
            set_supporter_caches(patreon_ids=(owner.id,))
        else:
            set_supporter_caches(stripe_ids=(owner.id,))

        _owner_check({"roles": ["trusted"]}, owner)

    def test_a_null_role_list_counts_as_not_sent(self) -> None:
        """The other shared key fields read null as not sent, so a null cannot remove a key's role list."""
        policy = parse_policy_input({"roles": None})

        assert policy.model_fields_set == set()


class TestDefaultRoles:
    """A key created without a role list has the trusted allowances when its owner may grant them, and no other role."""

    @pytest.mark.usefixtures("no_supporters")
    def test_a_trusted_owners_key_gets_the_trusted_role(self) -> None:
        assert default_sharedkey_roles(StubOwner(trusted=True)) == [UserRoleTypes.TRUSTED]

    @pytest.mark.parametrize("service", ["patreon", "stripe"])
    def test_a_supporters_key_gets_the_trusted_role(self, set_supporter_caches: SetSupporterCaches, service: str) -> None:
        """A supporter may grant ``trusted`` explicitly, so the default follows the same rule."""
        owner = StubOwner()
        if service == "patreon":
            set_supporter_caches(patreon_ids=(owner.id,))
        else:
            set_supporter_caches(stripe_ids=(owner.id,))

        assert default_sharedkey_roles(owner) == [UserRoleTypes.TRUSTED]

    @pytest.mark.usefixtures("no_supporters")
    def test_an_owners_other_roles_are_not_granted_by_default(self) -> None:
        """Education applies to a key only when the owner grants it explicitly. Special and service cannot be granted."""
        assert default_sharedkey_roles(StubOwner(education=True, special=True, service=True)) == []

    @pytest.mark.usefixtures("no_supporters")
    def test_a_key_of_an_owner_who_may_not_grant_trusted_does_not_get_any_role(self) -> None:
        assert default_sharedkey_roles(StubOwner()) == []
