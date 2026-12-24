---
status: proposed
date: 2026-12-22
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Restrict single users of a service

## Context and Problem Statement

A service account sends requests for many people and identifies each one with `proxied_account`. Timeouts, notices and
evidence apply to the single user, but a moderator's flag applies only to an account. Acting on one abusive user means asking
the operator to act, or flagging the service and all of its users. Keeping the evidence of that user has the same problem,
because [ADR 0015](0015-tiered-moderation-evidence-retention.md) holds evidence by note or by account.

## Decision Drivers

- The consequences of abuse fall on the user and not on the service or its other users.
- A moderator makes each decision, and earlier decisions stay visible.
- Sending requests through a service does not give anyone an advantage.
- Identifying data is removed when it does not have a current purpose.

## Considered Options

- A log of moderator decisions about pairs of a service account and a `proxied_account`
- One row per restriction, updated when it is lifted
- An account row for each proxied user

## Decision Outcome

Chosen option: "A log of moderator decisions about pairs of a service account and a `proxied_account`".

**Decisions.** Each decision is a row with the level `flagged`, `blocked` or `none`, a reason and the moderator. The user's
newest row applies, so setting, changing and lifting a restriction are the same operation, and the history does not need
another table. `none` also ends the user's timeout.

**Levels.** A block refuses the user's image and text requests. A flag filters the user's image prompts and gives the user's
requests the priority -100, whichever account pays. The priority of a flagged account is its kudos divided by 1,000. A
service's user does not have separate kudos, so the same rule would use the service's kudos and put a flagged user of a
wealthy service ahead of most accounts. A flag does not filter text prompts, because the filter is made for image prompts
and makes text unusable.

**Evidence.** A restriction of either level is moderation action under ADR 0015, for the events and worker reports of that
user only. Once a user is not restricted, retention clears the `proxied_account` of decisions older than the evidence ceiling.
An HMAC of the service and the ID stays, so the decisions can still be found by a search for the ID.

**Visibility.** Each decision emits an event. The service is not notified, but the refusal of a blocked user's request
states that the user is blocked. Moderators see whether a service still sends a blocked user's requests.

### Consequences

- Good: One user can be restricted without affecting the service or its other users.
- Good: A decision applies to the next request in every process, at the cost of one indexed lookup for requests with a
  `proxied_account`.
- Bad: The Horde cannot check a `proxied_account`, so a person with a new ID is not restricted.
- Bad: Chat requests do not accept `proxied_account`, so a restriction does not cover them.
- Bad: A restricted user's records are kept until the restriction is lifted, and the keyed hash is kept indefinitely.

## Pros and Cons of the Options

### One row per restriction, updated when it is lifted

- Good: The active restrictions are the rows that are not lifted.
- Bad: Changing a level has to close one row and open another, and concurrent changes need a unique index and an error.

### An account row for each proxied user

- Good: Flags, suspicions and retention work without new code.
- Bad: Kudos, keys and login would exist for people who do not have an account, and a service creates rows without limit.

## More Information

This record amends the definition of moderation action in [ADR 0015](0015-tiered-moderation-evidence-retention.md). The
[moderation operations reference](../reference/moderation_operations.md#restrictions-on-a-services-user) describes the API.
`tests/integration/test_proxied_account_restrictions.py` covers the behavior.
