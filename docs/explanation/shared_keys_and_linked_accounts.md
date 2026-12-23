---
title: "Shared keys and linked accounts"
summary: "How shared key grants work and how network links affect moderation and registration."
topics: [moderation, kudos]
order: 30
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Shared keys and linked accounts

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [kudos](../topics.md#kudos), [moderation](../topics.md#moderation)
<!-- END GENERATED: topics -->

## Shared key permissions

A shared key lets other people or integrations spend an account's kudos without using its personal API key. The
owner can grant specific permissions to a shared key. Each grant applies only while the owner remains eligible for
the permission. Account restrictions apply to every shared key.

Before 6.1.0, a shared key inherited its owner's moderator exemptions and other privileges. An owner can grant a
shared key only the trusted and education allowances. Moderator exemptions, special models, the `special` payload and
[`proxied_account`](service_accounts.md) work only with the owner's personal key. Owners can also limit where a key is used and what it can
request. If a key leaks, the owner or a moderator can suspend it.

When the prompt filter blocks a request made with a shared key, the timeout applies to the request's address. The
Horde logs the event against the shared key. The owner's account does not get a suspicion for that prompt.

## Network links

The Horde links two accounts when both used the same network in the last 30 days. It records an HMAC pseudonym for
the IPv4 address or IPv6 /64. Matching pseudonyms show that the accounts used the same network. Households, schools
and carrier networks can put many people behind one address, so a match does not establish common ownership.

Registration, personal-key generation and outgoing kudos transfers can update a link. Generation through a shared
key is excluded because the request address may belong to the key holder. Service and anonymous accounts are also
excluded.

## Reports and registration checks

Kudos can move between linked accounts. The Horde logs eligible transfers and counts completed volume by link
status. Moderators can review these reports and look up the linked accounts as needed.

Certain network signals raise the reCAPTCHA v3 threshold for pseudonymous registration. A registrant below the
higher threshold can sign in with OAuth. If reCAPTCHA is disabled, registration can proceed and the Horde still
logs the signal. An account created on a network with a restricted-account signal gets a suspicion even if the
registrant used OAuth.

See the [shared keys and account links reference](../reference/shared_keys_and_account_links.md) for the policy
fields, thresholds and events. The [moderator guide](../how-to/review_linked_accounts.md) covers setup and review.
