# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Requester balances on either side of the upfront kudos balance rule, for each account's minimum kudos.

A positive balance covers a request when the balance less the account's minimum kudos is at least the request's
kudos. The balances are derived from the minimums on `User`, so the tests keep their boundary cases when a minimum
changes.
"""

from __future__ import annotations

from horde.classes.base.user import User

ACCOUNT_MIN_KUDOS: tuple[int, ...] = (User.ANONYMOUS_MIN_KUDOS, User.PSEUDONYMOUS_MIN_KUDOS, User.REGISTERED_MIN_KUDOS)
"""The minimum kudos of each kind of account."""


def balances_around_covering_balances(request_kudos: int) -> list[int]:
    """Return, for each account's minimum kudos, the balance that just covers ``request_kudos`` and its neighbours.

    Args:
        request_kudos: The kudos of the request in the test.

    Returns:
        The balances one below, at and one above each covering balance, sorted and without duplicates.
    """
    balances: set[int] = set()
    for min_kudos in ACCOUNT_MIN_KUDOS:
        covering_balance = request_kudos + min_kudos
        balances.update((covering_balance - 1, covering_balance, covering_balance + 1))
    return sorted(balances)
