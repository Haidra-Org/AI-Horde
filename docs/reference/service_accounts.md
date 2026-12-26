---
title: "Service accounts reference"
summary: "The service role, proxied_account, Proxied-For and the proxy passkey: accepted values, checks, rate limits, errors and the endpoints that use them."
topics: [requests, moderation, operations]
order: 67
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Service accounts reference

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [moderation](../topics.md#moderation), [operations](../topics.md#operations), [requests](../topics.md#requests)
<!-- END GENERATED: topics -->

The service role lets an account send `proxied_account` and own a proxy passkey.
[Service accounts and proxied requests](../explanation/service_accounts.md) introduces the terms. The procedures are in
[Send requests on behalf of your users](../how-to/send_requests_for_your_users.md) and, for moderators,
[Grant and revoke service accounts](../how-to/manage_service_accounts.md).

## Code map

| Concept | File | Symbol |
| --- | --- | --- |
| Sender, role and `proxied_account` checks | `horde/apis/v2/base.py` | `GenerateTemplate.validate`, `GenerateTemplate._find_sender`, `check_proxied_account` |
| The person behind a request: timeouts and notices | `horde/end_user.py` | `EndUser`, `ServiceNoticeThresholds` |
| Passkey and forwarded address | `horde/apis/request_utils.py`, `horde/database/functions.py` | `get_remoteaddr`, `get_all_users_passkeys` |
| Rate limits | `horde/apis/limiter_api.py` | `DailyWhitelist`, `get_request_limit_per_apikey` |
| Restrictions on a service's user | `horde/database/proxied_accounts.py` | `restrict_proxied_account`, `current_level` |

Tests are in `tests/integration/test_service_accounts.py` and `tests/integration/test_proxied_account_restrictions.py`.

## Service role

A moderator sets the role with `PUT /v2/users/<id>` and `{"service": true}` or `{"service": false}`. The anonymous account
cannot have it. `GET /v2/users/<id>` shows `service` to everyone. The role:

- lets the account's personal API key send `proxied_account`
- lets the account have a proxy passkey
- gives the account [higher submit limits](#submit-rate-limits)
- leaves the account out of [account links](shared_keys_and_account_links.md#link-records)

It does not change kudos, priority, the concurrency limit or prompt filtering, does not make the account trusted, and
cannot be granted to a [shared key](shared_keys_and_account_links.md#effective-roles).

## `proxied_account`

| Property | Value |
| --- | --- |
| Accepted by | `POST /v2/generate/async` and `POST /v2/generate/text/async` |
| Type | String, optional, at most 255 characters. An empty string is treated as no value. |
| Required role | Service, on the account whose personal API key is in `apikey` |
| Visible to | Moderators, in prompt events and worker report alerts, and the service account when it paid. It is also written to server logs. |

The Horde does not match the value to a Horde account or check it in any other way. It is used for
[prompt events](moderation_operations.md#recorded-events), [worker report alerts](moderation_operations.md#problem-job-alerts),
[timeouts and notices](#rejected-prompts), the optional [limit per proxied account](#limit-per-proxied-account) and
[restrictions](#restricted-users). A dry run can return a stored quote before the role is checked.

### Sender and payer

When a style's shared key pays for a request, the sender is the account behind the `apikey` header and the payer is the
owner of the style's key:

| Taken from the sender | Taken from the payer |
| --- | --- |
| Submit rate limits | Kudos and priority |
| Refusal of a deleted account, an unknown API key or a suspended shared key | Concurrency limit |
| Filtering of image prompts of a flagged account | Allowances of the shared key, such as `trusted` |
| Permission to send `proxied_account` | Models and workers allowed by the shared key |

The request is also refused when the payer is deleted, and its image prompts are also filtered when the payer is flagged.
Such a request can be sent with the anonymous API key. The Horde stores a sending service account as `service_user_id` on
the request, the prompt event and the worker report. The field is null when the service account pays. The payer does not
see `proxied_account`. A filtered prompt
[counts against the sender](shared_keys_and_account_links.md#status-and-filtered-prompts).

## Proxy passkey

`PUT /v2/users/<id>` with `{"generate_proxy_passkey": true}` creates a passkey and returns it as `proxy_passkey`. An
account has one passkey, and creating another replaces it.

- The account itself or a moderator can create it. The account needs the service role.
- The owner sees it only in that response. Moderators can read it in `GET /v2/users/<id>`.
- It stops working while its account does not have the role, is flagged or is marked as deleted, and works again
  afterwards. Changes apply within about 5 seconds.
- It works with any API key, including another account's key, a shared key and the anonymous key.

## `Proxied-For`

When a request has a valid passkey in `Proxy-Authorization`, the Horde uses the address in `Proxied-For` in place of the
connection's address. The passkey is the whole header value, without a scheme such as `Bearer`. When either header is
missing or the passkey is not valid, the Horde uses the address of the connection and does not return an error.

The forwarded address is used for IP timeouts and blocks, rate limits counted by address and path, the
[`allowed_networks`](shared_keys_and_account_links.md#owner-limits) of a shared key,
[moderation records](moderation_operations.md#request-origins), account links and, in raid mode, the IP safety check of image
requests. `POST /v2/interrogate/async`, worker endpoints and rate limits without a path-based key use the connection's
address.

## Submit rate limits

These limits apply to each submit endpoint separately:

| Request | Per address | Per API key |
| --- | --- | --- |
| Ordinary account | 2 per second, 90 per minute | 2 per second |
| Service account, address not forwarded | 10 per second, 300 per minute | 60 per second |
| Service account, address forwarded | 2 per second, 90 per minute for each forwarded address | 60 per second for all of them together |
| Users' own keys, address forwarded | 2 per second, 90 per minute for each forwarded address | 2 per second for each key |

The higher limits start after the first request that passes the checks on the API key and the account, and that is not
sent for a [blocked user](#restricted-users). A later check can still refuse that request, for example the
[limit per proxied account](#limit-per-proxied-account) or the prompt checks. The limits last for a day after the latest
such request. Each API process keeps a separate list. Trusted and education accounts also give their address the higher
limits. Every API key used from such an address can submit 60 requests per second. Chat requests have
[separate limits per address](chat_requests.md#rate-limits).

### Limit per proxied account

`proxied_concurrency` limits how many of the service's waiting generations each `proxied_account` can have, so that one
user cannot fill the account's concurrency limit. The account's limit still applies to all users together. It is off by
default.
A moderator sets it with `PUT /v2/users/<id>`, from 1 to 500, or turns it off with 0.

Image and text requests are counted separately, and a request over the limit gets `429 TooManyProxiedPrompts`. Requests
without a `proxied_account`, and requests paid for by another account's shared key, are not counted.

## Rejected prompts

When the prompt filter rejects an image prompt, the response is `400 CorruptPrompt` and the Horde:

1. records a prompt event.
2. adds a suspicion to the sender's account, unless the account already has one for a rejected prompt. A request with a
   `proxied_account`, or sent with a [shared key](shared_keys_and_account_links.md#status-and-filtered-prompts), does not
   add a suspicion.
3. starts a timeout: 3 minutes for the first rejection, then 9, 15 and so on. The count expires 24 hours after the last
   rejection.
4. sends moderators the notices described below, if the request came through a service or used a shared key and a
   threshold is reached.

| The request has | In timeout | Response during the timeout |
| --- | --- | --- |
| A forwarded address | That address | `403 TimeoutIP` |
| A `proxied_account` without a forwarded address, or with a forwarded value that is not an address | That `proxied_account` of the service | `403 TimeoutProxiedAccount` |
| A forwarded value that is not an address, without a `proxied_account` | That value, for all users of this service who share it | `403 TimeoutIP` |
| No `proxied_account` and no forwarded value | The connection's address | `403 TimeoutIP` |

Moderators get a notice at one user's third rejection within an hour. They get another notice when 25 different users of a
service had a rejection within an hour. The second notice is sent at most once a day for each service. Users are
distinguished by `proxied_account`, or by address when the request does not have one. The notices show a pseudonym in place
of the ID or address.

A moderator's personal API key is exempt from steps 2 and 3. With `replacement_filter` at its default of `true`, a prompt
of up to 7,000 characters is rewritten, and is rejected only when the rewritten prompt is empty. A prompt rejected because
of its model starts a timeout only after [repeated rejections](moderation_operations.md#per-subject-limits).

## Restricted users

Moderators can restrict one `proxied_account` of one service with the
[moderator API](moderation_operations.md#restrictions-on-a-services-user). Other users of the service, and the same value sent
by another service, are not affected.

| | Flagged | Blocked |
| --- | --- | --- |
| Image requests | The prompt always goes through the replacement filter | `403 ProxiedAccountBlocked` |
| Text requests | The prompt is not changed | `403 ProxiedAccountBlocked` |
| Priority | -100, below anonymous requests, whichever account pays | |
| Shown to the service | No | Yes, by the refusal |

Both levels keep the user's moderation records past the [retention periods](moderation_operations.md#moderation-action).
They apply from the next request, also when the address is forwarded or a style's key pays. Waiting requests are not
cancelled. A blocked user's request is refused before the prompt filter, so it does not record a prompt event.

Chat requests do not accept `proxied_account`, so they are not covered. An
[IP block](moderation_operations.md#manual-controls) can stop a chat user whose address is forwarded.

## Errors

| Code | Cause |
| --- | --- |
| `400 OnlyServiceAccountProxy` | `proxied_account` was sent without the service role or through a shared key |
| `400 TooLongProxiedAccount`, `400 InvalidProxiedAccountEncoding` | `proxied_account` is longer than 255 characters or cannot be encoded |
| `400 UnsupportedChatParameter` | `proxied_account` was sent on a chat request |
| `401 InvalidAPIKey` | The API key does not belong to an account, including when a style's key would pay |
| `403 NonServiceForbidden` | The account that would get the passkey does not have the service role |
| `403 TimeoutIP`, `403 TimeoutProxiedAccount` | The address or the `proxied_account` is in timeout |
| `403 ProxiedAccountBlocked` | Moderators blocked the `proxied_account` |
| `429 TooManyPrompts`, `429 TooManyProxiedPrompts` | The account's concurrency limit, or its limit per proxied account, was reached |

## Sharp edges

- A timeout or a restriction applies to one `proxied_account` value. It does not apply when the service sends a new
  value for the same person, or when the person can change the value or register with the service again.
- A `Proxied-For` value that is not a single address, such as a list or an address with a port, is accepted. IP range blocks
  do not match it, and a shared key's network allowlist refuses it.
- The log line for an unknown passkey contains the rejected value, so a mistyped passkey is written to the server log.
- `Proxy-For` and `X-Forwarded-For` do not have the effect of `Proxied-For`.
