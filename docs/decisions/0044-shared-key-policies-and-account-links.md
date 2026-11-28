---
status: proposed
date: 2026-11-25
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Shared key policies and network-based account links

## Context and Problem Statement

A shared key lets an account spend its kudos and priority without handing out its personal API key. Before this
record, a request made with a shared key ran as the owner in every respect except the per-job size limits and the
key's kudos budget.

- A trusted owner's key let anyone disable batching and skip the raid-mode VPN check.
- A moderator owner's key exempted the holder from the IP timeout that a filtered prompt causes.
- A service account's key let the holder set `proxied_account`.

An owner could not limit a key to one kind of request, one model or one network, and could not stop a leaked key
except by deleting it. Moderators could act only on the owner account. That punished an owner whose key leaked, and
the people using the key were not affected.

The IP protections acted on one address at a time, and accounts were not connected to each other. The owner of a
flagged account could register again from the same network. One person could also register many pseudonymous
accounts, collect kudos on each and transfer the kudos to one main account.

Shared key policy needs to limit delegated permissions. Network-based account links need to support moderation
without storing addresses in the link table.

## Decision Drivers

- A delegated credential does not get more rights than its owner holds, and loses a right when the owner loses it.
- Restrictions are always inherited from the owner. Allowances are granted to the key one at a time.
- Keys in use on the day of the deploy keep working without the owner doing anything.
- Link records store network pseudonyms for 30 days. Only moderators can list the links.
- Shared networks (schools, households, carrier-grade NAT) are common, so a link is evidence for a person to weigh.
  A shared network does not establish common ownership.
- Registration and transfers can proceed without moderator intervention.
- Generation link updates use one Redis call to check the hourly write limit.

## Considered Options

- Keep shared keys as owner proxies and rely on deleting leaked keys
- Copy the owner's roles onto each key at creation
- Refuse linked transfers and pseudonymous registrations on flagged networks until a moderator clears them
- Intersect the owner's current roles with a per-key grant, and link accounts by HMAC pseudonym

## Decision Outcome

Chosen option: "Intersect the owner's current roles with a per-key grant, and link accounts by HMAC pseudonym".

**Effective roles.** A shared key grant applies only while the owner remains eligible for the corresponding
permissions. The grantable roles are `trusted` and `education`, and a policy that grants any other role is refused.
The `trusted` grant also controls supporter allowances. A request through a shared key does not act with the
moderator, special or service role. It does not get the moderator exemptions, it cannot use special models or the
`special` payload, and it cannot set `proxied_account`. A service account exists to set `proxied_account` for the
users of its own service, and the special role serves a single narrow use, so neither is grantable to a shared key.
Account restrictions apply to all of the account's keys. `RequestPrincipal` checks effective roles.

**Owner policy.** The owner can set these limits on a key:

- request types (`scopes`)
- models (`allowed_models`)
- a number of waiting generations (`max_concurrency`)
- CIDR ranges (`allowed_networks`)
- workers (`allowed_workers`)

The worker allowlist becomes the worker list of each request made with the key. A request can only narrow it, so a
request that lists workers as a denylist is refused. A worker deleted after the owner set the list is dropped from it.
The model allowlist supplies the models for a text request without models. An image request without models
uses the default model, which must be on the allowlist. The concurrency limit counts the same requests as the account's concurrency limit, which are the key's
requests in the live queue.

The owner can suspend and reactivate a key. The concurrency limit does not apply to a key bound to a style. The model
allowlist does not apply to such a key when the style supplied the request's models, because the style's owner chose
them. Every other limit applies, including the worker allowlist, because a style does not choose workers. When a
style's key does not allow a request, the request runs on the caller's key.

**Filtered prompts and moderator suspension.** A filtered prompt through a key emits the
`horde.sharedkey.filtered_prompt` event with the key and owner IDs, and the holder's address is timed out as before.
The key stays usable. The owner's account does not get a suspicion for the prompt. A moderator can suspend a key with a reason, and only a moderator can lift it. The key stores the latest
reason and the time of the change, and each suspension or reactivation emits the `horde.sharedkey.status_changed`
event with the actor and both statuses.

**Existing keys.** Every key has a role list and a scope list, and neither is null. The migration gives each key that
exists when it runs both scopes. It gives such a key the `trusted` role when the owner holds the trusted role in
`user_roles`, and does not give it any other role. The supporter caches are not stored in the database, so the
migration decides from the stored role only. A key created without a role list gets both scopes and the `trusted` role
when its owner may grant it, and does not get any other role. Other NULL or -1 policy values mean that the limit is not
set.

**Account links.** A registered account using its personal key is recorded against the HMAC pseudonym of its network (an
IPv4 address or an IPv6 /64), the same pseudonym that prompt evidence uses. Each account has one row per network.
Registration, a key reset on the register page and a kudos transfer update the row. Generation updates it at most once
per account, network and hour, and does not update it when Redis is unavailable. Requests with the anonymous key, shared
keys and service accounts are not recorded. Links expire after 30 days. Two accounts that share a pseudonym in that window are linked. The policies use these links as follows.

- A kudos transfer between linked accounts goes through. It emits the `horde.account_links.linked_transfer` event with
  the account IDs and the amount, unless the sender is trusted or the receiver is an education account.
  `horde.kudos.transfers` counts every completed transfer by link status. A retried transfer with
  the same idempotency key is not reported again.
- A style surcharge paid to a linked style author emits `horde.account_links.linked_transfer` with the policy
  `style_surcharge`. A generation for a registered account, completed by a worker whose owner is on the requester's
  network, emits `horde.account_links.shared_network_generation`. Neither is refused.
- Two network signals raise the reCAPTCHA v3 score needed by a pseudonymous registration: a flagged account or two
  deleted accounts on the network, and three pseudonymous accounts created in the last day and seen on the network. One
  deleted account is not a signal, because owners also delete their own accounts. The score is then
  `RECAPTCHA_LINKED_NETWORK_MIN_SCORE` (default 0.7) instead of `RECAPTCHA_MIN_SCORE` (default 0.5). A registrant
  below it gets the form again with a 403 and can register with OAuth. When Google cannot be reached, the form is
  shown again with a 503. Without reCAPTCHA, the registration is allowed. A new account on a network with the first
  signal gets the `LINKED_TO_RESTRICTED_ACCOUNT` suspicion, whether it registered pseudonymously or with OAuth. Each of
  these registrations emits the
  `horde.account_links.registration_signals` event, which does not include an address.
- Moderators can list an account's networks and the other accounts on each, or the accounts on one pseudonym.

### Consequences

- Good: A stranger with a key does not get the owner's moderator, special or service allowances, and gets the owner's
  trusted and education allowances only when the owner granted them to the key.
- Good: An owner can bind a key to an integration's servers, a model and a concurrency limit, which limits the cost of a
  leak.
- Good: The filtered prompts sent through a leaked key are reported for the key, and its owner keeps the account.
- Good: A person on a school or carrier network can register and transfer kudos without a moderator.
- Good: Ban evasion from the same network needs a high reCAPTCHA score or an OAuth identity, and moderators can read
  the events whenever they choose.
- Good: The metrics show the share of transfer volume between linked accounts, and whether reCAPTCHA runs at all.
- Good: The account link table stores pseudonyms. Moderators move between prompt evidence and account links with one value.
- Bad: A farm on one network can still move its kudos to a main account. Eligible transfers are reported and can proceed.
- Bad: Without reCAPTCHA, a pseudonymous registration from a network with review signals is not held to a higher score. It is allowed and reported.
- Bad: The concurrency limit is checked before the request is stored, so concurrent requests can each pass and
  overshoot it by the number in flight.
- Bad: Links are not recorded on a deployment without a real `secret_key`, and every link rule then allows the action.
- Bad: A service or special account cannot give a shared key its service or special allowances. An integration that
  sets `proxied_account` or sends the `special` payload uses the account's personal key.
- Bad: An existing key loses the special and service allowances of its owner, and loses the education allowances until
  the owner grants them. The existing key of a supporter who is not a trusted user loses the trusted allowances until
  the owner grants them.
- Bad: The database does not keep a key's history. A key stores only its latest status reason, and the status events
  are kept as long as the structured logs.

## Pros and Cons of the Options

### Keep shared keys as owner proxies and rely on deleting leaked keys

- Good: The schema and the request path stay as they are.
- Bad: The moderator and service delegation stays, and deleting a leaked key breaks the legitimate integration with it.

### Copy the owner's roles onto each key at creation

- Good: One lookup on the request path.
- Bad: A key keeps a role after its owner loses it, which is the escalation ruled out by the decision drivers.

### Refuse linked transfers and pseudonymous registrations on flagged networks until a moderator clears them

- Good: A farm on one network cannot cash out, and ban evasion from the same network needs an OAuth identity.
- Bad: Households, schools and carrier networks are refused, and each one needs a volunteer moderator to clear it.
- Bad: A Discord notice for each OAuth registration on a flagged network is work for moderators, and a Discord
  message cannot be redacted later.

## Confirmation

`tests/unit/test_access_control.py` covers the role intersection, policy validation, network matching and the
suspension check. `tests/integration/test_sharedkey_access.py` covers the owner, holder and moderator behavior through
the API, including style keys and filtered prompts. `tests/integration/test_account_links.py`
covers transfers, registration with and without reCAPTCHA, the moderator listing and the requests that are not
recorded. `tests/unit/test_recaptcha.py` covers the score and action checks, the thresholds and an outage at Google.
`tests/integration/test_access_control_migration.py` applies the migration twice over pre-6.1.0 keys of a trusted and an
untrusted owner and compares its schema with the ORM's. `tests/stress/locustfile_access_control.py` checks the
concurrency limit under load, and that a transfer between linked accounts is not refused.

## More Information

The events, metrics and settings are listed in the
[shared keys and account links reference](../reference/shared_keys_and_account_links.md). The metrics do not have an
account, key or address attribute. The moderator endpoints are listed in the
[moderation operations reference](../reference/moderation_operations.md).
