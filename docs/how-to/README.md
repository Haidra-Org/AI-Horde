<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# How-to

Find steps for a specific task, from using a style to running a Horde deployment.
[Find a guide](../audiences.md) groups these procedures with related tutorials.

## Documents

<!-- BEGIN GENERATED: documents (gen_doc_index.py) -->
### Generate images or text

| Document | Summary |
| --- | --- |
| [Use a style](use_a_style.md) | Find image and text styles, switch styles in the studio and troubleshoot ignored settings, model restrictions and missing inputs. |
| [Create and manage a style](create_and_manage_a_style.md) | Turn a prompt into a reusable template, test the style, share it by link or list it publicly, and manage who pays for requests. |

### Build an app

| Document | Summary |
| --- | --- |
| [Send text generation requests through the native API](send_text_generation_requests.md) | Submit a prompt to the native text API, choose models and parameters, poll the status, read or cancel the generations and handle errors. |
| [Send chat completions through the OpenAI-compatible front](send_chat_completions.md) | Configure an OpenAI client for the Horde, choose a model, send chat requests and handle tools, images, reasoning, streams and errors. |
| [Add chat completions to a web frontend](add_chat_to_a_frontend.md) | Call the chat front from a browser, parse streamed replies, run tool calls and display model limits and errors. |
| [Use the style endpoints](use_style_endpoints.md) | Read the published style contract, create text and image styles that declare a policy and placeholders, and send requests under them. |
| [Add style authoring and styled requests to a frontend](add_styles_to_a_frontend.md) | Build style authoring controls from the published style contract, build request inputs from a style's declarations, preview with a dry run, and handle collections and style errors. |
| [Update an existing style integration](update_a_style_integration.md) | The changes in AI Horde 5.1.13 that a client already using styles can observe, what to change for each, and how to check it. |
| [Add extended image controls to a frontend](extended_image_frontend.md) | Integrate sampler discovery, schedules, solver controls, expanded ControlNet types, and control-map annotations into an existing image frontend. |
| [List workers in a front end](list_workers_in_a_frontend.md) | Browse every registered worker one page at a time, load later pages, search and filter them, list an owner's workers, and handle the refusals by return code. |
| [Send requests on behalf of your users](send_requests_for_your_users.md) | Set up a service account for a bot or website, identify each user, forward their address with a proxy passkey, and handle refusals and leaked passkeys. |

### Run or develop a worker

| Document | Summary |
| --- | --- |
| [Write a minimal chat worker](write_a_minimal_chat_worker.md) | Run the example Python chat worker with an OpenAI-compatible backend, verify the token counter and check the worker declaration. |
| [Serve chat jobs from a text worker](serve_chat_jobs.md) | Add chat support to a text worker, declare capabilities, check prompt fit and submit replies or faults, with koboldcpp as an example. |

### Operate the Horde

| Document | Summary |
| --- | --- |
| [Run the OpenAI-compatible chat front](run_openai_chat_front.md) | Configure and run horde.oai, verify its model list and completions, and diagnose availability errors and lost submissions. |
| [Generation statistics operations](generation_statistics.md) | Seed the statistics counters, verify API figures, rotate raw tables, preserve Parquet archives and recover history. |
| [Kudos ledger operations](kudos_ledger_operations.md) | Operator procedures for the kudos ledger: deployment checks, monitoring, recovery, partition conversion, and event retention. |
| [Review linked accounts and registration signals](review_linked_accounts.md) | Turn on reCAPTCHA for the register page, tune its scores from the metrics, and read the linked-transfer, generation and registration events. |
| [Grant and revoke service accounts](manage_service_accounts.md) | For moderators: grant the service role, raise the generation limit, flag or block one user of a service, and revoke a service's access. |

### Contribute to the Horde

| Document | Summary |
| --- | --- |
| [Add a sampler, scheduler, solver control, or annotator](add_sampler_or_annotator.md) | Extend the image sampler and control-map vocabularies across hordelib, horde_sdk, AI-Horde, and the reGen bridge, in the order that keeps them compatible. |
| [Add an image baseline](add_image_baseline.md) | Publish the baseline record on the model reference, and add a bridge row only when a release adds the engine support. |
<!-- END GENERATED: documents -->
