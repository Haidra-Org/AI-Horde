---
title: "Use a style"
summary: "Find image and text styles, switch styles in the studio and troubleshoot ignored settings, model restrictions and missing inputs."
topics: [generation, requests]
order: 10
audience: users
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Use a style

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [generation](../topics.md#generation), [requests](../topics.md#requests)
<!-- END GENERATED: topics -->

Open the [style browser](https://aihorde.net/details/styles/) to find a saved prompt template,
settings and models. To follow one example from start to finish,
[generate your first image with a community style](../tutorial/first_community_style.md).

## Find a style

Choose **Image Styles** or **Text Styles**. Search by name, use **Filter by Tag** to find a
particular look or **Filter by Model** to find styles for a model you already use.
Open a result and check **Description**, **Prompt Template** and **Compatible Models**.

The Horde puts your input at `{p}`. For images, `{np}` holds your negative prompt, which
describes details to avoid. For a template such as `ink sketch of {p}###{np}`, enter
`a lighthouse` in **Prompt**. The template already supplies the drawing technique.

For variety, choose **Collections**. When an app sends a collection as the style, the Horde
randomly selects one member that accepts the supplied template fields. Choose an individual
style to keep the same template across requests.

## Generate or switch image styles

1. Open an image style and choose **Use this style**. Check the selected name in the studio.
2. Enter your subject in **Prompt**. Set **Batch count** to 1 for a single image.
3. Check the cost before choosing **Generate 1 image**. Confirm if a review opens.
   Wait for the image under **Results**. If the request fails, [check the error](#fix-a-request).
4. To try another look, keep the prompt and choose a different style under **Community styles**.
   Choose **Clear style** to remove the selection. Check your settings before generating again.

AI Horde measures request costs in kudos. Someone else's style adds 2 kudos to the quote.
A creator can sponsor a request, but your account can still be charged if the shared key
cannot fund it. See [who pays](../explanation/styles.md#who-pays).

## Use a text style

The image studio cannot run a text style. Open **Text Styles** and choose a style.
Copy its ID from **Show JSON** and paste it into the style field of an app that supports
AI Horde text styles. The ID keeps working after a rename.

Enter your text and fill in any required fields, such as a tone or subject. Send the request
and check the reply against the template's instructions. If your app cannot supply a required
field, choose a simpler style or [send a text request through the API](use_style_endpoints.md#dry-run-a-request-under-the-style-and-read-resolved).

## Fix a request

| What happened | What to do |
| --- | --- |
| A setting had no effect | Check whether the style controls it. Clear the style to use your settings, then review the model and prompt. |
| The request exceeds a limit | Reduce the setting to the maximum in the error message or below it. |
| The model has the wrong baseline | Pick a model from the family in the error message. If the studio offers no choice, try a style with a fixed model. |
| A template field is missing or unknown | Fill in the required input or remove the extra field. Recheck the inputs after switching styles. |
| The style has the wrong type | Choose an image style for a picture or a text style for a written response. |
| A shared style is missing | Try the direct link. Unlisted styles do not appear in search. Ask the creator for the current ID if the link fails. |
| The result differs from the example | Compare the prompt, model and dimensions. Images can vary even with the same style. |

For details about a setting, see [which settings can change](../explanation/styles.md#which-settings-can-change).
To reuse settings from a result you like, [create a style](create_and_manage_a_style.md).
