<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Reference

These pages specify API contracts and service behaviour, with code maps and tests for implementation details.

The concepts they assume (what a worker is, what a job's lifecycle means) are in
[`haidra-assets/docs`](../haidra-assets/docs/README.md).

## Documents

<!-- BEGIN GENERATED: documents (gen_doc_index.py) -->
| Document | Summary |
| --- | --- |
| [Service limits and behavioral constants](service_limits.md) | Request lifetimes, worker leases, admission thresholds, payload bounds, pricing units and retention rules, with rationale and implementation references. |
| [Operational constants](operational_constants.md) | Process budgets, scheduling and cache intervals, projection batches, retention controls and storage timeouts, with implementation references and rationale. |
| [Prompt provenance reference](prompt_provenance.md) | What each stored prompt value means, who may read the original submission, and why a missing original is never filled in. |
| [Moderation operations reference](moderation_operations.md) | Moderation evidence, retention and object storage, with API fields for event review, promotion queues and worker suspicion history. |
| [Shared keys and account links reference](shared_keys_and_account_links.md) | Shared key permissions and limits, network link records, and the registration and reporting policies that use them. |
| [Service accounts reference](service_accounts.md) | The service role, proxied_account, Proxied-For and the proxy passkey: accepted values, checks, rate limits, errors and the endpoints that use them. |
| [Supporters view reference](supporters_view.md) | Check which Horde accounts receive Patreon and Stripe benefits, investigate missing kudos and correct account links. |
| [Kudos accounting reference](kudos_accounting.md) | The mutation and consumption contract: accounting events, projection targets, reservations, the lock order, the read models, and event retention. |
| [Worker listing reference](worker_listing.md) | What the full worker list, the paged list of registered workers and an owner's worker list return to each caller, how a cursor walk behaves while workers change, and the list metrics. |
| [Samplers and schedulers reference](samplers_and_schedulers.md) | Sampler and scheduler controls, recorded SD1.5/SDXL measurements, compatibility caveats, work estimates, pricing and job leases. |
| [Image baseline policy reference](baseline_policy.md) | The two authorities a baseline-dependent request is checked against, what each one decides, and what applies to a baseline with no record. |
| [Image model reference loader](model_reference.md) | Where the image model reference comes from, how beta (pending) models are merged over it, the environment that configures both, and what the loader exposes. |
| [Style contract reference](style_contract.md) | Style parameter overrides, prompt placeholders and text context sizing, with endpoint validation, dry-run responses and implementation references. |
| [Chat requests reference](chat_requests.md) | Native chat routes, request fields, worker declarations, job payloads, submissions, pricing and progress streams, with implementation and test references. |
| [Chat wire examples](chat_wire_examples.md) | Checked JSON examples for native chat requests, OpenAI-compatible responses and worker pop, progress and submit routes. |
| [Request scheduling telemetry and forecasts](request_scheduling.md) | Assignment-pressure inputs, availability telemetry, shadow forecast retention and validation criteria for server maintainers. |
| [Chat front reference](chat_front.md) | Routes, settings, OpenAI-compatible request and response formats, stream behavior, availability errors and telemetry of the horde.oai service. |
| [Outbound requests reference](outbound_requests.md) | Which client-supplied URLs the horde requests, the address check every hop passes, and the timeouts, redirect limits and byte caps of image fetches and webhooks. |
<!-- END GENERATED: documents -->
