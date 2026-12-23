---
title: "Create and manage a style"
summary: "Turn a prompt into a reusable template, test the style, share it by link or list it publicly, and manage who pays for requests."
topics: [generation, requests]
order: 20
audience: users
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Create and manage a style

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [generation](../topics.md#generation), [requests](../topics.md#requests)
<!-- END GENERATED: topics -->

Save a prompt you like as a style so you can change the subject without retyping the rest.
To create a style, you need a trusted AI Horde account or the customizer role. You can
request that role in the Horde's community channels. Anyone can
[try a community style](../tutorial/first_community_style.md).

## Turn a prompt into a template

Start with a result you like. Keep the model name and settings handy. For example, suppose you used
`ink sketch of a lighthouse, cross-hatching, monochrome` and a negative prompt of `colour, photograph`.

Replace the subject with `{p}`. Put the negative prompt after `###` and include `{np}` so someone
can supply more details to avoid. **Image templates require both markers**, even when the negative
prompt is empty.

```text
ink sketch of {p}, cross-hatching, monochrome###colour, photograph, {np}
```

For a text style, use `{p}` for the input. For example, `Summarize this in two sentences: {p}`
turns each passage into a request for a short summary.

## Create and test a style

1. Sign in to [your profile](https://aihorde.net/profile) with your API key and open **Styles**.
2. Choose **Image Styles** or **Text Styles** before selecting **Create Style**. To change the type
   later, create another style.
3. Enter a **Name** unique to your account. In **Description**, tell people what to enter.
   Paste your template into **Prompt Template**.
4. In **Compatible Models**, enter one to five model names. Start with the model from your original
   result so you can compare the two. Copy the settings you want to reuse, such as **Steps**,
   **Width** and **Height** for images.
5. Leave **Public** off while testing. The **Private** badge means the style is unlisted.
   Anyone with the name or ID can still use it. Keep sensitive text out of the template.
6. Choose **Create Style**. Review **Confirm Submission** and choose **Confirm & Submit**.

Open the saved style under **Styles** and check the template and models. If the name already
exists, change **Name**. If the server reports `StylePromptMissingVars`, check the braces and
required markers in [your template](#turn-a-prompt-into-a-template).

For an image style, choose **Use this style** and [test two subjects](../tutorial/first_style.md#try-a-second-subject).
For a text style, [send a passage through a text app](use_a_style.md#use-a-text-style).

## Edit or share a style

Open [your styles](https://aihorde.net/profile/styles), select the appropriate tab and choose
**Edit** on the style. Changes affect future requests for everyone who uses it. Copy the old
template and settings first if you might want to restore them.

- To share an unlisted style, open its detail page and copy the page address.
- To list it in the [community browser](https://aihorde.net/details/styles/), turn on **Public**.
  Mark adult content **NSFW**. Turn **Public** off to remove the listing. Existing links still work.

Choose **Save**, then **Confirm & Submit**. Reopen the style and check its badge. For a public
style, search for the name while signed out and check the creator's name too.

## Allow changes to the step count

Use this optional example on a new image style with **Steps** set to 25. It lets someone request
up to 40 steps while keeping your chosen dimensions. Changing steps can affect both cost and appearance.

After filling out the form, choose **Show JSON**. In **JSON Content**, add the following property
immediately after the opening brace, before the existing properties. Keep the comma after the block.

```text
"parameter_policy": {
  "override": "listed",
  "overridable": ["steps"],
  "ceilings": {"steps": 40}
},
```

Stay in JSON view through submission. Switching back to the form can drop fields without matching
controls. Choose **Create Style** and check the submission for `parameter_policy` before confirming.
Open the saved style's **Show JSON** view to verify the policy.

For an existing style, supplying a policy replaces the entire previous policy. See
[how to save a copy before editing](use_style_endpoints.md#change-a-style-with-patch).
The API guide also covers [testing overrides and model choice](use_style_endpoints.md#test-image-settings-and-model-choice)
and [adding named inputs](use_style_endpoints.md#create-a-text-style-with-a-policy-and-placeholders).

## Pay for other people's image requests

A shared key lets a style spend kudos from your account. The key's per-job size and concurrency
limits do not apply through a style. Before sharing, set [ceilings](../explanation/styles.md#which-settings-can-change)
on expensive settings that people can change, including the number of images.

1. In your profile, open **Shared Keys**. Set **Kudos limit** and **Expiry (days, -1 = never)**
   to a budget and duration you can afford. Choose **Create key** and copy the shared key ID.
2. Edit your image style. Enter the ID in **Shared Key ID**. Keep your personal API key out of this field.
3. Choose **Save** and confirm. Check the key's remaining balance in **Shared Keys** after use.

If the key expires, runs out of kudos or refuses a request, the Horde tries the sender's credentials.
People need a valid API key of their own, or the anonymous key, even while the style's key pays.
Explain this to people before they use the style. See [who pays](../explanation/styles.md#who-pays)
for the effect on the request cost.

## Delete a style

To keep existing links working, turn off **Public** instead. To remove the style permanently,
choose **Delete** on its card in [your styles](https://aihorde.net/profile/styles). Check the
name and confirm with **Delete**. Check that the card disappears. You cannot restore the style.
Future requests using its ID fail.
