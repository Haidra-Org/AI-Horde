---
title: "Grant and revoke service accounts"
summary: "For moderators: grant the service role, raise the generation limit, flag or block one user of a service, and revoke a service's access."
topics: [moderation, operations]
order: 40
audience: operators
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Grant and revoke service accounts

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [moderation](../topics.md#moderation), [operations](../topics.md#operations)
<!-- END GENERATED: topics -->

Moderators can give a bot or website the service role, flag or block one of its users, and remove its access.

You need a moderator's API key and the service account's user ID. The examples use these variables:

```bash
HORDE_URL="<base URL of the deployment's API, such as https://aihorde.net/api>"
MOD_API_KEY="<a moderator's API key>"
USER_ID="<the service account's user ID>"
```

[Service accounts and proxied requests](../explanation/service_accounts.md) explains the role, `proxied_account` and the
proxy passkey.

## Grant the role

Timeouts and moderation records use the address and the `proxied_account` sent by the service. Before you grant the role,
check that:

- you trust the operator to report both correctly, and you have the operator's contact details
- the service will send a permanent ID for each user's account as `proxied_account`. Session IDs and names that the user
  can change are not suitable.

```bash
curl -s -X PUT "$HORDE_URL/v2/users/$USER_ID" \
  -H "apikey: $MOD_API_KEY" -H "Content-Type: application/json" \
  -d '{"service": true, "concurrency": 100}' | jq
```

`concurrency` is optional. It raises the limit on waiting generations, which is 30 by default and shared by all of the
service's users. To keep one user from filling it, also send `"proxied_concurrency"` with the maximum for each
`proxied_account`.

Ask the operator to follow [Send requests on behalf of your users](send_requests_for_your_users.md). They create the
passkey themselves.

## Find a user's events

```bash
curl -s -G "$HORDE_URL/v2/operations/moderation/prompts" -H "apikey: $MOD_API_KEY" \
  --data-urlencode "user_id=$USER_ID" --data-urlencode "proxied_account=<proxied-account>" \
  | jq '.events[] | {id, reason, user_id, service_user_id, proxied_account, ipaddr}'
```

Include `user_id`, because two services can use the same ID for different people. When a style's shared key pays for a
request, the event's `user_id` is the owner of the key, and `service_user_id` is the service that sent the request.

An event without a `proxied_account` came from a request that did not include one.

## Flag or block one user

- **Flag** a user you want to watch. Their image prompts are always filtered and their requests get the lowest priority. The
  service cannot see the flag.
- **Block** a user whose requests should be refused. The service receives `403 ProxiedAccountBlocked`.

While either one applies, the user's moderation records are kept past the usual retention periods. The service's other
users are not affected.

```bash
curl -s -X PUT "$HORDE_URL/v2/operations/moderation/proxied_accounts" \
  -H "apikey: $MOD_API_KEY" -H "Content-Type: application/json" \
  -d "{\"service_user_id\": $USER_ID, \"proxied_account\": \"<proxied-account>\", \"level\": \"blocked\", \"reason\": \"<why>\"}" | jq
```

`level` is `flagged`, `blocked` or `none`. `none` lifts the restriction and also ends a timeout of the `proxied_account`, so
you can also use it when the filter rejected a prompt by mistake. Every decision is kept.

Tell the operator about a block. A person who registers with the service again gets a new ID, so ask the operator to block
the person in the service as well. To see whether the service still sends a blocked user's requests, look at
`recent_refusals`:

```bash
curl -s -G "$HORDE_URL/v2/operations/moderation/proxied_accounts" -H "apikey: $MOD_API_KEY" \
  --data-urlencode "service_user_id=$USER_ID" | jq
```

Add `proxied_account` and `history=true` for all decisions about one user.

## Respond to a notice

A notice about **one user** means that the filter rejected three of their prompts within an hour. Open the linked event to
see the user and the prompt.

A notice about **25 different users** means that each of them had a rejected prompt within an hour. This can be normal for a
large service. Look at the service's latest events:

- If the service sends a new ID with each request, such as a session ID, timeouts do not work. Ask the operator to send
  one permanent ID for each account.
- Many permanent IDs with similar prompts can mean organized abuse. Ask the operator what they know about these users.

## Revoke access

Revoke the role if you do not trust the operator. If only some users abuse the service, flag or block those users.

```bash
curl -s -X PUT "$HORDE_URL/v2/users/$USER_ID" \
  -H "apikey: $MOD_API_KEY" -H "Content-Type: application/json" -d '{"service": false}' | jq
```

`proxied_account` is refused and the passkey stops working within a few seconds. The account can still submit requests,
and the Horde uses the address of the service's server for them. For abuse by the operator, also send `{"flagged": true}`.

If you restore the role, the old passkey works again. If it may have been exposed, ask the operator to
[replace it](send_requests_for_your_users.md#replace-a-passkey).
