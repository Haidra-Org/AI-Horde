---
title: "Send requests on behalf of your users"
summary: "Set up a service account for a bot or website, identify each user, forward their address with a proxy passkey, and handle refusals and leaked passkeys."
topics: [requests]
order: 90
audience: client-developers
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Send requests on behalf of your users

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [requests](../topics.md#requests)
<!-- END GENERATED: topics -->

A bot or website can identify the user of each request that it sends to the Horde. Moderators can then tell you which user
a report is about, and a timeout for a rejected prompt applies to that user while other users continue.

[Service accounts and proxied requests](../explanation/service_accounts.md) explains the concepts behind these steps.

## Before you start

You need:

- A registered Horde account for the service, separate from your personal one. A moderator flag or a suspicion on the
  account affects everything that uses it.
- A server that sends the requests. The API key and the passkey are secrets, so do not put them in a web page or an app
  that users download.
- For the examples, Bash, `curl` and `jq`.

Set these variables for the examples. The user ID is the number after `#` in the account's username.

```bash
HORDE_URL="https://aihorde.net/api"
HORDE_API_KEY="<the service account's API key>"
USER_ID="<the service account's user ID>"
CLIENT_AGENT="<service name>:<version>:<contact>"
```

Choose the steps for your service:

| Your service | Steps |
| --- | --- |
| Pays for its users and can see their IP addresses, such as a website | All |
| Pays for its users and cannot see their addresses, such as a Discord bot | 1, 2 and 5 |
| Has users enter their own Horde API keys | 1, 3, 4 and 5 |

## 1. Get the service role

Only a Horde moderator can grant the role. On the public Horde, ask on [Discord](https://discord.gg/3DxrhksKzn). Include
the account's username and number, what the service does, and how many requests you expect at once. An account can have 30
waiting generations by default, and a moderator can raise that limit.

Set the account's contact details too, so that moderators can reach you about a user. Only you and moderators can see
them.

```bash
curl -s -X PUT "$HORDE_URL/v2/users/$USER_ID" \
  -H "apikey: $HORDE_API_KEY" -H "Client-Agent: $CLIENT_AGENT" -H "Content-Type: application/json" \
  -d '{"contact": "<email address or Discord username>"}'
```

After a moderator grants the role, check the account:

```bash
curl -s "$HORDE_URL/v2/users/$USER_ID" -H "Client-Agent: $CLIENT_AGENT" | jq '{username, service, concurrency}'
```

`service` is `true` when the account has the role. The response can be up to 30 seconds old.

## 2. Identify the user

Add `proxied_account` to the body of each image or text request. This example submits a real image request, which costs
a few kudos:

```bash
curl -s "$HORDE_URL/v2/generate/async" \
  -H "apikey: $HORDE_API_KEY" -H "Client-Agent: $CLIENT_AGENT" -H "Content-Type: application/json" \
  -d '{
    "prompt": "a lighthouse at dusk",
    "params": {"width": 512, "height": 512, "steps": 20},
    "models": ["stable_diffusion"],
    "proxied_account": "user-4821"
  }' | jq
```

An accepted request returns an `id`. `GET /v2/generate/status/<id>` returns the result, as for any other image request. A
`400` with `rc` set to `OnlyServiceAccountProxy` means that the request did not use the service account's personal API key,
or that the account does not have the role.

Choose an ID that:

- **stays the same** for the life of the user's account in your service, and cannot be changed by the user. Display names
  and email addresses can change, and the Horde treats each spelling as a different user. A timeout applies to the ID, so
  do not send a new one with each request.
- **you can trace back** to the user when a moderator asks about it.
- **does not reveal personal details**. The value is stored in moderation records and written to server logs, so use an
  internal ID and not an email address.
- **is at most 255 characters**. A longer value gets `400 TooLongProxiedAccount`.

If your service cannot see its users' IP addresses, go to [step 5](#5-handle-refusals). Leave out the headers in the next
two steps. Do not make up an address or put a user ID in `Proxied-For`.

## 3. Forward the user's address

Create a proxy passkey with the service account's API key:

```bash
curl -s -X PUT "$HORDE_URL/v2/users/$USER_ID" \
  -H "apikey: $HORDE_API_KEY" -H "Client-Agent: $CLIENT_AGENT" -H "Content-Type: application/json" \
  -d '{"generate_proxy_passkey": true}' | jq -r .proxy_passkey
```

Save the passkey with your other secrets now. You cannot view it again, and sending this request a second time replaces
it.

```bash
PROXY_PASSKEY="<the passkey>"
```

Then add two headers to each request you submit for a user:

| Header | Value |
| --- | --- |
| `Proxy-Authorization` | The passkey by itself, without `Bearer` or `Basic` in front of it |
| `Proxied-For` | The user's IPv4 or IPv6 address by itself, without a port |

```bash
curl -s "$HORDE_URL/v2/generate/async" \
  -H "apikey: $HORDE_API_KEY" -H "Client-Agent: $CLIENT_AGENT" -H "Content-Type: application/json" \
  -H "Proxy-Authorization: $PROXY_PASSKEY" -H "Proxied-For: 203.0.113.50" \
  -d '{
    "prompt": "a lighthouse at dusk",
    "params": {"width": 512, "height": 512, "steps": 20},
    "models": ["stable_diffusion"],
    "proxied_account": "user-4821"
  }' | jq
```

If users enter their own Horde API keys, send the user's key in `apikey` and leave out `proxied_account`. The passkey
stays the same.

Take the address from a source that the user cannot change. Behind a load balancer or CDN, that is the client address
reported by that load balancer or CDN. An `X-Forwarded-For` header can contain several addresses, and the user can
supply some of them. Send only the one added by your own infrastructure.

Status checks and cancellations do not need these headers.

## 4. Check that the address is used

The Horde ignores `Proxied-For` without an error when the passkey is wrong, so test the passkey before you rely on it. The
Horde counts requests to this endpoint separately for each address, and the response headers show how many remain:

```bash
check_address() {
  curl -s -o /dev/null -D - "$HORDE_URL/v2/users/$USER_ID" -H "Client-Agent: $CLIENT_AGENT" \
    -H "Proxy-Authorization: $PROXY_PASSKEY" -H "Proxied-For: $1" | grep -i '^x-ratelimit-remaining'
}
check_address 192.0.2.1
check_address 192.0.2.1
check_address 192.0.2.2
```

Compare the three numbers:

| Example result | Meaning |
| --- | --- |
| 59, 58, 59 | The passkey works. The second address has a separate count. |
| 59, 58, 57 | The Horde ignored the addresses and counted all three requests against your server. |

The counts reset every minute. If the numbers do not match either pattern, run the check again.

If the addresses are ignored:

- Wait 10 seconds and try again if you have just created the passkey.
- Check that the header contains only the passkey, and that you have not created a newer one.
- Check whether your requests leave through an outbound HTTP proxy. `Proxy-Authorization` is a standard header for such
  proxies, and one may remove it.
- Check that the account still has the service role, as in [step 1](#1-get-the-service-role), and ask a moderator whether
  it is flagged. The passkey does not work without the role or while the account is flagged.

## 5. Handle refusals

Every user depends on the same account, so a refusal can concern one user or all of them. Read `rc` in the response body
to tell which:

| Response | Affects | What to do |
| --- | --- | --- |
| `400 CorruptPrompt` | One user | The prompt filter rejected the prompt. Show the message, and do not send the prompt again. Limit or block users who do this repeatedly. |
| `403 TimeoutProxiedAccount` | One user | The user's earlier prompt was rejected. Show the user the wait given in the message, and continue sending requests for others. |
| `403 ProxiedAccountBlocked` | One user | Moderators blocked this user. Stop sending their requests, and block the person in your service. Moderators can see when a service keeps sending them. |
| `403 TimeoutIP` | One user when you forward addresses, otherwise everyone | Show the user the wait given in the message. Continue sending requests for users at other addresses. |
| `429 TooManyPrompts` | Everyone | The account has too many waiting generations. Hold new requests until some finish. |
| `429 TooManyProxiedPrompts` | One user | The user has reached the limit per user that moderators set for your service. Hold the user's new requests until some finish. |
| Any other `429` | One user or everyone | A rate limit was reached. Wait for the number of seconds in the `Retry-After` header. |
| `400 OnlyServiceAccountProxy` | Everyone | Check that the request uses the service account's personal API key and that the account still has the role. |

If you get `TimeoutIP` for every user while forwarding addresses, the timeout is on your server's address. Repeat
[step 4](#4-check-that-the-address-is-used).

Plan for these limits when many people use your service at once:

- **Submit rate.** While you forward addresses, each user can submit 2 requests per second and 90 per minute to each
  endpoint. The service account's key can submit 60 per second for all users together. It gets that limit after its
  first accepted request, so retry a `429` that arrives when your service starts.
- **Waiting generations.** Limit how many each user can have, so one person cannot use the whole allowance.

**Styles with a shared key.** The creator of a style can attach a shared key that pays for its requests. Send
`proxied_account` as usual. The style's key pays, and moderators can still see that the request came from your service.
The creator of the style cannot see the ID of your user.

**Image interrogation and chat requests.** `POST /v2/interrogate/async` does not use `proxied_account` or the address
headers, so your users share your server's address there. Chat requests accept the address headers and refuse
`proxied_account`.

## Replace a passkey

Replace the passkey if it may have been exposed. Someone who has it can make their own requests appear to come from any
address. They cannot spend your kudos with it.

1. Repeat the request in [step 3](#3-forward-the-users-address) that creates a passkey. The old one stops working within
   a few seconds.
2. Put the new passkey into use on your servers right away. Until then, the Horde treats requests with the old passkey as
   coming from your server's address.
3. Repeat [step 4](#4-check-that-the-address-is-used) with the new passkey.

## Tell your users

Your service sends information about its users to the Horde. State in your privacy notice that you send prompts to the
Horde, and whether you also send an account ID and an IP address. The Horde keeps these in its records when a prompt is
rejected or a result is reported. The [privacy policy](https://aihorde.net/privacy) states how long they are kept.
