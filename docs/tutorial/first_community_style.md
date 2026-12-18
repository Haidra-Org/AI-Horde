---
title: "Generate an image with a community style"
summary: "Try a community style on aihorde.net, see how it changes a lighthouse prompt and find your finished image."
topics: [generation, requests]
order: 10
audience: users
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Generate an image with a community style

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [generation](../topics.md#generation), [requests](../topics.md#requests)
<!-- END GENERATED: topics -->

Generate one picture of a lighthouse using a style someone else has shared.
You can try this in a browser without an account. Anonymous requests have lower priority
and stricter limits. You do not need permission to create styles.

## Choose a look

1. Open the [style browser](https://aihorde.net/details/styles/) and select **Image Styles**.
2. Search for `sketch`. If there are no matches, choose **Clear Filters** and pick another
   look you like. Open a result and note its name.
3. Read **Prompt Template**. Choose a style that uses `{p}` and `{np}` without extra inputs.
   The Horde replaces `{p}` with your subject and `{np}` with details you want to avoid.

For example, if the template starts with `ink sketch of {p}`, you only need to enter
`a lighthouse` to get the prompt `ink sketch of a lighthouse`.

## Generate one image

1. Choose **Use this style**. In the image studio, check that the selected style matches the
   name you noted. If it is missing, look for it under **Community styles**.
2. Enter `a lighthouse on a rocky shore` in **Prompt**. Leave the negative prompt empty.
3. Set **Batch count** to 1. Check the estimated cost if you are signed in.
   AI Horde uses points called kudos. Using someone else's style adds 2 kudos to the quote.
4. Choose **Generate 1 image**. If a review opens, check the prompt and confirm.

## Check the result

**Queued** means the request is waiting for a worker, a volunteer computer that generates
images. Leave the request open. When the picture appears under **Results**, compare it with
the description of the style. A sketch might show outlines or hatching. The exact drawing
depends on the model and can vary each time.

If the studio reports that a worker is unavailable, try another style with a different model.
If you see **Generation failed**, check the message against
[common request errors](../how-to/use_a_style.md#fix-a-request) before retrying.

You can keep the style selected and change the subject, or choose **Clear style** to remove it.
To save a look of your own, [create your first image style](first_style.md).
