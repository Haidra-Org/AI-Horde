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

from horde import access_control
from horde import exceptions as e
from horde.access_control import (
    SHAREDKEY_GRANTABLE_ROLES,
    RequestPrincipal,
    SharedKeyLimits,
    SharedKeyRefusal,
    SharedKeyScope,
    SharedKeyStatus,
    _is_subject_allowed,
    check_owner_policy,
    check_sharedkey_access,
    default_sharedkey_roles,
    normalize_networks,
    parse_policy_input,
    record_sharedkey_refusal,
    refuse_sharedkey_request,
    resolve_sharedkey_workers,
)
from horde.classes.base.user import User
from horde.countermeasures import CounterMeasures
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
    scopes: list[SharedKeyScope] = field(default_factory=lambda: list(SharedKeyScope))
    allowed_networks: list[str] | None = None
    allowed_models: list[str] | None = None

    def get_roles(self) -> list[UserRoleTypes]:
        return self.roles

    def get_scopes(self) -> list[SharedKeyScope]:
        return self.scopes

    def get_allowed_networks(self) -> list[str] | None:
        return self.allowed_networks

    def get_allowed_models(self) -> list[str] | None:
        return self.allowed_models


@pytest.fixture
def no_supporters(set_supporter_caches: SetSupporterCaches) -> None:
    """Make every account a non-supporter."""
    set_supporter_caches()


def _request(
    *,
    gentype: str = "image",
    models: list[str] | None = None,
    ip_subject: str | None = "198.51.100.7",
    via_style: bool = False,
    style_chose_models: bool | None = None,
) -> dict[str, Any]:
    """Return the keyword arguments of ``check_sharedkey_access`` for a request."""
    return {
        "gentype": gentype,
        "models": models or ["stable_diffusion"],
        "style_chose_models": via_style if style_chose_models is None else style_chose_models,
        "ip_subject": ip_subject,
        "via_style": via_style,
    }


def _rc_of(exc_info: pytest.ExceptionInfo[e.Forbidden] | pytest.ExceptionInfo[e.BadRequest]) -> str:
    return exc_info.value.rc


def _owner_check(body: dict[str, Any], owner: StubOwner, current_status: SharedKeyStatus | None = None) -> None:
    check_owner_policy(parse_policy_input(body), owner=owner, current_status=current_status)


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


class _RefusalCounter:
    """Record the return codes added to the shared key refusal metric."""

    def __init__(self) -> None:
        self.return_codes: list[str] = []

    def add(self, amount: int, attributes: dict[str, str]) -> None:
        self.return_codes.extend([attributes["horde.rc"]] * amount)


class TestRefusalCount:
    """The refusal count shows how often a key's policy refused requests, by return code."""

    @pytest.fixture
    def refusal_count(self, monkeypatch: pytest.MonkeyPatch) -> _RefusalCounter:
        counter = _RefusalCounter()
        monkeypatch.setattr(access_control, "sharedkey_refusals", counter)
        return counter

    def test_building_a_refusal_does_not_count_it(self, refusal_count: _RefusalCounter) -> None:
        """A style's key that refuses a request leaves the caller's key paying, so the request is not refused."""
        refuse_sharedkey_request("refused", SharedKeyRefusal.NETWORK_DENIED)

        assert refusal_count.return_codes == []

    def test_a_refusal_returned_to_the_client_is_counted_by_its_return_code(self, refusal_count: _RefusalCounter) -> None:
        record_sharedkey_refusal(refuse_sharedkey_request("refused", SharedKeyRefusal.NETWORK_DENIED))

        assert refusal_count.return_codes == [SharedKeyRefusal.NETWORK_DENIED.value]

    def test_a_refusal_for_another_reason_is_not_counted(self, refusal_count: _RefusalCounter) -> None:
        record_sharedkey_refusal(e.Forbidden("This shared key cannot be used as it has been assigned to specific styles only"))

        assert refusal_count.return_codes == []

    @pytest.mark.parametrize("refusal", list(SharedKeyRefusal))
    def test_every_refusal_is_counted_under_its_own_return_code(self, refusal: SharedKeyRefusal) -> None:
        """A return code missing from ``KNOWN_RC`` is counted as unlisted, which hides which policy refused the request."""
        assert refusal.value in e.KNOWN_RC


class TestOwnerPolicyValidation:
    """The owner can limit a key freely, and can widen it only up to the roles that the owner holds."""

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

    def test_an_owner_cannot_impersonate_a_moderator(self) -> None:
        """A moderator's suspension is only meaningful when the owner cannot set it or lift it."""
        with pytest.raises(e.Forbidden) as refused:
            _owner_check({"status": "suspended_by_moderator"}, StubOwner(), SharedKeyStatus.ACTIVE)

        assert _rc_of(refused) == "SharedKeyStatusForbidden"

    @pytest.mark.parametrize("status", ["active", "suspended_by_owner"])
    def test_an_owner_cannot_lift_a_moderators_suspension(self, status: str) -> None:
        with pytest.raises(e.Forbidden) as refused:
            _owner_check({"status": status}, StubOwner(), SharedKeyStatus.SUSPENDED_BY_MODERATOR)

        assert _rc_of(refused) == "SharedKeyModeratorSuspension"

    @pytest.mark.parametrize(
        "body",
        [{"scopes": []}, {"allowed_models": []}, {"allowed_networks": []}, {"allowed_workers": []}],
        ids=["no scopes", "no models", "no networks", "no workers"],
    )
    def test_an_empty_allowlist_is_refused_rather_than_read_as_lock_everything_or_allow_everything(self, body: dict[str, Any]) -> None:
        """Clients read an empty list in opposite ways, so the owner must send null or at least one value."""
        with pytest.raises(e.BadRequest) as refused:
            parse_policy_input(body)

        assert _rc_of(refused) == "InvalidSharedKeyPolicy"

    @pytest.mark.parametrize(
        ("value", "accepted"),
        [
            (SharedKeyLimits.UNLIMITED, True),
            (0, False),
            (1, True),
            (SharedKeyLimits.MAX_CONCURRENCY, True),
            (SharedKeyLimits.MAX_CONCURRENCY + 1, False),
            (-2, False),
        ],
    )
    def test_concurrency_is_unlimited_or_a_positive_bound(self, value: int, accepted: bool) -> None:
        """A limit of zero would make the key unusable. An owner who wants that should suspend the key."""
        if accepted:
            assert parse_policy_input({"max_concurrency": value}).max_concurrency == value
        else:
            with pytest.raises(e.BadRequest):
                parse_policy_input({"max_concurrency": value})

    def test_unknown_scopes_are_refused_with_the_allowed_values(self) -> None:
        with pytest.raises(e.BadRequest) as refused:
            parse_policy_input({"scopes": ["interrogation"]})

        assert "image_generation" in str(refused.value.specific)

    def test_repeated_entries_are_kept_once_in_the_order_sent(self) -> None:
        policy = parse_policy_input(
            {"scopes": ["text_generation", "image_generation", "text_generation"], "allowed_models": ["b", " a ", "b"]}
        )

        assert policy.scopes == [SharedKeyScope.TEXT_GENERATION, SharedKeyScope.IMAGE_GENERATION]
        assert policy.allowed_models == ["b", "a"]

    def test_an_explicit_null_clears_an_allowlist_and_a_missing_field_keeps_it(self) -> None:
        """Omitted fields keep their values. An explicit null clears an allowlist."""
        cleared = parse_policy_input({"allowed_models": None, "allowed_networks": None, "allowed_workers": None})
        untouched = parse_policy_input({"kudos": 10, "name": "renamed"})

        assert cleared.model_dump(exclude_unset=True) == {"allowed_models": None, "allowed_networks": None, "allowed_workers": None}
        assert untouched.model_fields_set == set()

    def test_a_null_in_a_field_that_cannot_be_cleared_counts_as_not_sent(self) -> None:
        """The other shared key fields read null as not sent, so a null cannot remove a key's scopes or role list."""
        policy = parse_policy_input({"scopes": None, "roles": None, "max_concurrency": None, "status": None})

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


class TestNetworkAllowlist:
    """An allowlist limits a key to the networks where its owner expects it to be used, such as a school or a server."""

    def test_networks_are_normalized_so_equal_ranges_compare_equal(self) -> None:
        assert normalize_networks(["192.0.2.77/24", "198.51.100.9", "::ffff:203.0.113.0/120", "192.0.2.0/24"]) == [
            "192.0.2.0/24",
            "198.51.100.9/32",
            "203.0.113.0/24",
        ]

    def test_more_networks_than_the_limit_are_refused(self) -> None:
        networks = [f"10.0.{index}.0/24" for index in range(SharedKeyLimits.MAX_ALLOWED_NETWORKS + 1)]

        with pytest.raises(e.BadRequest) as refused:
            parse_policy_input({"allowed_networks": networks})

        assert _rc_of(refused) == "InvalidSharedKeyPolicy"

    def test_text_that_is_not_a_network_is_refused(self) -> None:
        with pytest.raises(e.BadRequest) as refused:
            parse_policy_input({"allowed_networks": ["school.example"]})

        assert "school.example" in refused.value.specific

    @pytest.mark.parametrize(
        ("allowed", "ipaddr", "expected"),
        [
            (["192.0.2.0/24"], "192.0.2.200", True),
            (["192.0.2.0/24"], "192.0.3.1", False),
            (["192.0.2.0/24"], "::ffff:192.0.2.5", True),
            (["2001:db8::/48"], "2001:db8:0:7::1", True),
            # A /64 subject only partly inside an /80 allowlist would let the rest of the /64 in.
            (["2001:db8:0:7::/80"], "2001:db8:0:7::1", False),
            (["192.0.2.0/24"], "2001:db8::1", False),
        ],
    )
    def test_a_request_is_allowed_only_when_its_whole_subject_is_inside_an_allowed_network(
        self,
        allowed: list[str],
        ipaddr: str,
        expected: bool,
    ) -> None:
        assert _is_subject_allowed(allowed, CounterMeasures.ip_subject(ipaddr)) is expected

    def test_a_request_without_an_address_is_never_inside_an_allowlist(self) -> None:
        """A free-text proxy origin cannot be matched to a network, so a key with a network allowlist refuses the request."""
        assert not _is_subject_allowed(["0.0.0.0/0"], None)


_WORKER_A = "0b0c6f6e-1111-4000-8000-00000000000a"
_WORKER_B = "0b0c6f6e-1111-4000-8000-00000000000b"
_WORKER_C = "0b0c6f6e-1111-4000-8000-00000000000c"


class TestWorkerAllowlistPolicy:
    """Test request worker selection against a shared key allowlist."""

    def test_worker_ids_are_normalized_and_kept_once_in_the_order_sent(self) -> None:
        policy = parse_policy_input({"allowed_workers": [_WORKER_B, f" {_WORKER_A.upper()} ", _WORKER_A.replace("-", "")]})

        assert policy.allowed_workers == [_WORKER_B, _WORKER_A]

    def test_more_workers_than_the_limit_are_refused(self) -> None:
        worker_ids = [f"0b0c6f6e-1111-4000-8000-{index:012d}" for index in range(SharedKeyLimits.MAX_ALLOWED_WORKERS + 1)]

        with pytest.raises(e.BadRequest) as refused:
            parse_policy_input({"allowed_workers": worker_ids})

        assert _rc_of(refused) == "InvalidSharedKeyPolicy"

    def test_the_limit_itself_is_accepted(self) -> None:
        worker_ids = [f"0b0c6f6e-1111-4000-8000-{index:012d}" for index in range(SharedKeyLimits.MAX_ALLOWED_WORKERS)]

        assert parse_policy_input({"allowed_workers": worker_ids}).allowed_workers == worker_ids

    def test_text_that_is_not_a_worker_id_is_refused(self) -> None:
        with pytest.raises(e.BadRequest) as refused:
            parse_policy_input({"allowed_workers": ["my-worker"]})

        assert _rc_of(refused) == "InvalidSharedKeyPolicy"
        assert "my-worker" in refused.value.specific


class TestWorkerAllowlistResolution:
    """A request can only narrow the key's worker list. A request without workers gets the key's workers."""

    def test_a_request_without_workers_is_limited_to_the_keys_workers(self) -> None:
        assert resolve_sharedkey_workers([_WORKER_A, _WORKER_B], requested_worker_ids=[], worker_blacklist=False) == [_WORKER_A, _WORKER_B]

    def test_a_request_without_workers_ignores_its_blacklist_flag(self) -> None:
        """An empty denylist does not exclude anything, so the request still gets the key's workers as an allowlist."""
        assert resolve_sharedkey_workers([_WORKER_A], requested_worker_ids=[], worker_blacklist=True) == [_WORKER_A]

    def test_a_request_may_choose_some_of_the_keys_workers(self) -> None:
        resolved = resolve_sharedkey_workers([_WORKER_A, _WORKER_B], requested_worker_ids=[_WORKER_B.upper()], worker_blacklist=False)

        assert resolved == [_WORKER_B]

    def test_a_request_for_a_worker_outside_the_keys_list_is_refused_and_the_outsider_is_reported(self) -> None:
        with pytest.raises(e.Forbidden) as refused:
            resolve_sharedkey_workers([_WORKER_A], requested_worker_ids=[_WORKER_A, _WORKER_C], worker_blacklist=False)

        assert _rc_of(refused) == SharedKeyRefusal.WORKER_DENIED.value
        assert _WORKER_C in refused.value.specific
        assert _WORKER_A not in refused.value.specific

    def test_a_denylist_is_refused_and_the_client_is_told_to_list_workers(self) -> None:
        """A request through a key with a worker list can only choose among the key's workers."""
        with pytest.raises(e.Forbidden) as refused:
            resolve_sharedkey_workers([_WORKER_A, _WORKER_B], requested_worker_ids=[_WORKER_A], worker_blacklist=True)

        assert _rc_of(refused) == SharedKeyRefusal.WORKER_DENIED.value
        assert "List the workers you want" in refused.value.specific

    def test_a_request_for_a_deleted_worker_of_the_key_is_refused(self) -> None:
        """A request cannot list a worker after the worker has been removed from the available list."""
        with pytest.raises(e.Forbidden) as refused:
            resolve_sharedkey_workers([_WORKER_A], requested_worker_ids=[_WORKER_B], worker_blacklist=False)

        assert _rc_of(refused) == SharedKeyRefusal.WORKER_DENIED.value
        assert _WORKER_B in refused.value.specific

    def test_a_key_without_any_remaining_worker_is_refused(self) -> None:
        """Every worker on the key's list was deleted, so the key's requests cannot go to any worker."""
        with pytest.raises(e.Forbidden) as refused:
            resolve_sharedkey_workers([], requested_worker_ids=[], worker_blacklist=False)

        assert _rc_of(refused) == SharedKeyRefusal.WORKER_DENIED.value


class TestRequestChecks:
    """The per-request checks return a code that an integration can act on."""

    @pytest.mark.parametrize(
        ("sharedkey", "access_request", "refusal"),
        [
            (StubSharedKey(scopes=[SharedKeyScope.TEXT_GENERATION]), _request(gentype="image"), SharedKeyRefusal.SCOPE_DENIED),
            (StubSharedKey(allowed_networks=["192.0.2.0/24"]), _request(ip_subject="198.51.100.7"), SharedKeyRefusal.NETWORK_DENIED),
            (StubSharedKey(allowed_models=["model_a"]), _request(models=["model_a", "model_b"]), SharedKeyRefusal.MODEL_DENIED),
        ],
        ids=["scope", "network", "model"],
    )
    def test_each_policy_refuses_with_its_own_return_code(
        self,
        sharedkey: StubSharedKey,
        access_request: dict[str, Any],
        refusal: SharedKeyRefusal,
    ) -> None:
        with pytest.raises(e.Forbidden) as refused:
            check_sharedkey_access(sharedkey, **access_request)

        assert _rc_of(refused) == refusal.value

    def test_a_model_refusal_names_only_the_models_the_key_does_not_allow(self) -> None:
        with pytest.raises(e.Forbidden) as refused:
            check_sharedkey_access(StubSharedKey(allowed_models=["model_a"]), **_request(models=["model_a", "model_b"]))

        assert "model_b" in refused.value.specific
        assert "model_a" not in refused.value.specific

    def test_a_style_chooses_its_own_models_but_not_where_the_key_is_used(self) -> None:
        """The style's author chose the style's models. The owner's network allowlist still applies to the key."""
        pinned_and_limited = StubSharedKey(allowed_models=["model_a"], allowed_networks=["192.0.2.0/24"])

        check_sharedkey_access(pinned_and_limited, **_request(models=["model_b"], ip_subject="192.0.2.9", via_style=True))
        with pytest.raises(e.Forbidden) as refused:
            check_sharedkey_access(pinned_and_limited, **_request(models=["model_b"], ip_subject="198.51.100.7", via_style=True))
        assert _rc_of(refused) == SharedKeyRefusal.NETWORK_DENIED.value

    def test_a_style_key_checks_the_models_when_the_request_chose_them(self) -> None:
        """The style's author did not choose models that came from the request, so the key's model allowlist applies."""
        pinned = StubSharedKey(allowed_models=["model_a"])

        with pytest.raises(e.Forbidden) as refused:
            check_sharedkey_access(pinned, **_request(models=["model_b"], via_style=True, style_chose_models=False))
        assert _rc_of(refused) == SharedKeyRefusal.MODEL_DENIED.value


class TestSuspendedKey:
    """A suspended key is refused before any other check, so its holders see why the key stopped working."""

    @pytest.mark.parametrize("status", [SharedKeyStatus.SUSPENDED_BY_OWNER, SharedKeyStatus.SUSPENDED_BY_MODERATOR])
    def test_a_suspended_key_is_reported_as_suspended_even_when_it_is_also_empty(self, status: SharedKeyStatus) -> None:
        """A suspended key without kudos is refused rather than downgraded to the anonymous account."""
        from horde.classes.base.user import UserSharedKey

        is_valid, _, rc = UserSharedKey(status=status.value, kudos=0).is_valid()

        assert (is_valid, rc) == (False, SharedKeyRefusal.SUSPENDED.value)
