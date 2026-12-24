# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Identify the person behind a request, so that countermeasures apply to that person.

Many people send requests through one service account or with one shared key. A countermeasure against the account
would apply to all of them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from horde import exceptions as e
from horde.classes.base.proxied_account import ProxiedAccountRestriction, RestrictionLevel
from horde.countermeasures import PROXIED_ACCOUNT_PREFIX, CounterMeasures
from horde.discord import describe_moderation_event, send_problem_user_notification

__all__ = [
    "BLOCKED_REFUSALS_WINDOW",
    "EndUser",
    "ServiceNoticeThresholds",
    "blocked_refusals_key",
    "proxied_account_timeout_key",
]

BLOCKED_REFUSALS_WINDOW: timedelta = timedelta(days=1)
"""How long the count of a blocked person's refused requests is kept. It shows whether the service still sends them."""


def proxied_account_timeout_key(service_account_id: int | None, proxied_account: str) -> str:
    """Return the key that is used for one user of a service in place of an address."""
    return f"{PROXIED_ACCOUNT_PREFIX}{service_account_id}:{proxied_account}"


def blocked_refusals_key(restriction_id: int) -> str:
    """Return the key of the counter of refused requests for the person blocked by the restriction."""
    return f"blocked_refusals:{restriction_id}"


class ServiceNoticeThresholds:
    """Group the counts of rejected prompts at which moderators get a notice about a service or an owner's shared keys."""

    USER_REJECTIONS: int = 3
    """One user's rejections in an hour. A single one is common among honest users, and a persistent user reaches only a
    few because of timeouts."""
    REJECTED_USERS: int = 25
    """Different users with a rejection in an hour. Timeouts and notices about one user do not apply to a service that sends
    a new ID with each request, or to a person who changes address while using a shared key. This count detects both. A
    large service, or keys held by many people, can also reach it with honest users."""
    SERVICE_NOTICE_INTERVAL: timedelta = timedelta(days=1)
    """How long the notice about a whole service, or about all of an owner's shared keys, is muted after it was sent."""


@dataclass(frozen=True, kw_only=True)
class EndUser:
    """Represents the person behind a request.

    A service sends requests for many such people, and many people can hold one shared key.
    """

    address: str
    """The request's origin, which is an address or any text that a service forwarded."""
    forwarded: bool
    """Whether a service forwarded ``address``. Otherwise it is the address of the connection."""
    service_account_id: int | None = None
    """The service account that sent the request or forwarded its address, or None for a request without a service."""
    proxied_account: str | None = None
    """The service's ID for the person."""
    sharedkey_owner_id: int | None = None
    """The owner of the shared key used to send the request, or None for a request without a shared key."""
    restriction: ProxiedAccountRestriction | None = None
    """The moderators' restriction on the person, if any."""

    @property
    def is_flagged(self) -> bool:
        """Return whether moderators flagged the person."""
        return self.restriction is not None and self.restriction.level == RestrictionLevel.FLAGGED

    def check_block(self) -> None:
        """Refuse the request if moderators blocked the person, and count the refusal.

        Raises:
            e.Forbidden: The person is blocked.
        """
        if self.restriction is None or self.restriction.level != RestrictionLevel.BLOCKED:
            return
        CounterMeasures.count_in_window(blocked_refusals_key(self.restriction.id), BLOCKED_REFUSALS_WINDOW)
        raise e.Forbidden(
            message=(
                "The user in proxied_account has been blocked by the moderators. This does not affect the other users of the "
                "service. Please contact us on discord if you think this was an error."
            ),
            rc="ProxiedAccountBlocked",
        )

    @property
    def _account_key(self) -> str | None:
        return proxied_account_timeout_key(self.service_account_id, self.proxied_account) if self.proxied_account is not None else None

    @property
    def timeout_key(self) -> str:
        """Return the key of this person's timeout.

        It is the person's address when there is one. A service's own address, or a forwarded text such as "unknown", is
        shared by many people, so the ``proxied_account`` is used in its place. Without a ``proxied_account``, the key of a
        forwarded text includes the service account, because other services can forward the same text.
        """
        if self.forwarded and CounterMeasures.ip_subject(self.address) is not None:
            return self.address
        if self._account_key is not None:
            return self._account_key
        return f"forwarded_text:{self.service_account_id}:{self.address}" if self.forwarded else self.address

    def check_timeout(self) -> None:
        """Refuse the request while the person, or the address of the connection, is in timeout.

        Raises:
            e.TimeoutIP: With ``TimeoutProxiedAccount`` when the timeout applies to the ``proxied_account``.
        """
        timeout = CounterMeasures.retrieve_timeout(self.timeout_key)
        if timeout and self.timeout_key == self._account_key:
            raise e.TimeoutIP(self.address, timeout, rc="TimeoutProxiedAccount", subject="the user in proxied_account")
        # A request that is not forwarded comes from the address of the connection, which can have a separate timeout.
        if not timeout and not self.forwarded and self.timeout_key != self.address:
            timeout = CounterMeasures.retrieve_timeout(self.address)
        if timeout:
            raise e.TimeoutIP(self.address, timeout)

    @property
    def has_rejection_notices(self) -> bool:
        """Return whether ``report_rejection`` counts the person's rejected prompts and sends the notices about them."""
        return self.service_account_id is not None or self.sharedkey_owner_id is not None

    def report_rejection(self, event_id: int | None) -> None:
        """Count a rejected prompt sent through a service or with a shared key, and send moderators the notices that are due.

        A service's users are counted for the service. The holders of shared keys are counted for the owner of the keys and
        told apart by address, so that a new key does not start a new count. A request with a shared key that also came
        through a service is counted for the service, which identifies the person more closely.

        Args:
            event_id: The evidence event of the rejection, or None when its write failed.
        """
        if self.service_account_id is not None:
            counted_for, source = str(self.service_account_id), f"service account #{self.service_account_id}"
            many_users = (
                "This can be normal for a large service. It also happens when a service sends a new ID with each request, "
                "and timeouts then do not work."
            )
        elif self.sharedkey_owner_id is not None:
            counted_for = f"sharedkey_owner:{self.sharedkey_owner_id}"
            source = f"the shared keys of account #{self.sharedkey_owner_id}"
            many_users = (
                "This can be normal for keys that many people hold. It also happens when one person changes address, "
                "and timeouts then do not work."
            )
        else:
            return
        ip_subject = CounterMeasures.ip_subject(self.address)
        identity = self._account_key or f"{counted_for}:{ip_subject or self.address}"
        rejection_count = CounterMeasures.count_in_window(f"service_user_rejections:{identity}")
        if rejection_count == ServiceNoticeThresholds.USER_REJECTIONS:
            finding = f"{self._describe(ip_subject)} had {rejection_count} rejected prompts in the past hour."
            self._notify(source, finding, event_id)
        if rejection_count != 1:
            return
        # Each user is counted once an hour, at the user's first rejection.
        user_count = CounterMeasures.count_in_window(f"service_rejected_users:{counted_for}")
        notice_key = f"service_notice:{counted_for}"
        if (
            user_count == ServiceNoticeThresholds.REJECTED_USERS
            and CounterMeasures.count_in_window(notice_key, ServiceNoticeThresholds.SERVICE_NOTICE_INTERVAL) == 1
        ):
            self._notify(source, f"{user_count} different users had rejected prompts in the past hour. {many_users}", event_id)

    def _describe(self, ip_subject: str | None) -> str:
        """Return a pseudonym, because a Discord message is kept longer than the evidence."""
        if self.proxied_account is not None and self.service_account_id is not None:
            kind, pseudonym = "Proxied account", CounterMeasures.proxied_account_key(self.service_account_id, self.proxied_account)
        else:
            kind, pseudonym = "IP subject", CounterMeasures.ip_subject_key(ip_subject)
        return f"{kind} {pseudonym[:12]}" if pseudonym else "One user"

    def _notify(self, source: str, finding: str, event_id: int | None) -> None:
        lines = [f"Rejected prompts through {source}", finding, *describe_moderation_event(event_id)]
        if self.restriction is not None:
            lines.append(f"The latest user is already {self.restriction.level} (restriction {self.restriction.id}).")
        send_problem_user_notification("\n".join(lines))
