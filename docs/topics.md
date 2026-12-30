<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Topics

The documentation grouped by subject, so the explanation, the reference, and the
procedure for one subject sit together.

<!-- Topics come from each document's front matter and the listing below is generated;
     a topic must be defined here before a document may use it. See CONTRIBUTING.md. -->

## Vocabulary

- `accounting`: how a value movement is recorded, projected, and audited.
- `chat`: conversations sent in the OpenAI chat-completions shape: what a client sends, what a worker serves, and how the front maps between them.
- `generation`: what a generation request asks for, and how those choices shape the result.
- `kudos`: the kudos economy: what is earned, charged, and priced.
- `moderation`: how prompts are filtered, what the submitter can read back, and what evidence is retained for moderators.
- `operations`: procedures an operator runs against a deployment.
- `requests`: how generation requests progress, match workers, and expose status.
- `workers`: how worker capabilities and availability affect request execution.

## By topic

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
### accounting

- Explanation: [Kudos accounting, projection, and concurrency](explanation/kudos_accounting.md)
- Explanation: [Kudos event retention](explanation/kudos_retention.md)
- How-to: [Kudos ledger operations](how-to/kudos_ledger_operations.md)
- Reference: [Operational constants](reference/operational_constants.md)
- Reference: [Kudos accounting reference](reference/kudos_accounting.md)

### chat

- Explanation: [Chat requests on the Horde](explanation/chat_requests.md)
- How-to: [Write a minimal chat worker](how-to/write_a_minimal_chat_worker.md)
- How-to: [Send chat completions through the OpenAI-compatible front](how-to/send_chat_completions.md)
- How-to: [Serve chat jobs from a text worker](how-to/serve_chat_jobs.md)
- How-to: [Add chat completions to a web frontend](how-to/add_chat_to_a_frontend.md)
- Reference: [Chat wire examples](reference/chat_wire_examples.md)
- Tutorial: [Serve your first chat job with koboldcpp](tutorial/first_chat_worker.md)
- Tutorial: [Your first chat completion through the Horde](tutorial/first_chat_completion.md)

### generation

- Explanation: [Request feasibility and queue pressure](explanation/request_feasibility_and_queue_pressure.md)
- Explanation: [How styles work](explanation/styles.md)
- How-to: [Add a sampler, scheduler, solver control, or annotator](how-to/add_sampler_or_annotator.md)
- How-to: [Send text generation requests through the native API](how-to/send_text_generation_requests.md)
- How-to: [Use a style](how-to/use_a_style.md)
- How-to: [Generation statistics operations](how-to/generation_statistics.md)
- How-to: [Add an image baseline](how-to/add_image_baseline.md)
- How-to: [Create and manage a style](how-to/create_and_manage_a_style.md)
- How-to: [Use the style endpoints](how-to/use_style_endpoints.md)
- How-to: [Add style authoring and styled requests to a frontend](how-to/add_styles_to_a_frontend.md)
- How-to: [Update an existing style integration](how-to/update_a_style_integration.md)
- How-to: [Add extended image controls to a frontend](how-to/extended_image_frontend.md)
- Reference: [Service limits and behavioral constants](reference/service_limits.md)
- Reference: [Samplers and schedulers reference](reference/samplers_and_schedulers.md)
- Reference: [Image baseline policy reference](reference/baseline_policy.md)
- Reference: [Image model reference loader](reference/model_reference.md)
- Reference: [Style contract reference](reference/style_contract.md)
- Reference: [Request scheduling telemetry and forecasts](reference/request_scheduling.md)
- Tutorial: [Generate an image with a community style](tutorial/first_community_style.md)
- Tutorial: [Create your first image style](tutorial/first_style.md)

### kudos

- Explanation: [Kudos accounting, projection, and concurrency](explanation/kudos_accounting.md)
- Explanation: [Kudos event retention](explanation/kudos_retention.md)
- Explanation: [Shared keys and linked accounts](explanation/shared_keys_and_linked_accounts.md)
- How-to: [Add an image baseline](how-to/add_image_baseline.md)
- How-to: [Kudos ledger operations](how-to/kudos_ledger_operations.md)
- Reference: [Service limits and behavioral constants](reference/service_limits.md)
- Reference: [Shared keys and account links reference](reference/shared_keys_and_account_links.md)
- Reference: [Supporters view reference](reference/supporters_view.md)
- Reference: [Kudos accounting reference](reference/kudos_accounting.md)
- Reference: [Image baseline policy reference](reference/baseline_policy.md)

### moderation

- Explanation: [Shared keys and linked accounts](explanation/shared_keys_and_linked_accounts.md)
- Explanation: [Service accounts and proxied requests](explanation/service_accounts.md)
- How-to: [Review linked accounts and registration signals](how-to/review_linked_accounts.md)
- How-to: [Grant and revoke service accounts](how-to/manage_service_accounts.md)
- Reference: [Service limits and behavioral constants](reference/service_limits.md)
- Reference: [Operational constants](reference/operational_constants.md)
- Reference: [Prompt provenance reference](reference/prompt_provenance.md)
- Reference: [Moderation operations reference](reference/moderation_operations.md)
- Reference: [Shared keys and account links reference](reference/shared_keys_and_account_links.md)
- Reference: [Service accounts reference](reference/service_accounts.md)

### operations

- How-to: [Run the OpenAI-compatible chat front](how-to/run_openai_chat_front.md)
- How-to: [Generation statistics operations](how-to/generation_statistics.md)
- How-to: [Kudos ledger operations](how-to/kudos_ledger_operations.md)
- How-to: [Review linked accounts and registration signals](how-to/review_linked_accounts.md)
- How-to: [Grant and revoke service accounts](how-to/manage_service_accounts.md)
- Reference: [Operational constants](reference/operational_constants.md)
- Reference: [Moderation operations reference](reference/moderation_operations.md)
- Reference: [Shared keys and account links reference](reference/shared_keys_and_account_links.md)
- Reference: [Service accounts reference](reference/service_accounts.md)
- Reference: [Supporters view reference](reference/supporters_view.md)
- Reference: [Request scheduling telemetry and forecasts](reference/request_scheduling.md)
- Reference: [Chat front reference](reference/chat_front.md)
- Reference: [Outbound requests reference](reference/outbound_requests.md)

### requests

- Explanation: [Request feasibility and queue pressure](explanation/request_feasibility_and_queue_pressure.md)
- Explanation: [Chat requests on the Horde](explanation/chat_requests.md)
- Explanation: [Service accounts and proxied requests](explanation/service_accounts.md)
- Explanation: [How styles work](explanation/styles.md)
- How-to: [Run the OpenAI-compatible chat front](how-to/run_openai_chat_front.md)
- How-to: [Send text generation requests through the native API](how-to/send_text_generation_requests.md)
- How-to: [Use a style](how-to/use_a_style.md)
- How-to: [Create and manage a style](how-to/create_and_manage_a_style.md)
- How-to: [Send chat completions through the OpenAI-compatible front](how-to/send_chat_completions.md)
- How-to: [Add chat completions to a web frontend](how-to/add_chat_to_a_frontend.md)
- How-to: [Use the style endpoints](how-to/use_style_endpoints.md)
- How-to: [Add style authoring and styled requests to a frontend](how-to/add_styles_to_a_frontend.md)
- How-to: [Update an existing style integration](how-to/update_a_style_integration.md)
- How-to: [Send requests on behalf of your users](how-to/send_requests_for_your_users.md)
- Reference: [Service limits and behavioral constants](reference/service_limits.md)
- Reference: [Operational constants](reference/operational_constants.md)
- Reference: [Prompt provenance reference](reference/prompt_provenance.md)
- Reference: [Moderation operations reference](reference/moderation_operations.md)
- Reference: [Service accounts reference](reference/service_accounts.md)
- Reference: [Style contract reference](reference/style_contract.md)
- Reference: [Chat requests reference](reference/chat_requests.md)
- Reference: [Chat wire examples](reference/chat_wire_examples.md)
- Reference: [Request scheduling telemetry and forecasts](reference/request_scheduling.md)
- Reference: [Chat front reference](reference/chat_front.md)
- Reference: [Outbound requests reference](reference/outbound_requests.md)
- Tutorial: [Generate an image with a community style](tutorial/first_community_style.md)
- Tutorial: [Your first chat completion through the Horde](tutorial/first_chat_completion.md)
- Tutorial: [Create your first image style](tutorial/first_style.md)

### workers

- Explanation: [Request feasibility and queue pressure](explanation/request_feasibility_and_queue_pressure.md)
- Explanation: [Chat requests on the Horde](explanation/chat_requests.md)
- How-to: [Write a minimal chat worker](how-to/write_a_minimal_chat_worker.md)
- How-to: [Add an image baseline](how-to/add_image_baseline.md)
- How-to: [Serve chat jobs from a text worker](how-to/serve_chat_jobs.md)
- How-to: [List workers in a front end](how-to/list_workers_in_a_frontend.md)
- Reference: [Service limits and behavioral constants](reference/service_limits.md)
- Reference: [Operational constants](reference/operational_constants.md)
- Reference: [Worker listing reference](reference/worker_listing.md)
- Reference: [Image baseline policy reference](reference/baseline_policy.md)
- Reference: [Image model reference loader](reference/model_reference.md)
- Reference: [Chat requests reference](reference/chat_requests.md)
- Reference: [Chat wire examples](reference/chat_wire_examples.md)
- Reference: [Request scheduling telemetry and forecasts](reference/request_scheduling.md)
- Tutorial: [Serve your first chat job with koboldcpp](tutorial/first_chat_worker.md)
<!-- END GENERATED: topics -->
