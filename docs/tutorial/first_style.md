---
title: "Create your first image style"
summary: "Save an unlisted ink sketch style on aihorde.net, then use it for a lighthouse and a fox without retyping the drawing instructions."
topics: [generation, requests]
order: 20
audience: users
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Create your first image style

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [generation](../topics.md#generation), [requests](../topics.md#requests)
<!-- END GENERATED: topics -->

Save one ink sketch template and use it for two different pictures. You need an AI Horde
account with trusted status or the customizer role, its API key and enough kudos for two
image requests. If you lack permission to create styles, you can still
[try a community style](first_community_style.md).

## Set up the sketch

1. Open [your profile](https://aihorde.net/profile). If prompted, enter your key in **API Key**
   and choose **View Profile**.
2. Open **Styles**, select **Image Styles** and choose **Create Style**.
3. Fill in the following fields. Leave **Public** off. An unlisted style has a **Private**
   badge, but anyone with the name or ID can use it.

| Field | Example |
| --- | --- |
| **Name** | `my-ink-sketch` |
| **Description** | `Enter a subject for a monochrome ink sketch.` |
| **Prompt Template** | `ink sketch of {p}, cross-hatching, monochrome###colour, photograph, {np}` |
| **Compatible Models** | `AlbedoBase XL (SDXL)` |
| **Width** and **Height** | `1024` each |
| **Steps** | `25` |

The model and size are an example for Stable Diffusion XL. If the model is unavailable,
choose another available XL model. Using one model keeps the comparison simple.

The template needs both markers. The Horde inserts your subject at `{p}`. Everything after
`###` describes what to avoid. The `{np}` marker lets you add to that list when generating.

Choose **Create Style**. Check the template and model in **Confirm Submission**, then choose
**Confirm & Submit**. Look for the new card under **Image Styles**. If the name already exists,
choose a different one. If the server requires a customizer or trusted account, request the
customizer role in the Horde's community channels.

## Draw a lighthouse

1. Open the saved card. Check **Prompt Template** and **Compatible Models**, then choose
   **Use this style**.
2. Check the selected name in the studio. Enter `a lighthouse` in **Prompt** and set
   **Batch count** to 1.
3. Choose **Generate 1 image** and confirm if prompted. Wait for the picture under **Results**.

The positive prompt now reads `ink sketch of a lighthouse, cross-hatching, monochrome`.
The model may still produce colour or photographic details. If the studio reports a failure,
[check the request error](../how-to/use_a_style.md#fix-a-request). If the model lacks an
available worker, [edit the style](../how-to/create_and_manage_a_style.md#edit-or-share-a-style)
to use another XL model and reopen it.

## Try a second subject

Keep the same style selected. Replace **Prompt** with `a sleeping fox` and generate one more
image. Compare the two results. You supplied a different subject while reusing the drawing
instructions, model, dimensions and step count.

If the fox looks different from the lighthouse in more than subject, check that the same style
was selected for both. A style reuses the instructions. It cannot guarantee identical line
work or shading.

You can keep using the unlisted style. To let others find it or to remove it, see
[how to share a style](../how-to/create_and_manage_a_style.md#edit-or-share-a-style)
and [how to delete it](../how-to/create_and_manage_a_style.md#delete-a-style).
