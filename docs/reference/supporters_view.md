---
title: "Supporters view reference"
summary: "Check which Horde accounts receive Patreon and Stripe benefits, investigate missing kudos and correct account links."
topics: [kudos, operations]
order: 68
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Supporters view reference

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [kudos](../topics.md#kudos), [operations](../topics.md#operations)
<!-- END GENERATED: topics -->

Use `GET /api/v2/operations/supporters` to check which Horde account receives benefits from a Patreon membership or
Stripe subscription. Each row represents one active membership, so a user with two subscriptions appears twice.
The report also includes memberships that the refresh could not link to a Horde account.

## Request

Send your API key in the `apikey` header. Your account's `name#id` must appear in `ADMINS`, a JSON list of admin
aliases. The moderator role alone does not grant access.

To review Stripe subscriptions with problems, send this request with your key in place of `<admin-api-key>`.

```http
GET /api/v2/operations/supporters?service=stripe&problems_only=true HTTP/1.1
Host: aihorde.net
apikey: <admin-api-key>
```

Set `service` to `patreon` or `stripe`, or omit it for both. By default, `problems_only` is `false` and the
response includes memberships without problems.
The endpoint returns all matching rows in one response. Each key can make 30 requests per minute.

| Response | What to check |
| --- | --- |
| `400` | Include the `apikey` header. If the return code is `InvalidSupportService`, use `patreon` or `stripe` for `service`. |
| `401 InvalidAPIKey` | Check that the key belongs to a Horde account. |
| `403 NotAdmin` | Check the account alias in `ADMINS`. If the variable is unset or the list is empty, nobody has access. |

The response contains private names and email addresses, even for unlinked memberships. Keep it out of logs and
public issue reports. Successful responses include `Cache-Control: private, no-store`.

## Check the report date first

The `services` array contains one object per requested service, Patreon first. Check `refreshed_at` and `is_stale`
before acting on a missing membership or changing an account link.

| Field | How to read it |
| --- | --- |
| `service` | `patreon` or `stripe` |
| `refreshed_at` | Time of the last saved report, in UTC. A null value means the endpoint could not load a report. |
| `is_stale` | True if the saved report is unreadable, a failure is more recent than the report, or the report is more than two refresh intervals old. |
| `last_failure_at`, `last_failure_class` | UTC time and error class of the last recorded failure. Both are null if a failure record is unavailable. A successful refresh leaves the previous failure on record. |
| `supporter_count` | Number of active memberships in the report before filtering. |
| `problem_count` | Number of memberships with at least one problem. A row with several problems counts once. |
| `supporters` | Matching rows in the order returned by the service. The `problems_only` filter leaves both counts unchanged. |

If `refreshed_at` is null, the list is empty and both counts are zero. Before the first refresh, `is_stale` is
false unless the job has already recorded a failure. Check that the job has run and that the server has the
appropriate credential (`PATREON_CREATOR_ACCESS_TOKEN` or `STRIPE_API_KEY`).

If `is_stale` is true, the endpoint can still return rows from an earlier refresh. Check the
[refresh job](#refresh-jobs) and wait for a newer report before relying on those rows.

## Investigate a membership

Find the membership by `source_id` (Patreon member ID or Stripe subscription ID). Check `user_id` and `username`
against the intended Horde account. The `problems` array lists the issues detected for this row.

The endpoint is read-only. To correct a link, preserve the other fields and update the ID at the service.

- **Patreon** stores the ID in the member's JSON note. For example, `{"stable_id": 1234, "alias": "Example"}` links
  the membership to user 1234 and sets a public alias.
- **Stripe** uses `horde_id` in the **subscription** metadata, with `horde` as a fallback. If both are missing or
  empty, the refresh tries to match the customer's email address to a Horde account's contact field.

After the next successful refresh, check the same `source_id` again without `problems_only`. A corrected row
can disappear from the filtered list.

### Problem labels

| Label | What to check |
| --- | --- |
| `unlinked` | The refresh could not link the membership. Confirm the intended account and add its ID at the service. |
| `unreadable` | Check the user ID. For Patreon, also check the JSON note and billing amount. For Stripe, verify that the subscription item, product and customer records are available. |
| `user_not_found` | The saved ID does not identify an existing Horde user. Verify the ID before correcting it. |
| `linked_by_email` | Users can edit their contact details. Verify the match independently before setting `horde_id`. |
| `duplicate` | Several memberships at this service link to the same user. Check every flagged row. Only the last one processed has `in_effect: true`. |
| `both_services` | Both reports show a membership in effect for this user. Check whether the user intended to support the Horde through both services. Even a request for one service checks both reports. |
| `unknown_tier` | Compare the Patreon monthly amount or Stripe product name with `horde/supporter_tiers.py`. An unrecognized tier grants zero kudos. A Patreon member can still qualify for the sponsors page. |
| `no_alias` | The tier includes public credit, but the supporter is not listed. For Stripe, ask which name to publish and set `alias` in the subscription metadata. For Patreon, the note's `alias` is null, empty or not text, or the note omits `alias` and the member does not have a name. Set `alias` to a text value such as `"Example"`. |
| `not_loaded` | The responding server lacks a cache entry for this user at this service. Retry after 60 minutes for Patreon or 30 minutes for Stripe. If the label persists, check that server's cache reloads. |
| `grants_behind` | More than one grant is due. Check the [grant schedule](#monthly-kudos) and any gaps in the user's support history. |

Only rows with `in_effect: true` can have the `not_loaded`, `both_services` or `grants_behind` labels.

## Membership fields

| Field | Meaning |
| --- | --- |
| `service`, `source_id` | The service and its identifier for this membership. |
| `name`, `email` | The supporter's details at the service, or null if unavailable. |
| `user_id` | Linked Horde ID, or null if the refresh could not establish a link. An ID can remain here after account deletion. |
| `username` | Current Horde username without the ID, or null if the account is missing or unlinked. |
| `linked_by` | `note` for Patreon, `metadata` or `email` for Stripe, or null without a link. |
| `in_effect` | True if the refresh selected this membership for the user's benefits at this service. |
| `tier` | Highest-priced Patreon tier title or Stripe product name, if available. |
| `months_between_charges` | Months per payment, usually 1 or 12. A Stripe interval in days or weeks gives null. |
| `reported_amount` | Patreon entitlement for the entire billing period, converted from cents to currency units. |
| `monthly_amount` | Patreon amount used to calculate benefits. For monthly payments this is `reported_amount`. For longer periods it is the highest listed monthly tier price, or zero without a paid tier. |

Stripe uses the product name to determine benefits. Both amount fields are null for Stripe.

### Benefits and public credit

The refresh saves membership details in a report. Each server separately reloads a cache of linked memberships
for each service. The endpoint reads benefits from the responding server's cache. A recent tier change can appear
in the report while the server still shows the previous grant. If the user is missing from the cache entirely,
the endpoint flags the selected membership with `not_loaded`.

| Field | Meaning |
| --- | --- |
| `monthly_grant` | Kudos per month from this membership. Zero when `in_effect` is false, the cache lacks an entry or the cached tier is unknown. |
| `credit` | Sponsors page section (`patron` or `sponsor`). The default is `none` unless the membership is in effect and its cached tier includes public credit. |
| `public_name` | Name for the sponsors page, or null if unlisted. Patreon uses the member's name only if the note omits `alias`. A Patreon `alias` that is null, empty or not text leaves the member unlisted. Stripe requires an alias. |

### Monthly kudos

The following fields describe the **Horde account**. They repeat on every row for that account and are null
when the account is missing or unlinked. To find a user's monthly total, read `total_monthly_grant` once.
Adding it across memberships would count the same grant several times.

| Field | Meaning |
| --- | --- |
| `manual_monthly_kudos` | Monthly kudos set by an admin. |
| `total_monthly_grant` | Sum of both services' grants, manual monthly kudos and any moderator grant, even when the request filters by service. |
| `last_received` | Scheduled date of the last grant, or null before the first grant. The account may have received the kudos later. |
| `next_due` | One calendar month after `last_received`, or null before the first grant or when the total is zero. |
| `grants_behind` | Additional grants due after the next one. If this is zero and `next_due` is in the past, one grant is due. |

The hourly job issues at most one grant per eligible account per run. The first grant sets `last_received` to
the current time. The job issues later grants once `next_due` has passed. Each grant advances the
stored date by one calendar month. A zero total leaves the date unchanged.

For example, if three grants are due, `grants_behind` is 2. The next run can issue one grant, leaving two for
later runs. The calculation uses the current monthly total and does not check whether the user paid during
earlier months. A returning supporter can therefore have a backlog even after a deliberate pause. The endpoint
cannot change the grant date.

## Example response

An unfiltered request returns both services. The Patreon member pays yearly and receives 150,000 kudos per
month. The Stripe refresh failed after the last saved report. Check for a newer report before acting on the
`unlinked` label.

```json
{
  "services": [
    {
      "service": "patreon",
      "refreshed_at": "2030-03-01T10:00:04.512000+00:00",
      "last_failure_at": null,
      "last_failure_class": null,
      "is_stale": false,
      "supporter_count": 1,
      "problem_count": 0,
      "supporters": [
        {
          "service": "patreon",
          "source_id": "0f6a1c9e-3b1d-4a53-9a57-5c8f6f1f2b10",
          "name": "Example Member",
          "email": "member@example.com",
          "user_id": 1234,
          "username": "example",
          "linked_by": "note",
          "tier": "Cherished",
          "months_between_charges": 12,
          "reported_amount": 106.38,
          "monthly_amount": 10.0,
          "in_effect": true,
          "monthly_grant": 150000,
          "manual_monthly_kudos": 0,
          "total_monthly_grant": 150000,
          "last_received": "2030-02-11T08:00:00+00:00",
          "next_due": "2030-03-11T08:00:00+00:00",
          "grants_behind": 0,
          "credit": "patron",
          "public_name": "Example Alias",
          "problems": []
        }
      ]
    },
    {
      "service": "stripe",
      "refreshed_at": "2030-03-01T09:30:02.118000+00:00",
      "last_failure_at": "2030-03-01T10:00:02.930000+00:00",
      "last_failure_class": "APIConnectionError",
      "is_stale": true,
      "supporter_count": 1,
      "problem_count": 1,
      "supporters": [
        {
          "service": "stripe",
          "source_id": "sub_example",
          "name": "Example Subscriber",
          "email": "subscriber@example.com",
          "user_id": null,
          "username": null,
          "linked_by": null,
          "tier": "Recognised",
          "months_between_charges": 1,
          "reported_amount": null,
          "monthly_amount": null,
          "in_effect": false,
          "monthly_grant": 0,
          "manual_monthly_kudos": null,
          "total_monthly_grant": null,
          "last_received": null,
          "next_due": null,
          "grants_behind": null,
          "credit": "none",
          "public_name": null,
          "problems": ["unlinked"]
        }
      ]
    }
  ]
}
```

## Refresh jobs

| Service | Job in `horde/database/threads.py` | Interval | Stale after | Redis report key | Redis failure key |
| --- | --- | --- | --- | --- | --- |
| Patreon | `store_patreon_members` | 60 min | 120 min | `patreon_report` | `patreon_report_failure` |
| Stripe | `store_stripe_members` | 30 min | 60 min | `stripe_report` | `stripe_report_failure` |

Each job writes the benefits cache (`patreon_cache` or `stripe_cache`) before saving the report. A report error
does not undo the cache update. Each successful report replaces the previous membership list, removing former
members. Other servers can read a local copy of the Redis report for a few seconds after an update.

If the report stops updating, check the job logs and Redis writes even if `last_failure_at` has not changed.
A stopped job cannot record a failure, and the Redis client can log a failed write without raising an exception.
The failure record stores the error class because messages can contain personal data. `UnexpectedResponse` means
the Patreon response lacked the `data` field.

### Implementation

- `horde/supporter_report.py` defines the saved fields, failure records and staleness checks.
- `horde/database/threads.py` builds the reports. The refresh logs changes to `unlinked`, `unreadable`,
  `unknown_tier` and `no_alias` by member or subscription ID.
- `get_supporters_view` in `horde/supporters.py` adds account and cache data at request time. It checks
  `user_not_found`, `not_loaded`, `both_services` and `grants_behind`. The remaining labels come from the report.
- `User.calculate_monthly_kudos` and `User.receive_monthly_kudos` in `horde/classes/base/user.py` calculate
  and issue grants. See the [kudos accounting reference](kudos_accounting.md).
- `OperationsSupporters` in `horde/apis/v2/supporters.py` handles requests. The response models are in
  `horde/apis/models/v2.py`. The [moderation endpoints](moderation_operations.md) have separate access rules.
- `tests/unit/test_patreon_members.py` covers Patreon reports and grant dates.
  `tests/integration/test_supporters_view.py` covers the endpoint and Stripe reports.
