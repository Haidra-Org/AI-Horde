---
title: "Service accounts and proxied requests"
summary: "How one bot or website sends requests for many people, and how proxied_account, Proxied-For and the proxy passkey differ."
topics: [requests, moderation]
order: 35
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Service accounts and proxied requests

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [moderation](../topics.md#moderation), [requests](../topics.md#requests)
<!-- END GENERATED: topics -->

A service account is a Horde account with the service role. A bot, website or other service uses it to send requests
for many people. The account pays for the requests, and two values identify the person behind each request:

- **`proxied_account`** is a field in the request body. It holds the service's ID for the user.
- **`Proxied-For`** is a request header. It holds the user's IP address. The Horde uses it only when the request also
  has a valid **proxy passkey**, a secret that belongs to a service account.

To set these up, follow [Send requests on behalf of your users](../how-to/send_requests_for_your_users.md).

## Many people behind one account

Suppose you run a website where visitors generate images without a Horde account. Your server sends every request with
your API key. Ana and Ben are both visiting, and Ana sends a prompt that the Horde's prompt filter rejects.

The Horde responds to a rejected prompt with a timeout of some minutes. If your request does not identify Ana, the timeout
can only apply to your server's address, so Ben's next request fails too. Every report also shows the same account and
server, so moderators cannot tell whether one visitor or many caused the reports.

| Request from Ana includes | In timeout | What a moderator can see |
| --- | --- | --- |
| Only your API key | Your server's address | Your account and your server's address |
| `proxied_account` | Ana's ID | Your account and Ana's ID |
| `Proxied-For` and the passkey | Ana's address | Your account and Ana's address |
| `proxied_account`, `Proxied-For` and the passkey | Ana's address | Your account, Ana's ID and Ana's address |

With correct values, the consequences of abuse apply only to the person responsible. The Horde cannot check a
`proxied_account`, so timeouts do not work if the ID changes with each visit.

Moderators can also [flag or block one user](../reference/service_accounts.md#restricted-users) of a service. A person who can
register with your service again gets a new ID, so when a moderator reports a user to you, block that person in your service
as well.

## The proxy passkey

Any client can put any address in a header. If the Horde accepted `Proxied-For` from everyone, a person in timeout could
send a different address with each request, or cause a timeout for someone else's address. The passkey shows that the
header comes from a service trusted to report addresses correctly.

The passkey is separate from the API key, which identifies the account that pays. The two do not have to belong to the same
account, so a site can send a visitor's own API key together with the site's passkey. A passkey cannot spend kudos.

## Common setups

| Your service | API key | `proxied_account` | `Proxied-For` and passkey |
| --- | --- | --- | --- |
| A website that pays for its visitors | Service account's | Yes | Yes |
| A Discord bot or similar chat bot | Service account's | Yes | No, because the platform does not reveal users' addresses |
| A website where visitors enter their own Horde API key | Visitor's | No, the visitor's account already identifies them | Yes |
| A script or app that only you use | Yours | No | No, and you do not need a service account |

When visitors use their own keys, the addresses still matter. Without them, every visitor appears to share your server's
network, which affects IP timeouts and the [network links](shared_keys_and_linked_accounts.md#network-links) between
accounts.

## Limits shared by all your users

Your users share your account's kudos, priority and limit on waiting generations, which is 30 by default. One heavy user
can spend the kudos or fill the limit for everyone, so set a limit for each user in your service. A moderator can also set a
[limit per proxied account](../reference/service_accounts.md#limit-per-proxied-account). The account's limit still applies
to all users together.

A service account's API key can [submit faster](../reference/service_accounts.md#submit-rate-limits) than an ordinary key.
When you forward addresses, each user also has a separate rate limit.

## Alternatives

A [shared key](shared_keys_and_linked_accounts.md#shared-key-permissions) also lets other people spend your kudos, with a
budget and limits. It suits a group whose members can all use one key, such as a class. A shared key does not identify
which member sent a request.

You can also ask your users to bring their own API keys. Each person then has their own kudos, priority and limits, but has
to register with the Horde and trust your service with their key.
