---
status: accepted
date: 2026-11-26
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Route text requests without a model to commodity workers

## Context and Problem Statement

A text request without a model is offered to every text worker, whatever model the worker serves. The requester
accepted any model, so the model used for the request depends on which worker pops it first. A worker serving a very
large model then spends its time on a request that did not specify its model. That time is taken from requests for
the large model.

ADR 0045 bounds a request's hold by the price on the costliest model that may serve it. For a request without a
model, that is the largest model served by any worker. With a bound that large, most such requests would be refused
for insufficient kudos. With a smaller bound, a request served by a large model could be charged more than the hold.

Which workers should serve a text request without a model?

## Decision Drivers

- A request without a model is served by the models run by most of the fleet.
- Large-model workers spend their time on requests for their model.
- The hold of a request without a model covers its charge, as ADR 0045 requires.
- The rule depends on the models advertised by a worker, so the worker's operator can tell which requests the worker
  will be offered.

## Considered Options

- Offer the request to every worker, and record a charge above the hold.
- Offer the request to every worker, and cap its charge at the hold.
- Offer the request only to workers whose models are at or below a commodity ceiling.

## Decision Outcome

Chosen option: "Offer the request only to workers whose models are at or below a commodity ceiling".

The commodity ceiling is a model multiplier set by `HORDE_TEXT_COMMODITY_MULTIPLIER_CEILING`, 32 by default. The
default includes the 30B class of models. An operator can move the ceiling without a release as the fleet changes.

A worker is a commodity worker when every model advertised by the worker has a multiplier at or below the ceiling. A
model missing from the model reference counts as commodity, because its size is not known.

A request without a model is offered only to commodity workers. The pop query, the worker's `can_generate` check, and
the availability and wait estimates all apply the same rule. ADR 0045 bounds such a request by the price at the
ceiling, or by an unknown-model price when that is larger.

### Consequences

- A worker that advertises a model above the ceiling does not receive requests without a model, even when it also
  advertises smaller models.
- A request without a model holds the larger of the price at the ceiling and the unknown-model prices. Its charge,
  priced at the model that served it, is never more than the hold.
- A large unknown model can still serve a request without a model, because its size is not known.
- A request without a model waits longer when only large-model workers are idle.

## Pros and Cons of the Options

### Offer the request to every worker, and record a charge above the hold

- Good, because routing does not change.
- Bad, because a request served by a large model can be charged several times the hold. A 123B model is charged
  about 5 times the hold at a ceiling of 32.
- Bad, because large-model workers still serve requests that did not specify their model.

### Offer the request to every worker, and cap its charge at the hold

- Good, because routing does not change and the hold always covers the charge.
- Bad, because the charge is the worker's reward, so a large-model worker is paid at a smaller model's price for the
  same work.
- Bad, because large-model workers still serve requests that did not specify their model.

### Offer the request only to workers at or below a commodity ceiling

- Good, because the hold covers the charge without capping the reward.
- Good, because large-model workers serve only requests for their model.
- Bad, because a worker that advertises one large model beside small ones does not receive any of these requests.

## Confirmation

`tests/unit/test_text_worker_eligibility.py` checks the worker rule for a commodity model, an unknown model, a model
above the ceiling and a large model beside a small one. It also checks the availability count, the pop query and the
wait estimate's competing work for a request without a model.

## More Information

[ADR 0045](0045-quote-hold-and-charge-text-requests-from-one-price.md) defines the price and the bound. This record
makes the bound of a request without a model finite by limiting the workers that may serve it.
