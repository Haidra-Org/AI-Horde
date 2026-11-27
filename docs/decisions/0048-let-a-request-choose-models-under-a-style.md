---
status: accepted
date: 2026-12-18
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Let a request choose models under a style

## Context and Problem Statement

A style stores a prompt template, params and a list of models. Applying a style replaces the request's
models with the style's models. A style's `parameter_policy` can already say which params a request
may set, but it cannot say that a request may choose models.

Two kinds of user need the request to choose. An author whose template and params work across a model
family has to publish one style per model. A frontend cannot offer a model picker under a style,
because the horde ignores the picked model.

A free choice of models is unsafe in two ways. An image style's params are only valid for some
baselines, so a model with another baseline can fail validation or produce poor output. A style can
also be funded by its owner's shared key, and the key's owner may have limited the key to a list of
models.

Styles exist in production, and most of them do not have a policy. How can a request choose models
under a style without changing how any existing style or client behaves?

## Decision Drivers

- A style that does not use the new declaration behaves exactly as before. This holds for a style
  without a policy, for a policy stored before the change under any override mode, and for a client
  that does not know the new keys.
- The style's author decides which models are compatible with the style's params.
- The owner of a style's shared key keeps control over the models paid for by the key.
- Text and image styles use one mechanism.
- Each key of the declaration can be understood from its name and its values.
- A client learns the accepted values from the published style contract
  ([ADR 17](0017-protect-koboldcpp-placeholders-and-publish-the-style-contract.md)).
- A model reaches a styled request through the same request parsing as an unstyled request.

## Considered Options

- Keep the models fixed and publish one style per model
- Add a `models` block to the policy that says who chooses the models, with an optional baseline
- Treat `models` as another entry in the policy's `overridable` and `locked` lists
- Store a list of alternative models on the style
- Infer the baseline from the style's models

## Decision Outcome

Chosen option: "Add a `models` block to the policy that says who chooses the models, with an optional
baseline", because it is the only option that leaves every existing style unchanged while giving the
author a limit that stays correct as models are added.

`parameter_policy` accepts an optional `models` block with three keys:

- `chosen_by` is `style` or `request`, and defaults to `style`. Under `style` the request's models are
  ignored and the style's models are used, as for a style without the block. Under `request` the
  request's models are used when it sends any, and the style's models are used otherwise.
- `baseline` is accepted on image styles only. Every model chosen by the request must have that
  baseline in the image model reference.
- `enforce_baseline` is a boolean, and defaults to true when `baseline` is set. When it is false, the
  baseline is published to clients and is not enforced on the request.

The block is independent of the `override` mode. `override: all` applies to params and does not let
the request choose models, so a policy stored before the change keeps its meaning.

The baseline is enforced on the request's models when the request arrives, and on the style's models
when the style is written. A create or a `PATCH` that would leave the style with a model outside its
declared baseline is refused, whether the `PATCH` changes the models or the policy. A request that
does not choose models therefore runs on models with the declared baseline.

An image request that leaves out `models` gets the request parser's default model, `stable_diffusion`,
as it does without a style. Under `chosen_by: request` that default counts as the request's choice. An
image request sends an empty `models` list to use the style's models. A text request does not have a
default model, so leaving out `models` has the same effect as an empty list.

A request records whether its models came from the style. The model allowlist of a style's shared key
is skipped for the style's models, as before, and is applied to models chosen by the request
([ADR 44](0044-shared-key-policies-and-account-links.md)).

The published style contract lists the accepted `chosen_by` values and baselines for each style type,
and its `schema_version` is 2. The policy is stored in the existing JSON column.

### Consequences

- Good: One style serves a model family, and a frontend can offer a model picker under a style.
- Good: A style without a `models` block, including every style stored before the change, resolves its
  models as before. The stored policy and the style endpoints' responses for such a style do not gain
  a key.
- Good: The baseline limit stays correct as models are added to or removed from the model reference.
- Good: The owner of a style's shared key keeps the key's model allowlist when a request chooses.
- Bad: An image client that leaves out `models` under `chosen_by: request` runs on the default model
  and not on the style's models. Under an enforced baseline other than `stable_diffusion_1` the same
  request is refused. A client has to send an empty list to get the style's models.
- Bad: The baseline of a model without a reference record is resolved from its name suffix, and is
  `stable_diffusion_1` when the suffix does not match. The baseline check is as accurate as that
  resolution.
- Bad: A deployment that predates the change does not validate a stored policy with a `models` block,
  so it refuses requests under such a style. A rollback after authors have used the block makes those
  styles unusable until the newer version is deployed again.
- Bad: The author's params are not checked against the models chosen by the request beyond the
  baseline. A style can still produce poor output on a model of the right baseline.
- Neutral: The price of a text request under a style depends on the models it runs on, so it varies
  with the request's choice under `chosen_by: request`.

## Pros and Cons of the Options

### Keep the models fixed and publish one style per model

- Good: No change to the policy or to the request path.
- Bad: An author maintains a copy of the template and params for each model, and each copy drifts.
- Bad: A frontend cannot offer a model picker under a style.

### Treat `models` as another entry in the policy's `overridable` and `locked` lists

- Good: The policy does not gain a new block.
- Bad: `override: all` on an existing style would start letting the request choose models, so stored
  styles would change behaviour on deploy.
- Bad: `models` is not a key of the params model, which is where the override lists take their
  vocabulary from.
- Bad: The lists cannot express a limit on the chosen models.

### Store a list of alternative models on the style

- Good: The author states exactly which models are allowed.
- Bad: The list goes stale as the model reference changes, and every author has to maintain it.
- Bad: The compatibility that matters for a style's params is the baseline, which the list restates
  one model at a time.

### Infer the baseline from the style's models

- Good: The author does not declare anything beyond `chosen_by`.
- Bad: A style with models of more than one baseline does not have a single inferred baseline.
- Bad: An author cannot allow any model, and cannot publish a baseline as advice without enforcing it.
- Bad: A change to the style's models would change the limit on requests without a change to the
  policy.

## Confirmation

`tests/unit/test_style_application.py::TestStyleModelResolution` fixes which models a styled request
runs on, and `TestPoliciesWithoutAModelsBlock` fixes that a policy of each mode that predates the block
ignores the request's models. `tests/unit/test_style_contract.py::TestModelPolicy` and
`TestStyleModelsMatchBaseline` fix the block's validation and the check on the style's models, and
`TestRoundTrip` fixes that a policy without the new keys is stored without them.
`tests/integration/test_image_style_application.py::TestImageStyleModelPolicy` and
`tests/integration/test_text_style_application.py::TestTextStyleModelPolicy` check the same through
the request endpoints, including an image request that leaves out `models`.

## More Information

The [style contract reference](../reference/style_contract.md#models) states the enforced rules, and
[Add styles to a frontend](../how-to/add_styles_to_a_frontend.md) describes the controls a client
offers. Requests without a model are routed as described in
[ADR 46](0046-route-text-requests-without-a-model-to-commodity-workers.md). A styled text request
always has models, so that routing does not apply to it.
