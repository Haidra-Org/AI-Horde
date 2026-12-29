# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Validate shared key policies and check request permissions.

A shared key uses the owner's account and is subject to its restrictions. Role grants control which permissions
apply. Scopes limit the types of requests allowed.

Public members:

- [`SharedKeyScope`][horde.access_control.SharedKeyScope]: request types a key may submit.
- [`SHAREDKEY_GRANTABLE_ROLES`][horde.access_control.SHAREDKEY_GRANTABLE_ROLES]: owner roles that may be granted to a
  key.
- [`SharedKeyStatus`][horde.access_control.SharedKeyStatus]: whether a key is usable, and who suspended it.
- [`RequestPrincipal`][horde.access_control.RequestPrincipal]: the effective roles of one request.
- [`SharedKeyPolicyInput`][horde.access_control.SharedKeyPolicyInput],
  [`parse_policy_input`][horde.access_control.parse_policy_input] and
  [`check_owner_policy`][horde.access_control.check_owner_policy]: owner input validation.
- [`check_sharedkey_access`][horde.access_control.check_sharedkey_access]: the per-request checks that do not need
  Redis or the database.
- [`resolve_sharedkey_workers`][horde.access_control.resolve_sharedkey_workers]: the worker allowlist of a request
  made with a key that limits its workers.
- [`refuse_sharedkey_request`][horde.access_control.refuse_sharedkey_request] and
  [`record_sharedkey_refusal`][horde.access_control.record_sharedkey_refusal]: the refusal of a request and its count.
"""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import (
    BaseModel,
    ConfigDict,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from horde import exceptions as e
from horde.countermeasures import mapped_ipv4_network
from horde.enums import UserRoleTypes
from horde.metrics import sharedkey_refusals

if TYPE_CHECKING:
    from horde.classes.base.user import User, UserSharedKey

__all__ = [
    "GENTYPE_SCOPES",
    "MODERATOR_SETTABLE_STATUSES",
    "OWNER_SETTABLE_STATUSES",
    "SHAREDKEY_GRANTABLE_ROLES",
    "SHAREDKEY_LOOKUP_CLEARED_ROLES",
    "CredentialType",
    "RequestPrincipal",
    "SharedKeyActor",
    "SharedKeyLimits",
    "SharedKeyPolicyInput",
    "SharedKeyRefusal",
    "SharedKeyScope",
    "SharedKeyStatus",
    "check_owner_policy",
    "check_sharedkey_access",
    "default_sharedkey_roles",
    "normalize_networks",
    "normalize_worker_ids",
    "owner_grantable_roles",
    "parse_policy_input",
    "record_sharedkey_refusal",
    "refuse_sharedkey_request",
    "resolve_sharedkey_workers",
]


class SharedKeyScope(StrEnum):
    """Represents a request type that a shared key may submit."""

    IMAGE_GENERATION = "image_generation"
    """Image generation requests (``/generate/async``)."""
    TEXT_GENERATION = "text_generation"
    """Text generation and chat requests (``/generate/text/async`` and ``/generate/chat/async``)."""


GENTYPE_SCOPES: dict[str, SharedKeyScope] = {
    "image": SharedKeyScope.IMAGE_GENERATION,
    "text": SharedKeyScope.TEXT_GENERATION,
}
"""The scope needed by each ``GenerateTemplate.gentype``."""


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


SHAREDKEY_LOOKUP_CLEARED_ROLES: tuple[UserRoleTypes, ...] = (
    UserRoleTypes.MODERATOR,
    UserRoleTypes.TRUSTED,
    UserRoleTypes.FLAGGED,
    UserRoleTypes.SERVICE,
    UserRoleTypes.EDUCATION,
    UserRoleTypes.CUSTOMIZER,
)
"""The owner's roles reported as not held by an account lookup made with a shared key.

A client that authorizes a caller from the looked-up account's roles would otherwise give the holder of a shared
key the standing of the key's owner. The lookup is not a request, so the roles granted to the key are not reported
either.
"""


class CredentialType(StrEnum):
    """Represents the kind of key used for an account lookup."""

    API_KEY = "api_key"
    """The account's personal API key."""
    SHARED_KEY = "shared_key"
    """A shared key. The account in the response is the key's owner."""


class SharedKeyStatus(StrEnum):
    """Represents whether a shared key is usable, and who suspended it."""

    ACTIVE = "active"
    """The key is usable."""
    SUSPENDED_BY_OWNER = "suspended_by_owner"
    """The owner suspended the key. The owner can reactivate it."""
    SUSPENDED_BY_MODERATOR = "suspended_by_moderator"
    """A moderator suspended the key. Only a moderator can reactivate it."""


OWNER_SETTABLE_STATUSES: frozenset[SharedKeyStatus] = frozenset({SharedKeyStatus.ACTIVE, SharedKeyStatus.SUSPENDED_BY_OWNER})
"""The statuses that the owner may set through the shared key endpoints."""
MODERATOR_SETTABLE_STATUSES: frozenset[SharedKeyStatus] = frozenset({SharedKeyStatus.ACTIVE, SharedKeyStatus.SUSPENDED_BY_MODERATOR})
"""The statuses that a moderator may set. A moderator's reactivation lifts any suspension."""


class SharedKeyActor(StrEnum):
    """Represents who changed a key's status."""

    OWNER = "owner"
    MODERATOR = "moderator"


class SharedKeyRefusal(StrEnum):
    """Represents the return codes of a request refused by a shared key's policy."""

    SUSPENDED = "SharedKeySuspended"
    SCOPE_DENIED = "SharedKeyScopeDenied"
    NETWORK_DENIED = "SharedKeyNetworkDenied"
    MODEL_DENIED = "SharedKeyModelDenied"
    WORKER_DENIED = "SharedKeyWorkerDenied"
    CONCURRENCY_EXCEEDED = "SharedKeyConcurrencyExceeded"


class SharedKeyLimits:
    """Group the bounds on a shared key's policy."""

    MAX_ALLOWED_MODELS: int = 100
    """The most models an allowlist may hold."""
    MAX_MODEL_NAME_CHARACTERS: int = 255
    """The longest model name an allowlist may hold."""
    MAX_ALLOWED_NETWORKS: int = 20
    """The most CIDR ranges a network allowlist may hold."""
    MAX_ALLOWED_WORKERS: int = 20
    """The most workers a worker allowlist may hold. Each request made with the key stores the list as the request's
    worker rows, so the bound keeps the rows written per request small."""
    MAX_CONCURRENCY: int = 500
    """The highest per-key concurrency an owner may set. The owner's concurrency limit still applies."""
    MAX_STATUS_REASON_CHARACTERS: int = 255
    """The most characters that a moderator's reason for a status change may have, which is the width of the
    ``status_reason`` column."""
    UNLIMITED: int = -1
    """Value for an unlimited shared key setting."""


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


def normalize_networks(raw_networks: Sequence[str]) -> list[str]:
    """Parse a network allowlist into normalized CIDR text.

    A bare address becomes a single-address network. An IPv4-mapped IPv6 network becomes its IPv4 network, so that
    the allowlist matches IPv4 clients reported by dual-stack sockets.

    Args:
        raw_networks: CIDR ranges or addresses, as the owner sent them.

    Returns:
        The networks in normalized form, without duplicates, in the order sent.

    Raises:
        ValueError: A value is not an address or a network, or there are too many networks.
    """
    if len(raw_networks) > SharedKeyLimits.MAX_ALLOWED_NETWORKS:
        raise ValueError(f"A shared key can have at most {SharedKeyLimits.MAX_ALLOWED_NETWORKS} allowed networks")
    normalized_networks: list[str] = []
    for raw_network in raw_networks:
        try:
            network = ipaddress.ip_network(str(raw_network).strip(), strict=False)
        except ValueError as err:
            raise ValueError(f"'{raw_network}' is not an IP address or a CIDR range") from err
        mapped_network = mapped_ipv4_network(network)
        normalized_text = str(network if mapped_network is None else mapped_network)
        if normalized_text not in normalized_networks:
            normalized_networks.append(normalized_text)
    return normalized_networks


def normalize_worker_ids(raw_worker_ids: Sequence[str]) -> list[str]:
    """Parse a worker allowlist into canonical worker UUID text.

    Args:
        raw_worker_ids: Worker IDs, as the owner sent them.

    Returns:
        The IDs in lowercase hyphenated form, without duplicates, in the order sent.

    Raises:
        ValueError: A value is not a worker ID, or there are too many workers.
    """
    if len(raw_worker_ids) > SharedKeyLimits.MAX_ALLOWED_WORKERS:
        raise ValueError(f"A shared key can allow at most {SharedKeyLimits.MAX_ALLOWED_WORKERS} workers")
    normalized_worker_ids: list[str] = []
    for raw_worker_id in raw_worker_ids:
        try:
            normalized_text = str(uuid.UUID(str(raw_worker_id).strip()))
        except ValueError as err:
            raise ValueError(f"'{raw_worker_id}' is not a worker ID") from err
        if normalized_text not in normalized_worker_ids:
            normalized_worker_ids.append(normalized_text)
    return normalized_worker_ids


def _comparable_worker_id(worker_id: str) -> str:
    """Return the canonical form of a worker ID, or the text unchanged when it is not a UUID."""
    try:
        return str(uuid.UUID(str(worker_id).strip()))
    except ValueError:
        return worker_id


def _network_contains_subject(network_text: str, ip_subject: str) -> bool:
    network = ipaddress.ip_network(network_text)
    if "/" in ip_subject:
        subject_network = ipaddress.ip_network(ip_subject)
        if subject_network.version != network.version:
            return False
        return subject_network.subnet_of(network)  # type: ignore[arg-type]
    subject_address = ipaddress.ip_address(ip_subject)
    if subject_address.version != network.version:
        return False
    return subject_address in network


def _is_subject_allowed(allowed_networks: Sequence[str], ip_subject: str | None) -> bool:
    """Return whether the request's IP subject is inside one of the allowed networks.

    An IPv6 subject is a /64 network, so it is allowed only when the whole /64 is inside an allowed network. A request
    without an IP subject (a free-text proxy origin) is not allowed by any allowlist.
    """
    if ip_subject is None:
        return False
    return any(_network_contains_subject(network_text, ip_subject) for network_text in allowed_networks)


_CLEARABLE_POLICY_FIELDS: frozenset[str] = frozenset({"allowed_models", "allowed_networks", "allowed_workers"})
"""The policy fields that an explicit null clears. A null in any other policy field counts as not sent."""

_ModelName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=SharedKeyLimits.MAX_MODEL_NAME_CHARACTERS),
]


class SharedKeyPolicyInput(BaseModel):
    """Represents the policy fields that an owner sent when creating or updating a shared key.

    A field left out of the request is not in ``model_fields_set``, so an update changes only the fields sent. Repeated
    entries are kept once, in the order sent. Model names are kept as typed, because the model reference changes over
    time and a key can be prepared for a model before workers serve it.
    """

    model_config = ConfigDict(frozen=True, extra="ignore", use_attribute_docstrings=True)

    scopes: list[SharedKeyScope] | None = None
    """The request types that the key may submit. At least one."""
    roles: list[UserRoleTypes] | None = None
    """The owner roles granted to the key. The owner must hold each of them."""
    allowed_models: list[_ModelName] | None = None
    """The models that the key may request. An explicit null allows any model."""
    max_concurrency: int | None = None
    """The most generations allowed to wait under the key, or -1 when only the owner's limit applies."""
    allowed_networks: list[str] | None = None
    """The CIDR ranges that the key may be used from, normalized. An explicit null allows any network."""
    allowed_workers: list[str] | None = None
    """The IDs of the workers that may serve the key's requests, normalized. An explicit null allows any worker."""
    status: SharedKeyStatus | None = None
    """The key's new status. The owner may set only ``OWNER_SETTABLE_STATUSES``."""

    @model_validator(mode="before")
    @classmethod
    def _drop_unclearable_nulls(cls, data: Any) -> Any:
        # Match reqparse's handling of null as a missing value. For allowlists, null clears the list.
        if not isinstance(data, dict):
            return data
        return {name: value for name, value in data.items() if value is not None or name in _CLEARABLE_POLICY_FIELDS}

    @field_validator("scopes")
    @classmethod
    def _check_scopes(cls, scopes: list[SharedKeyScope] | None) -> list[SharedKeyScope] | None:
        if scopes is not None and not scopes:
            raise ValueError("A shared key needs at least one scope")
        return None if scopes is None else list(dict.fromkeys(scopes))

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

    @field_validator("allowed_models")
    @classmethod
    def _check_models(cls, models: list[str] | None) -> list[str] | None:
        if models is None:
            return None
        if not models:
            raise ValueError("allowed_models cannot be empty. Send null to clear the model allowlist")
        if len(models) > SharedKeyLimits.MAX_ALLOWED_MODELS:
            raise ValueError(f"A shared key can allow at most {SharedKeyLimits.MAX_ALLOWED_MODELS} models")
        return list(dict.fromkeys(models))

    @field_validator("max_concurrency")
    @classmethod
    def _check_concurrency(cls, max_concurrency: int | None) -> int | None:
        if max_concurrency is None or max_concurrency == SharedKeyLimits.UNLIMITED:
            return max_concurrency
        if not 1 <= max_concurrency <= SharedKeyLimits.MAX_CONCURRENCY:
            raise ValueError(f"max_concurrency must be -1 or between 1 and {SharedKeyLimits.MAX_CONCURRENCY}")
        return max_concurrency

    @field_validator("allowed_networks")
    @classmethod
    def _check_networks(cls, networks: list[str] | None) -> list[str] | None:
        if networks is None:
            return None
        if not networks:
            raise ValueError("allowed_networks cannot be empty. Send null to clear the network allowlist")
        return normalize_networks(networks)

    @field_validator("allowed_workers")
    @classmethod
    def _check_workers(cls, worker_ids: list[str] | None) -> list[str] | None:
        if worker_ids is None:
            return None
        if not worker_ids:
            raise ValueError("allowed_workers cannot be empty. Send null to clear the worker allowlist")
        return normalize_worker_ids(worker_ids)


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


def check_owner_policy(policy: SharedKeyPolicyInput, *, owner: User, current_status: SharedKeyStatus | None) -> None:
    """Check whether the owner may grant the requested roles or set the requested status.

    Args:
        policy: The policy fields sent by the owner.
        owner: The key's owner.
        current_status: The key's status, or None when the key is being created.

    Raises:
        e.Forbidden: The owner tried to grant a role they do not hold, to set a status reserved for moderators, or to
            lift a moderator's suspension.
    """
    if policy.roles is not None:
        missing_roles = set(policy.roles) - owner_grantable_roles(owner)
        if missing_roles:
            missing_text = ", ".join(sorted(missing_roles))
            raise e.Forbidden(
                f"Your account cannot grant these roles to a shared key: {missing_text}.",
                rc="SharedKeyRoleNotHeld",
            )
    if policy.status is None:
        return
    if policy.status not in OWNER_SETTABLE_STATUSES:
        raise e.Forbidden("Only a moderator can set this status.", rc="SharedKeyStatusForbidden")
    if current_status is SharedKeyStatus.SUSPENDED_BY_MODERATOR and policy.status is not current_status:
        raise e.Forbidden(
            "A moderator suspended this shared key. Contact the moderators to request reactivation.",
            rc="SharedKeyModeratorSuspension",
        )


def refuse_sharedkey_request(message: str, refusal: SharedKeyRefusal) -> e.Forbidden:
    """Create the exception for a request refused by a shared key's policy.

    The refusal is counted by [`record_sharedkey_refusal`][horde.access_control.record_sharedkey_refusal] when the
    exception reaches the client. A refusal by a style's key does not reach the client, because the caller's key then
    pays for the request.

    Args:
        message: The message for the client.
        refusal: The refusal's return code.

    Returns:
        The exception, with the refusal as its return code.
    """
    return e.Forbidden(message, rc=refusal.value)


def record_sharedkey_refusal(error: e.Forbidden) -> None:
    """Count a request refused by a shared key's policy. Other refusals are not counted.

    Args:
        error: The refusal returned to the client.
    """
    if error.rc in SharedKeyRefusal:
        sharedkey_refusals.add(1, {"horde.rc": error.rc})


def check_sharedkey_access(
    sharedkey: UserSharedKey,
    *,
    gentype: str,
    models: Sequence[str],
    style_chose_models: bool,
    ip_subject: str | None,
    via_style: bool,
) -> None:
    """Refuse a request that the key's scopes, network allowlist or model allowlist does not allow.

    The key's status is checked before this, by ``UserSharedKey.is_valid``. The model allowlist is skipped when the
    key was supplied by its style and the models were taken from that style, because the style's owner chose those
    models, as for the per-job size limits. The scopes and network allowlist always apply. The worker allowlist is
    applied by [`resolve_sharedkey_workers`][horde.access_control.resolve_sharedkey_workers], because the result depends
    on which of the key's workers still exist, and only the database holds that.

    Args:
        sharedkey: The key used for the request.
        gentype: The ``GenerateTemplate.gentype`` of the request.
        models: The models the request will run on, after any style was applied.
        style_chose_models: Whether the request's models were taken from its style rather than from the request.
        ip_subject: The request's IP subject (``CounterMeasures.ip_subject``), or None when the origin was not an
            address.
        via_style: Whether the key was supplied by the request's style rather than by the caller.

    Raises:
        e.Forbidden: The policy does not allow the request. The return code is a
            [`SharedKeyRefusal`][horde.access_control.SharedKeyRefusal] value.
    """
    required_scope = GENTYPE_SCOPES.get(gentype)
    if required_scope is None or required_scope not in sharedkey.get_scopes():
        raise refuse_sharedkey_request(
            f"This shared key cannot be used for {gentype} requests.",
            SharedKeyRefusal.SCOPE_DENIED,
        )
    allowed_networks = sharedkey.get_allowed_networks()
    if allowed_networks is not None and not _is_subject_allowed(allowed_networks, ip_subject):
        raise refuse_sharedkey_request("This shared key cannot be used from your network.", SharedKeyRefusal.NETWORK_DENIED)
    allowed_models = sharedkey.get_allowed_models()
    models_chosen_by_style_owner = via_style and style_chose_models
    if models_chosen_by_style_owner or allowed_models is None:
        return
    denied_models = [model_name for model_name in models if model_name not in allowed_models]
    if denied_models:
        raise refuse_sharedkey_request(
            f"This shared key cannot be used with these models: {', '.join(denied_models)}.",
            SharedKeyRefusal.MODEL_DENIED,
        )


def resolve_sharedkey_workers(
    available_worker_ids: Sequence[str],
    *,
    requested_worker_ids: Sequence[str],
    worker_blacklist: bool,
) -> list[str]:
    """Return the worker allowlist of a request made with a key that limits its workers.

    A request can only narrow the key's list. A request that does not list any worker gets the key's workers. A
    request that lists workers keeps its list, and every listed worker must be one of the key's workers that still
    exist. A request that lists workers as a denylist is refused. The result is always an allowlist, so the caller
    stores it with the blacklist flag off, even when the request set the flag without listing any worker.

    Args:
        available_worker_ids: The key's allowed workers that still exist, in canonical form.
        requested_worker_ids: The workers listed by the request.
        worker_blacklist: Whether the request's list is a denylist.

    Returns:
        The worker IDs that may serve the request, in canonical form.

    Raises:
        e.Forbidden: With ``SharedKeyWorkerDenied``, when the request lists workers as a denylist, when it lists a
            worker outside the key's remaining workers, or when none of the key's workers exist any more.
    """
    requested_ids = [_comparable_worker_id(worker_id) for worker_id in requested_worker_ids]
    if requested_ids and worker_blacklist:
        raise refuse_sharedkey_request(
            "This shared key is limited to a list of workers, so it cannot be used with a worker denylist. "
            "List the workers you want to use from the allowlist, or omit the worker list.",
            SharedKeyRefusal.WORKER_DENIED,
        )
    if requested_ids:
        outside_ids = [worker_id for worker_id in requested_ids if worker_id not in available_worker_ids]
        if outside_ids:
            raise refuse_sharedkey_request(
                f"This shared key cannot be used with these workers: {', '.join(outside_ids)}.",
                SharedKeyRefusal.WORKER_DENIED,
            )
        return list(dict.fromkeys(requested_ids))
    if not available_worker_ids:
        raise refuse_sharedkey_request(
            "The workers allowed for this shared key have been deleted.",
            SharedKeyRefusal.WORKER_DENIED,
        )
    return list(available_worker_ids)
