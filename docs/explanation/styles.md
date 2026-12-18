---
title: "How styles work"
summary: "Follow an ink sketch from a short prompt to a worker request. See which settings can change, how the Horde picks a model and who pays."
topics: [generation, requests]
order: 40
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# How styles work

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [generation](../topics.md#generation), [requests](../topics.md#requests)
<!-- END GENERATED: topics -->

A style saves a prompt template, generation settings and a choice of models. You can change
the subject without retyping the instructions for each picture. A text style works the same
way for writing tasks, such as summarizing a passage.

You can [try a community style](../tutorial/first_community_style.md) without permission
to create one.

## What a style changes

Suppose you want a set of ink sketches. You save one model, a size of 1024 by 1024 pixels
and 25 steps. Steps control how many sampling iterations the model uses to produce an image.
Your [image template](../how-to/create_and_manage_a_style.md#turn-a-prompt-into-a-template) is

```text
ink sketch of {p}, cross-hatching, monochrome###colour, photograph, {np}
```

The Horde fills in the subject at `{p}` before sending the job to a worker.

| Your input | Positive prompt sent to the worker |
| --- | --- |
| `a lighthouse` | `ink sketch of a lighthouse, cross-hatching, monochrome` |
| `a sleeping fox` | `ink sketch of a sleeping fox, cross-hatching, monochrome` |

The negative prompt starts after `###`. It discourages colour and photographs. If you enter
`fog` as your negative prompt, the Horde adds it at `{np}`. Image styles require both markers.
Text styles require `{p}`. Either type can declare extra inputs, such as a mood or tone.

The worker receives the completed request. The same instructions can produce different pictures.

## Which settings can change

By default the sketch uses its saved size and step count. Sending 35 steps has no effect.
Apps often send default values even for untouched controls, so the Horde ignores a change
to a locked setting. An image style without a policy can inherit a missing width or height
from the request.

The creator can [allow changes to steps](../how-to/create_and_manage_a_style.md#allow-changes-to-the-step-count)
and set a ceiling of 40. A ceiling limits values supplied by the request.

| Steps requested | Outcome with this policy |
| --- | --- |
| Omitted | The saved 25 steps apply. |
| 35 | The worker receives 35 steps. |
| 50 | The Horde rejects the request. Retry with 40 or fewer. |

A ceiling leaves the saved value alone. If the creator raises the saved count to 50, a request
that omits steps uses 50. The number of results always comes from the request and defaults
to one. A style may cap that number too.

## How the Horde picks a model

The style normally supplies the models, even when it allows changes to every generation setting.
The creator can separately let the request choose a model and restrict that choice to an image
model family, called a baseline. For example, an XL sketch can allow different Stable Diffusion
XL models while keeping a size chosen for that family.

When the request chooses, an app can send an empty list to keep the style's models. Omitting
the list on an image request selects the default `stable_diffusion` model, which can fail an XL
restriction. Text requests have no such default. The [API dry run](../how-to/use_style_endpoints.md#test-image-settings-and-model-choice)
shows which model and settings the Horde will use without generating an image.

## Who pays

The sender normally pays in kudos, AI Horde's points for generation. Using someone else's
style adds 2 kudos to the quote. The creator receives the amount actually collected when
the request enters the queue. A minimum balance can reduce that amount. Cancelling a queued
request does not refund the surcharge. Your own style has no surcharge.

A creator can [fund requests with a shared key](../how-to/create_and_manage_a_style.md#pay-for-other-peoples-image-requests).
If the key expires, runs out of kudos or excludes a request, the Horde tries the sender's
credentials instead. A style alone does not guarantee a free request.

## Sharing and collections

**Public** controls whether a style appears in community listings. Anyone with an unlisted
style's name or ID can use it. An ID survives a rename.

A collection groups several styles under one name. For each request, the Horde picks one
style at random from those that accept the supplied inputs. That style determines the prompt,
settings and any sponsorship. Use an individual style to keep the same template.

The [style contract](../reference/style_contract.md) lists the policy fields and error codes.
[The model choice decision](../decisions/0048-let-a-request-choose-models-under-a-style.md)
explains why model selection and settings have separate controls.
