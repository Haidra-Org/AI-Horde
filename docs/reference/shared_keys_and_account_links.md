---
title: "Shared keys and account links reference"
summary: "Shared key permissions and limits, network link records, and the registration and reporting policies that use them."
topics: [moderation, operations, kudos]
order: 66
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Shared keys and account links reference

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [kudos](../topics.md#kudos), [moderation](../topics.md#moderation), [operations](../topics.md#operations)
<!-- END GENERATED: topics -->

Shared key policies define which permissions and limits apply to a generation request. Account links record when
registered accounts use the same network in a 30-day window. The Horde uses these links in moderation reports and
may require a higher reCAPTCHA v3 score for pseudonymous registration.

The reasons for the design are in [Shared keys and linked accounts](../explanation/shared_keys_and_linked_accounts.md)
and [ADR 0044](../decisions/0044-shared-key-policies-and-account-links.md). The moderator endpoints are listed in the
[moderation operations reference](moderation_operations.md#shared-keys), and the review procedure is in
[Review linked accounts and registration signals](../how-to/review_linked_accounts.md).

## Code map

| Concept | File | Symbol |
| --- | --- | --- |
| Effective roles of a request | `horde/access_control.py` | `RequestPrincipal` |
| Policy validation | `horde/access_control.py` | `SharedKeyPolicyInput`, `parse_policy_input`, `check_owner_policy` |
| Per-request policy check | `horde/access_control.py` | `check_sharedkey_access`, `resolve_sharedkey_workers` |
| Refusal and its count | `horde/access_control.py` | `refuse_sharedkey_request`, `record_sharedkey_refusal` |
| Suspended key check | `horde/classes/base/user.py` | `UserSharedKey.is_valid` |
| Account lookup with a shared key | `horde/apis/v2/base.py` | `FindUser.get_sharedkey_lookup_details` |
| Policy check on generation requests | `horde/apis/v2/base.py` | `GenerateTemplate._check_sharedkey_access` |
| Policy updates and status changes | `horde/database/sharedkeys.py` | `apply_policy_update`, `change_sharedkey_status` |
| Filtered prompt report | `horde/database/sharedkeys.py` | `report_sharedkey_filtered_prompt` |
| Link rows | `horde/classes/base/account_link.py` | `IpSubjectAccountLink` |
| Recording a link | `horde/account_links.py` | `record_account_link` |
| Transfer assessment and report | `horde/account_links.py` | `assess_linked_transfer`, `report_linked_transfer` |
| Style surcharge report | `horde/apis/v2/base.py` | `GenerateTemplate.report_linked_style_surcharge` |
| Shared-network generation report | `horde/account_links.py` | `report_shared_network_generation` |
| Registration policies and report | `horde/account_links.py` | `evaluate_registration`, `report_registration` |
| reCAPTCHA verification | `horde/recaptcha.py` | `verify_registration_token` |
| Register page | `horde/routes.py` | `register` |
| Kudos transfer with link status | `horde/database/functions.py` | `transfer_kudos` |
| Retention job | `horde/database/threads.py` | `purge_account_links` |
| Moderator endpoints | `horde/apis/v2/moderation.py` | `OperationsSharedKey`, `OperationsAccountLinks` |
| Metrics | `horde/metrics.py` | `account_links_decisions`, `kudos_transfers_completed`, `recaptcha_verifications` |

## Shared keys

### Effective roles

The `roles` list grants permissions to requests made with the shared key. Each grant applies only while the
owner remains eligible for the permission.

| Role | Allowance through a key |
| --- | --- |
| `trusted` | Batching control, extra source images, the 25 MiB total for chat images instead of 5 MiB, and a bypass of the raid-mode network check. A [trusted user or a current financial supporter](service_limits.md#trust-moderation-and-retained-history) may grant it. The rate-limit exemption also requires the trusted account role. |
| `education` | The replacement filter and the rate-limit allowlist |

Only eligible owners can grant a role. An ineligible grant returns `403 SharedKeyRoleNotHeld`. A grant of any other
role, including `moderator`, `special` and `service`, returns `400 InvalidSharedKeyPolicy`. A request made with a
shared key does not act with the moderator, special or service role. It does not get the moderator exemptions, it
cannot use special models or the `special` payload, and it cannot set
[`proxied_account`](service_accounts.md#proxied_account). The owner's account
restrictions still apply, including the SFW and trusted-worker requirements for education accounts.

A key created without `roles` gets both scopes and the `trusted` role when the owner may grant it. Otherwise it
gets an empty role list. An update without `roles` keeps the key's roles. The owner grants `education`, or removes
`trusted`, by sending `roles`.

The 6.1.0 migration gives every existing key both scopes. It gives an existing key the `trusted` role when the owner
holds the trusted account role, and does not give it any other role. The migration reads only the stored role, so the
existing key of a supporter who is not a trusted user does not get `trusted` until the owner grants it.

### Owner limits

The owner sets the limits with `PUT /api/v2/sharedkeys` or `PATCH /api/v2/sharedkeys/<id>`. Omitted fields keep their
values. Send null to clear `allowed_models`, `allowed_networks` or `allowed_workers`. Null is ignored for the other
policy fields. Invalid policy values return `400 InvalidSharedKeyPolicy`. A request outside a key's limits returns
`403` with the corresponding code below.

| Field | Values | Refusal |
| --- | --- | --- |
| `scopes` | `image_generation`, `text_generation` (both by default). `text_generation` includes chat requests. | `SharedKeyScopeDenied` |
| `allowed_models` | Up to 100 model names, or unset for any model | `SharedKeyModelDenied` |
| `max_concurrency` | 1 to 500 waiting generations, or -1 for no limit | `SharedKeyConcurrencyExceeded` |
| `allowed_networks` | Up to 20 CIDR ranges, or unset for any network | `SharedKeyNetworkDenied` |
| `allowed_workers` | Up to 20 worker IDs, or unset for any worker. Each listed worker must exist when the owner sets the list. | `SharedKeyWorkerDenied` |

`max_concurrency` counts the same requests as the account's concurrency limit. These are the key's requests in the
live queue, which are activated, not faulted and still have jobs to assign. The limit applies to the sum of their
remaining jobs.

The per-key concurrency limit does not apply when a style supplies the key. The model allowlist also does not
apply when that style supplies the models. If the style's key is suspended or another policy blocks the request,
the caller's key is used.

For a text request without models, the key's model allowlist supplies the models. An image request that does not list
models uses the default model `stable_diffusion`, so that model must be in the key's list.

The network allowlist uses the request's address. A request from a proxy with a [known passkey](service_accounts.md#proxy-passkey), such as the
OpenAI-compatible chat front, uses the end user's address in `Proxied-For`. Each end user behind the proxy is then
checked against the allowlist separately.

The worker allowlist is applied when the request is accepted, and the result is stored as the request's worker list.
A request can only narrow the key's list:

- A request that does not list workers gets the key's workers, stored as an allowlist. This also applies when the
  request sets `worker_blacklist` without listing a worker.
- A request that lists workers must list only the key's workers that still exist. A listed worker that does not exist
  is refused with `SharedKeyWorkerDenied`, like any other worker outside the key's list.
- A request that lists workers as a denylist (`worker_blacklist: true`) is refused with `SharedKeyWorkerDenied`.

A worker deleted after the owner set the list is dropped from it. The key refuses a request with
`SharedKeyWorkerDenied` when all of its workers have been deleted. When a style's key refuses a request, the caller's
key pays for it, and the request keeps the workers that the caller sent.

### Status and filtered prompts

| Status | Set by | Lifted by |
| --- | --- | --- |
| `active` | The owner or a moderator | |
| `suspended_by_owner` | The owner | The owner or a moderator |
| `suspended_by_moderator` | A moderator, with a reason | A moderator only (`403 SharedKeyModeratorSuspension` for the owner) |

A generation request using a suspended key directly returns `403 SharedKeySuspended`, before any other policy check.

Each status change stores its reason in `status_reason` and its time in `status_changed`, which only the owner and
moderators see. An owner's change clears the reason. A moderator's reason must have 1 to 255 characters after
surrounding whitespace is stripped, or the change returns `400 InvalidModerationNote`. Each change also emits the `horde.sharedkey.status_changed` event.
A key created with a status starts with it, and its creation does not emit the event.

When the prompt filter blocks a request sent with a shared key, the timeout applies to the request's address. The owner
does not get a suspicion for the prompt, because a key does not identify its holder. The key stays `active`. The
refusal is counted in `horde.sharedkey.filtered_prompts` and reported in the `horde.sharedkey.filtered_prompt` event.

Moderators get a notice at the third rejection from one address within an hour. They get another when 25 different
addresses had a rejection within an hour. That notice is sent at most once a day for each owner. Both counts include all of
the owner's keys, so a new key does not start a new count. These are the
[notices about a service's users](service_accounts.md#rejected-prompts), counted for the owner of the keys. A notice
shows the owner's account and a pseudonym of the address. It does not show the key, because a shared key's ID is a
credential. A moderator can then suspend the key.

A filtered prompt counts against the sender. If a style's key pays, that key is not reported and its owner does not get a
suspicion. If the sender used a personal key, the sender's account gets the suspicion, unless the request has a
[`proxied_account`](service_accounts.md#rejected-prompts). If the sender used a shared key, the prompt is reported for that
key. A filtered prompt from the owner's personal key is not reported for the owner's keys.

### Account lookup

`GET /v2/find_user` accepts a shared key in the `apikey` header and returns the public details of the key's owner.
The response differs from a lookup with the owner's personal API key in these ways:

| Field | Value for a shared key |
| --- | --- |
| `credential_type` | `shared_key`. A lookup with a personal API key returns `api_key`. |
| `username` | The owner's username, followed by ` (Shared Key)` or ` (Shared Key: <name>)` for a key with a name |
| `moderator`, `trusted`, `flagged`, `service`, `education`, `customizer` | `false`, regardless of the roles held by the owner or granted to the key |
| Fields shown only to the owner, such as `sharedkey_ids` and `contact` | Absent |

A client that authorizes a caller from these details must not accept a shared key as its owner. The role fields are
`false` for that reason, and `credential_type` states which kind of key was used. The
[roles granted to a key](#effective-roles) apply to generation requests and are not reported by the lookup.

A suspended or expired shared key returns `404 UserNotFound`, with the same body as an unknown key. A key without
kudos is still found. The lookup with a shared key is not cached, so a status change applies to the next lookup. The
error message does not quote the supplied key.

## Account links

### Link records

A registered account using its personal key is recorded against the pseudonym of its network. The pseudonym is the
`ip_subject_key` HMAC of an IPv4 address or an IPv6 /64, the same value that prompt evidence records. Each account has
one row per network, with `first_seen` and `last_seen`. These requests update the row:

- A submission of the register page, which creates an account or resets an existing account's key.
- An image or text generation request, at most once an hour for each account and network. The hourly limit is kept in
  Redis, so a generation does not update the row while Redis is unavailable. A failed write releases the hourly
  claim, so the next generation tries again.
- The sender's kudos transfer.

The Horde excludes shared key requests and requests from anonymous or service accounts. A private `secret_key`
is required to record network pseudonyms and apply account-link policies. `purge_account_links` deletes expired
rows in batches of 5000 once `last_seen` is older than 30 days.

Two accounts are linked while both have a row for the same pseudonym within the 30-day window.

### Kudos transfers

A transfer between linked accounts is not refused. After the kudos move, `assess_linked_transfer` gives the transfer
one link status, and `report_linked_transfer` reports it.

| Link status | Condition | Report |
| --- | --- | --- |
| `unlinked` | Same account, the anonymous account, or no shared network in the window | None |
| `exempt` | The sender is trusted, or the receiver is an education account | None |
| `linked` | None of the above | The `horde.account_links.linked_transfer` event, and `advisory` in `horde.account_links.decisions` |

A transfer to a shared key credits the key's owner, so the owner is the receiver in the assessment. A retry with the
same `Idempotency-Key` does not move kudos again, and it is not counted or reported again.

### Style surcharges

A request that uses another account's style pays the style's author a surcharge at activation. The surcharge is
assessed like a transfer from the requester to the author, and a linked pair is reported with `policy` set to
`style_surcharge`. The request is not affected.

### Generations on a shared network

When a generation is completed, the request's address is compared with the worker's latest address by network
pseudonym. A generation for another account on the worker's network is counted in
`horde.account_links.shared_network_generations`, by requester kind. A generation for a registered requester also emits
the `horde.account_links.shared_network_generation` event. A generation for the anonymous account does not emit it,
because the anonymous account does not identify anyone to review. A generation for the worker's owner is not reported. The comparison
uses two HMAC computations and does not query the database.

### Registration

When `RECAPTCHA_SECRET_KEY` is set, reCAPTCHA is checked first. A submission that does not pass shows the register form
again, with the submitted name and a message above the form. The account is not created.

| Outcome | Status | Message |
| --- | --- | --- |
| `missing_token` | 400 | Allow scripts on the page and try again |
| `failed`, `wrong_action` | 400 | Submit the form again |
| `low_score` (below `RECAPTCHA_MIN_SCORE`) | 400 | Try again |
| `unavailable` (the verification endpoint failed) | 503 | Try again in a few minutes |

On the pseudonymous form, the error points to the sign-in options. After reCAPTCHA passes, the registration
route checks the IP timeout. Raid mode blocks pseudonymous registration.

A pseudonymous registration then checks two signals on the network:

- `linked_to_restricted_account`: a flagged account, or two or more distinct deleted accounts, used the network within
  30 days. One deleted account is not a signal, because owners also delete their own accounts. An account that is both
  flagged and deleted counts as flagged.
- `registration_limit`: three pseudonymous accounts that were created in the last day and seen on the network. An
  account counts whichever request recorded it on the network.

| Signals | reCAPTCHA | Outcome |
| --- | --- | --- |
| None | Any | `allowed` |
| One or both | Score at least `RECAPTCHA_LINKED_NETWORK_MIN_SCORE` | `verified`, the account is created |
| One or both | Score below it | `refused`, the form is shown again with status 403 and the OAuth login buttons |
| One or both | Not configured | `advisory`, the account is created |

A successful reCAPTCHA v2 verification satisfies both thresholds. The linked-network score does not apply to
OAuth registration. With the `linked_to_restricted_account` signal, the OAuth outcome is `flagged`.

Each decision with a signal emits the `horde.account_links.registration_signals` event. A new account whose
registration has the `linked_to_restricted_account` signal also gets the `LINKED_TO_RESTRICTED_ACCOUNT` suspicion, one
point of the five that make an account suspicious. The account gets it whether it registered pseudonymously or with
OAuth, and whatever the outcome (`flagged`, `advisory` or `verified`).

## Configuration

| Variable | Default | Effect |
| --- | --- | --- |
| `secret_key` | Not set | Enables network pseudonyms. Without it, links are not recorded. |
| `RECAPTCHA_SITE_KEY`, `RECAPTCHA_SECRET_KEY` | Empty | Enable reCAPTCHA on the register page. |
| `RECAPTCHA_MIN_SCORE` | `0.5` | The baseline score for registration form submissions verified by reCAPTCHA v3. |
| `RECAPTCHA_LINKED_NETWORK_MIN_SCORE` | `0.7` | The threshold for pseudonymous registration with a network signal. The effective threshold is the greater of this value and `RECAPTCHA_MIN_SCORE`. |

The scores are read at each registration. A value that is not a number between 0 and 1 logs a warning and uses the
default.

## Events

The events are OpenTelemetry log records at INFO severity, exported through the OTLP logs endpoint. Trace sampling
does not apply to them, so every event is exported. The event's name is both the record's event name and the record's
body. The events do not include an address.

| Event | Attributes |
| --- | --- |
| `horde.sharedkey.filtered_prompt` | `sharedkey_id`, `owner_id` |
| `horde.sharedkey.status_changed` | `sharedkey_id`, `owner_id`, `actor` (`owner`, `moderator`), `actor_user_id`, `old_status`, `new_status`, `has_reason` |
| `horde.account_links.linked_transfer` | `policy`, `source_user_id`, `dest_user_id`, `amount`, `shared_networks` |
| `horde.account_links.shared_network_generation` | `requester_id`, `worker_owner_id`, `worker_id`, `kudos` |
| `horde.account_links.registration_signals` | `policy`, `outcome`, `signals`, `user_id` (None when refused), `linked_restricted_user_ids`, `recent_pseudonymous_registrations`, `recaptcha_score`, `required_score`, `subject_key_prefix` |

`subject_key_prefix` is the first 12 characters of the network pseudonym. A moderator finds the full pseudonym in the
account's link listing. `linked_restricted_user_ids` lists up to 50 flagged or deleted accounts from that
network, including a single deleted account even when it did not raise the restricted-account signal.

## Metrics

These metrics do not have an account, key or address attribute.

| Metric | Attributes |
| --- | --- |
| `horde.sharedkey.refusals` | `horde.rc` |
| `horde.sharedkey.status_changes` | `horde.actor`, `horde.status` |
| `horde.sharedkey.filtered_prompts` | |
| `horde.account_links.decisions` | `horde.policy`, `horde.outcome` |
| `horde.account_links.shared_network_generations` | `horde.requester` (`registered`, `anonymous`) |
| `horde.account_links.shared_network_generations.kudos` | `horde.requester` |
| `horde.account_links.purged` | |
| `horde.kudos.transfers` | `horde.transfer_type`, `horde.link_status` |
| `horde.kudos.transfers.kudos` | `horde.transfer_type`, `horde.link_status` |
| `horde.recaptcha.verifications` | `horde.outcome` (`passed`, `low_score`, `wrong_action`, `missing_token`, `failed`, `unavailable`, `disabled`) |
| `horde.recaptcha.score` | Histogram in steps of 0.1 |

`horde.sharedkey.refusals` counts only the refusals returned to the client. When a style's key declines a request and
the caller's key pays for it, the refusal is not counted.

## Contracts and tests

| Contract | Test |
| --- | --- |
| A key does not get the owner's roles until granted, and loses a role with the owner | `tests/unit/test_access_control.py`, `TestEffectiveRoles` |
| A key does not act with the moderator, special or service role, and a grant of a role other than `trusted` or `education` is refused | `tests/unit/test_access_control.py`, `TestEffectiveRoles` and `TestOwnerPolicyValidation`; `tests/integration/test_sharedkey_access.py`, `TestOwnerAllowancesStayWithTheOwner` |
| An owner's policy input is validated, and an explicit null clears only an allowlist | `tests/unit/test_access_control.py`, `TestOwnerPolicyValidation` |
| Each owner limit refuses with its own code | `tests/unit/test_access_control.py`, `TestRequestChecks`; `tests/integration/test_sharedkey_access.py`, `TestOwnerLimits` |
| A request can only narrow a key's worker list, and a denylist is refused | `tests/unit/test_access_control.py`, `TestWorkerAllowlistResolution`; `tests/integration/test_sharedkey_access.py`, `TestWorkerAllowlist` |
| Only a refusal returned to the client is counted, and a style key's refusal leaves the caller's workers as sent | `tests/unit/test_access_control.py`, `TestRefusalCount`; `tests/integration/test_sharedkey_access.py`, `TestStyleFundedKeys` |
| A filtered prompt through a key times out the holder, is reported for the key, and does not give the owner a suspicion | `tests/integration/test_sharedkey_access.py`, `TestFilteredPrompts` |
| Moderators get one notice at an address's third filtered prompt, and one about 25 addresses across an owner's keys | `tests/integration/test_sharedkey_access.py`, `TestFilteredPrompts` |
| A filtered prompt through a style counts against the sender or the sender's key, and not against the style's key | `tests/integration/test_sharedkey_access.py`, `TestStyleFundedKeys` |
| The network allowlist checks each end user behind the chat front | `tests/integration/test_sharedkey_access.py`, `TestChatFront` |
| An owner cannot lift a moderator suspension | `tests/integration/test_sharedkey_access.py`, `TestSuspension` |
| An account lookup with a shared key reports the owner's roles as not held, and returns not-found for a suspended or expired key | `tests/unit/test_shared_key_privacy.py`, `test_sharedkey_lookup_reports_owner_roles_as_not_held` and `test_lookup_does_not_find_suspended_or_expired_sharedkey` |
| A linked transfer goes through and is reported, with the receiver's account for a shared key | `tests/integration/test_account_links.py`, `TestKudosCashOut` |
| A retried transfer is reported once | `tests/integration/test_account_links.py`, `TestKudosCashOut` |
| A surcharge paid to an author on the requester's network is reported | `tests/integration/test_account_links.py`, `TestStyleSurcharge` |
| A generation requested from the worker's network is counted with its kudos, and reported only for a registered requester | `tests/integration/test_account_links.py`, `TestSharedNetworkGeneration` |
| Shared keys and service accounts do not link their owners, generations are not recorded without Redis, and a failed generation record does not hold the hourly claim | `tests/integration/test_account_links.py`, `TestWhatIsRecorded` |
| A registration with signals needs the higher score, and OAuth stays open | `tests/integration/test_account_links.py`, `TestRegistration` |
| A flagged account, or two deleted accounts within the window, raise the restricted-account signal | `tests/integration/test_account_links.py`, `TestRegistration` |
| The registrant's address is not sent to Google, and an outage does not pass | `tests/unit/test_recaptcha.py`, `TestVerification` |
| A bad threshold falls back to the default | `tests/unit/test_recaptcha.py`, `TestThresholds` |
| A key created without `roles` gets `trusted` when the owner may grant it, and does not get any other role | `tests/unit/test_access_control.py`, `TestDefaultRoles`; `tests/integration/test_sharedkey_access.py`, `TestOwnerAllowancesStayWithTheOwner` |
| The migration gives an existing key both scopes and gives it `trusted` only when the owner holds the trusted role, a row inserted later without a role list gets an empty one, and a second run does not change an edited role list | `tests/integration/test_access_control_migration.py` |

## Limitations

- The concurrency limit is checked before the request is stored. Concurrent requests can each pass the check and
  overshoot the limit by the number in flight.
- A key stores only the latest status reason. The status events include the actor and status transition. They do
  not include the reason text or other policy changes.
- A registration over the limit is still recorded, so `recent_pseudonymous_registrations` keeps growing on a busy
  network while reCAPTCHA is off or the registrants pass it.
- `horde.recaptcha.score` is recorded only for a v3 key. A v2 key passes every threshold, so the flagged-network score
  does not apply to it.
- A link listing is capped at 50 networks for an account and 50 accounts for each network. A registration event lists
  at most 50 restricted accounts. The caps do not change a decision.

## Related

- [Moderation operations reference](moderation_operations.md): the moderator API, prompt evidence and countermeasures.
- `README_return_codes.md` at the repository root: every shared key and account link return code.
