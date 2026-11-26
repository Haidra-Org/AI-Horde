---
status: accepted
date: 2026-11-26
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Quote, hold and charge text requests from one price

## Context and Problem Statement

A text request is priced by three separate formulas:

- The dry-run quote multiplies `max_length` by a context factor computed from `max_context_length`, and divides by
  100.
- The hold, the kudos reserved from the requester's balance at admission, is `max_length` times the multiplier of the
  largest requested model, divided by 21. It does not include a context factor.
- The charge at completion is also the worker's reward. It multiplies the output tokens by a parameter bonus and the
  model multiplier, divides by 125, and applies a context factor computed from the prompt. The prompt is counted up
  to `max_length` tokens.

The requester also pays a horde tax of 1 when the request is activated, and a burn of 1 for each generation. A known
model is a model listed in the model reference. Its multiplier is its parameter count in billions.

The charge can exceed the hold, because the hold does not include the context factor. For a known model, the charge
is about `0.168 × parameter bonus × context factor` times the hold. On a 13B model this is above 1 once the counted
prompt reaches about 4,000 tokens. A trusted worker on an unknown model is charged
`output × context factor × 2.7 / 100`, against a hold of `max_length / 21`. This is above 1 once the counted prompt
reaches about 670 tokens. For example, a request with `max_length` 800 and a long prompt holds 38.10 kudos and is
charged 44.

A charge above the hold is debited without a reservation. The requester then spends kudos that were not held, and the
quote shown to the client differs from both the hold and the charge.

How should a text request be priced so that the quote, the hold and the charge agree?

## Decision Drivers

- A settled request is never debited more than its hold.
- A client can read the most that a request can cost before submitting it.
- The worker's reward stays equal to the requester's charge.
- The dry-run quote cache stays keyed on the request's parameters.
- A long prompt does not raise the reward beyond the price of the worker's output.
- Every caller uses one formula.

## Considered Options

- Keep the three formulas and raise the hold.
- One price function, with the admission bound computed from the parameters at `max_length`.
- One price function, with the admission bound computed from the estimated prompt.
- Cap the charge at the hold.
- Compute the context factor from the whole prompt.

## Decision Outcome

Chosen option: "One price function, with the admission bound computed from the parameters at `max_length`".

One function prices a text generation. It is the charge formula used at completion, unchanged:

- On a known model, a generation costs `output × parameter bonus × multiplier / 125 × context factor`. The price is
  cut to 30% on an unvalidated backend.
- On an unknown model, a generation by a trusted worker costs `output × context factor × 2.7 / 100`. A generation by
  an untrusted worker costs the context factor alone.

The context factor is computed from the prompt, counted up to `max_length` tokens. The ÷100 quote and the ÷21 hold
are removed.

The admission bound is the price at its worst case, computed from the request's parameters only. Output and prompt
are both counted at `max_length`. The model term is the highest among the requested models, with an unknown model
counted at the larger of its two unknown-model prices. The backend factor is 1.

A request without a model may be served by any commodity worker
([ADR 0046](0046-route-text-requests-without-a-model-to-commodity-workers.md)). Its model term is the largest of
the price at the commodity ceiling and the two unknown-model prices, because a commodity worker can serve a known
model up to the ceiling or an unknown model.

The bound is `n × (price + 1) + activation tax`. It covers every debit made for the request: the burn of 1 for each
generation, and the horde tax charged at activation, including any style surcharge.

The quote, the hold and the `max_kudos` cap all use the bound, so a client is quoted the amount that is held. A dry
run and a queued request both return the quote, and the API describes it as the most the request can be charged. The
charge at completion is the price of the generation actually produced, and it is never more than the bound of the
same request.

The dry-run quote cache is keyed on the inputs of the bound alone: `max_length`, `n`, the models, the style
surcharge and matched targeting. Other params do not split the cache.

A request served under `HORDE_REQUIRE_MATCHED_TARGETING` is priced at 0.1 per generation, as before, in the same
function.

`WaitingPrompt.consumed_kudos` is stored with two decimals, like each ledger debit. The recorded charge can then be
compared with the hold without rounding to whole kudos.

### Consequences

- A request is never debited more than its hold.
- A short prompt with a long `max_length` holds as much as a long prompt with the same `max_length`. The unused part
  of the hold is released at completion.
- `max_context_length` does not affect the quote. The prompt term is bounded by `max_length`.
- Long-context requests on large models hold more kudos than under the ÷21 hold. More requests above the free
  allowances are therefore refused for insufficient kudos.
- The worker's reward does not change.

## Pros and Cons of the Options

### Keep the three formulas and raise the hold

- Good, because it changes the least code.
- Bad, because the quote stays a third number, which does not match the hold or the charge.
- Bad, because every later change to the charge must be repeated in the hold by hand.

### One price function, bound from the parameters at `max_length`

- Good, because the quote, the hold, the cap and the charge use one formula.
- Good, because the bound does not depend on the prompt, so the quote cache stays keyed on parameters.
- Bad, because a short prompt holds as much as a long one with the same `max_length`.

### One price function, bound from the estimated prompt

- Good, because holds for short prompts are smaller.
- Bad, because the quote cache key would need the prompt length, so most dry runs would miss the cache.
- Bad, because the admission estimate uses 3 characters per token and the charge uses 4, so the bound would need a
  margin.

### Cap the charge at the hold

- Good, because holds stay as they are.
- Bad, because the cap also lowers the worker's reward, which is the same number.
- Bad, because the quote still does not match the hold or the charge.

### Compute the context factor from the whole prompt

- Good, because the price would grow with the input processed by the worker.
- Bad, because the reward for the same output grows up to 15 times, from 1.65 at a 512-token prompt to 30 at about
  19,700 tokens.
- Bad, because the free input allowance makes prompts up to 16,384 tokens free on an idle queue. The minimum-balance
  floor then forgives the requester's debit while the worker is paid in full, so an owner could create kudos with
  free requests to their own worker.
- Bad, because an untrusted worker on an unknown model would be paid the full context factor for each job, and the
  speed check skips unknown models.
- Bad, because a chat prompt is the flattened messages, which do not include image tokens.

## Confirmation

`tests/unit/test_kobold_text_wp.py` pins the price on each path and the bound. `tests/unit/test_text_pricing.py`
checks that the price does not fall when an input grows and that no generation is charged more than its bound, for
every model that may serve the request. `tests/integration/test_kudos_request_activation.py` checks that full-length
generations on a long prompt are charged within the hold, for a known model, an unknown model and two generations,
and that the hold equals the quote. `tests/unit/test_dry_run_kudos_quote.py` pins the quote cache key.

## More Information

[ADR 0037](0037-size-the-free-output-allowance-by-the-estimated-wait.md) and
[ADR 0043](0043-bound-free-input-by-a-wait-sized-allowance.md) decide when a request must hold kudos. This record
decides how much it holds, and amends both. It also amends the quote of
[ADR 0027](0027-price-chat-generations-by-the-text-output-estimate.md), whose charge it keeps.
[ADR 0046](0046-route-text-requests-without-a-model-to-commodity-workers.md) limits the workers that may serve a request
without a model, so the bound of such a request can use a fixed multiplier.
