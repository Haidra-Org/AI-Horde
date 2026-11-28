# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Validate shared key policies and check request permissions.

A request made with a shared key runs as the key's owner, with only the owner roles granted to the key. The owner's
restrictions always apply. The rules here are the single place where the effective roles of a request are decided.

Public members:

- [`SHAREDKEY_GRANTABLE_ROLES`][horde.access_control.SHAREDKEY_GRANTABLE_ROLES]: owner roles that may be granted to a
  key.
- [`RequestPrincipal`][horde.access_control.RequestPrincipal]: the effective roles of one request.
- [`SharedKeyPolicyInput`][horde.access_control.SharedKeyPolicyInput],
  [`parse_policy_input`][horde.access_control.parse_policy_input] and
  [`check_owner_policy`][horde.access_control.check_owner_policy]: owner input validation.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from horde import exceptions as e
from horde.enums import UserRoleTypes

if TYPE_CHECKING:
    from horde.classes.base.user import User, UserSharedKey

__all__ = [
    "SHAREDKEY_GRANTABLE_ROLES",
    "RequestPrincipal",
    "SharedKeyPolicyInput",
    "check_owner_policy",
    "default_sharedkey_roles",
    "owner_grantable_roles",
    "parse_policy_input",
]


SHAREDKEY_GRANTABLE_ROLES: tuple[UserRoleTypes, ...] = (
    UserRoleTypes.TRUSTED,
    UserRoleTypes.EDUCATION,
)
"""Roles available to shared keys, in API display order.

A grant applies only while the owner remains eligible for the corresponding permissions.

- ``TRUSTED`` allows batching control, extra source images and a bypass of the raid-mode network check for trusted
  users or supporters. The rate-limit allowlist also requires the trusted account role.
- ``EDUCATION``: the education allowances: the replacement filter and the rate-limit allowlist. The education
  restrictions (forced SFW and trusted workers) apply to every key of an education account whether or not this role
  is granted.

A request through a shared key does not act with the special or service role, so it cannot use special models or
the ``special`` payload, and it cannot set ``proxied_account``. Moderator exemptions do not apply to shared keys
either. Flagged and deleted account restrictions apply to every key.
"""


class RequestPrincipal:
    """Hold the effective roles of one request, made with a personal key or a shared key.

    For a personal key the effective roles are the account's roles. For a shared key a role is effective only when the
    owner holds it and the key was granted it. Only the roles in
    [`SHAREDKEY_GRANTABLE_ROLES`][horde.access_control.SHAREDKEY_GRANTABLE_ROLES] pass through a key, so the moderator,
    special and service roles are not effective through a shared key.
    Restrictions (flagged, deleted, education restrictions) are read from the account directly and are not affected.

    Thread Safety:
        Instances are built per request and are not shared between threads.
    """

    def __init__(self, *, user: User, sharedkey: UserSharedKey | None = None) -> None:
        """Create the principal of a request.

        Args:
            user: The account used for the request. For a shared key this is the key's owner, or the anonymous account
                when an empty key was downgraded.
            sharedkey: The shared key used for the request, if any.
        """
        self._user = user
        self._granted_roles: frozenset[UserRoleTypes] | None = (
            None if sharedkey is None else frozenset(sharedkey.get_roles()).intersection(SHAREDKEY_GRANTABLE_ROLES)
        )

    @property
    def user(self) -> User:
        """Return the account used for the request."""
        return self._user

    @property
    def uses_sharedkey(self) -> bool:
        """Return whether the request was made with a shared key."""
        return self._granted_roles is not None

    def key_allows(self, role: UserRoleTypes) -> bool:
        """Check the key's grant independently of the account's roles.

        Every account role applies to a personal key.
        """
        if self._granted_roles is None:
            return True
        return role in self._granted_roles

    def has_role(self, role: UserRoleTypes) -> bool:
        """Check whether the account holds the role and the key allows it."""
        return self._user.has_role(role) and self.key_allows(role)

    @property
    def trusted(self) -> bool:
        """Return whether the account holds the trusted role and the key allows it."""
        return self.has_role(UserRoleTypes.TRUSTED)

    @property
    def is_trustworthy(self) -> bool:
        """Return whether the request gets the per-request allowances of a trusted user.

        The account must be trusted or a current financial supporter
        ([`User.is_trustworthy`][horde.classes.base.user.User.is_trustworthy]), and a shared key must be granted the
        ``trusted`` role.
        """
        return self.key_allows(UserRoleTypes.TRUSTED) and self._user.is_trustworthy()

    @property
    def education(self) -> bool:
        """Return whether the request has the education allowances."""
        return self.has_role(UserRoleTypes.EDUCATION)

    @property
    def special(self) -> bool:
        """Return whether the request may use special models and the special payload.

        A request through a shared key may not, because the special role is not grantable.
        """
        return self.has_role(UserRoleTypes.SPECIAL)

    @property
    def moderator(self) -> bool:
        """Return whether the request has the moderator exemptions. A request through a shared key does not have them."""
        return self.has_role(UserRoleTypes.MODERATOR)

    @property
    def service(self) -> bool:
        """Return whether the request may act for a proxied account.

        A request through a shared key may not, because the service role is not grantable.
        """
        return self.has_role(UserRoleTypes.SERVICE)


def owner_grantable_roles(owner: User) -> frozenset[UserRoleTypes]:
    """Return the roles available to the owner for shared key grants.

    Args:
        owner: The key's owner.

    Returns:
        The roles among [`SHAREDKEY_GRANTABLE_ROLES`][horde.access_control.SHAREDKEY_GRANTABLE_ROLES] that the owner
        holds. A current financial supporter may also grant ``trusted``
        ([`User.is_trustworthy`][horde.classes.base.user.User.is_trustworthy]).
    """
    may_grant_trusted = owner.is_trustworthy()
    return frozenset(
        role for role in SHAREDKEY_GRANTABLE_ROLES if owner.has_role(role) or (may_grant_trusted and role is UserRoleTypes.TRUSTED)
    )


def default_sharedkey_roles(owner: User) -> list[UserRoleTypes]:
    """Return the roles of a key created without a role list.

    A key handed out by an owner who may grant ``trusted`` has the trusted allowances until the owner removes the
    grant. The other grantable roles apply to a key only when the owner grants them explicitly.

    Args:
        owner: The key's owner.

    Returns:
        ``[trusted]`` when [`owner_grantable_roles`][horde.access_control.owner_grantable_roles] includes ``trusted``,
        otherwise an empty list.
    """
    return [UserRoleTypes.TRUSTED] if UserRoleTypes.TRUSTED in owner_grantable_roles(owner) else []


class SharedKeyPolicyInput(BaseModel):
    """Represents the policy fields that an owner sent when creating or updating a shared key.

    A field left out of the request is not in ``model_fields_set``, so an update changes only the fields sent. Repeated
    entries are kept once, in the order sent.
    """

    model_config = ConfigDict(frozen=True, extra="ignore", use_attribute_docstrings=True)

    roles: list[UserRoleTypes] | None = None
    """The owner roles granted to the key. The owner must hold each of them."""

    @model_validator(mode="before")
    @classmethod
    def _drop_nulls(cls, data: Any) -> Any:
        # The other fields of the shared key endpoints are parsed by reqparse, which reads a null as not sent. The
        # policy fields do the same.
        if not isinstance(data, dict):
            return data
        return {name: value for name, value in data.items() if value is not None}

    @field_validator("roles", mode="before")
    @classmethod
    def _check_roles_are_grantable(cls, roles: object) -> object:
        # Validate grants before enum parsing to list only grantable roles in the error.
        if isinstance(roles, list) and any(role not in SHAREDKEY_GRANTABLE_ROLES for role in roles):
            raise ValueError(f"A shared key can be granted only these roles: {', '.join(SHAREDKEY_GRANTABLE_ROLES)}")
        return roles

    @field_validator("roles")
    @classmethod
    def _dedupe_roles(cls, roles: list[UserRoleTypes] | None) -> list[UserRoleTypes] | None:
        return None if roles is None else list(dict.fromkeys(roles))


def parse_policy_input(body: object) -> SharedKeyPolicyInput:
    """Parse the policy fields of a shared key request body. The body's other fields are ignored.

    Args:
        body: The decoded JSON body, or None when the request did not have one.

    Returns:
        The policy fields sent with the request.

    Raises:
        e.BadRequest: With ``InvalidSharedKeyPolicy``, listing every malformed or out-of-range value.
    """
    try:
        return SharedKeyPolicyInput.model_validate({} if body is None else body)
    except ValidationError as error:
        raise e.BadRequest(f"The shared key policy is not valid. {e.validation_reasons(error)}.", rc="InvalidSharedKeyPolicy") from None


def check_owner_policy(policy: SharedKeyPolicyInput, *, owner: User) -> None:
    """Refuse a policy that grants a role the owner does not hold.

    Args:
        policy: The policy fields sent by the owner.
        owner: The key's owner.

    Raises:
        e.Forbidden: The owner tried to grant a role they do not hold.
    """
    if policy.roles is not None:
        missing_roles = set(policy.roles) - owner_grantable_roles(owner)
        if missing_roles:
            missing_text = ", ".join(sorted(missing_roles))
            raise e.Forbidden(
                f"Your account cannot grant these roles to a shared key: {missing_text}.",
                rc="SharedKeyRoleNotHeld",
            )
