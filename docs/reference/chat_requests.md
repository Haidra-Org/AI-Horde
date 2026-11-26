---
title: "Chat requests reference"
summary: "Native chat routes, request fields, worker declarations, job payloads, submissions, pricing and progress streams, with implementation and test references."
topics: [requests, workers]
order: 100
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Chat requests reference

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [requests](../topics.md#requests), [workers](../topics.md#workers)
<!-- END GENERATED: topics -->

A chat request is a text request whose worker input is an OpenAI `messages` array instead of a prompt. It lives in
the text queue and shares the text worker pool. Queue position, kudos, upfront kudos, concurrency limits, statistics
and countermeasures apply to both native-text and chat requests. Only text workers that explicitly declare chat jobs 
on pop receive it. Native text requests, while defaulting to true, can be explicitly opted out by the worker,
which would effectively make it receive only chat requests.

For complete request and response bodies, see [Chat wire examples](chat_wire_examples.md).
For worker implementation steps, see [Serve chat jobs](../how-to/serve_chat_jobs.md). The sections below specify
the native API contract, followed by metrics and implementation references.

## Routes

| Method and path                            | Behavior                                                                   |
| ------------------------------------------ | -------------------------------------------------------------------------- |
| `POST /v2/generate/chat/async`             | Queue a chat request. `202` with `{id, kudos}`, plus `message` and `warnings` when the horde warns, as on the text route. `200` with `{id, kudos}` for a repeated operation key. See [Request accepted](chat_wire_examples.md#request-accepted) |
| `GET /v2/generate/chat/status/<id>`        | Full status, with each finished generation and its structured reply        |
| `DELETE /v2/generate/chat/status/<id>`     | Cancel, as for a text request. Returns the full status from before the cancel |

Use the chat routes to read or cancel a chat request. Every read route filters on `is_chat`: a chat request's id
returns `404 RequestNotFound` on the text status and request routes, and a text request's id does the same on the
chat routes. The chat routes do not include a stored-parameters route.

After mapping the body, the submit route runs the unchanged text submit path, so rate limits, concurrency, shared
keys, countermeasures, moderation, upfront kudos and context sizing all apply. The behaviour below does not change
the text route.

### Submission order

The route handles a submission in this order:

1. A body whose `Content-Length` is above `MAX_CHAT_BODY_BYTES` (36 MiB, `horde/chat_contract.py`) returns
   `413 RequestTooLarge` before it is parsed. A chunked body, which does not declare a length, is read only up to
   one byte past the limit and refused the same way.
2. The body is parsed and validated (below).
3. For a body with `horde.operation_key` and without `horde.dry_run`, the route looks up the key (see
   [Operation key](#operation-key)).
4. The admission flag is checked. A repeated operation key is handled before this check. With admission off, the
   route still returns `200` with the existing request, since a repeat does not create anything.
5. The checks shared by every generate route run: maintenance mode, authentication, the concurrency limit,
   countermeasures and moderation.
6. The model is checked (see [Known models](#known-models)). An unknown model returns `404`. A known model without
   an online chat worker returns `403 NoEligibleWorker`.
7. A `max_tokens` above the largest `max_length` declared by the online chat workers serving the models is lowered to
   that value (see [Context adjustments](#context-adjustments)).
8. The context is sized (`context_fit`) and the params are validated. The request is then created and activated as
   a text request is. A text request's context is sized before step 5. A chat request's context is sized after the
   model check, so a request for an unknown or unserved model gets that refusal even when its messages exceed the
   context. Moderation's rewrite is mirrored onto the messages before sizing, so `truncate_oldest` trims the screened
   and rewritten messages.

The `apikey` and `Client-Agent` headers are read as on text requests. Text and chat submit responses do not include
`is_possible`. If the request cannot be served by an online worker, the submit response includes a warning
`message`. The status route reports `is_possible`.

### Known models

A model is known if it appears in the text model reference (`model_reference.is_known_text_model`) or is declared
as the `model_id` by an online chat worker. A worker counts as online for 300 seconds after checking in.
The Horde checks the in-memory reference first and queries workers only when the model is absent from it.
If neither source includes the model, the route returns `404 UnknownChatModel`. This happens after authentication
and the concurrency check, but before context sizing or request creation, so the request does not incur the Horde
tax. Dry runs use the same check.

A known model without an online chat worker returns `403 NoEligibleWorker` at the same point, dry runs included.
The message describes availability at the time of the request:

- One model: `No worker is currently serving the model 'llama-3-8b'.`
- Several models, none of them served: `No worker is currently serving any of the models 'llama-3-8b', 'qwen3-14b'.`

The body does not include `impossible_reason`.

The check runs once per submission. It uses `get_highest_text_worker_limits` in `horde/database/functions.py`, the
same query as the context growth bound. The query returns the number of online chat workers serving any requested
model, and their largest chat context and `max_length`.

A text request for an unserved model is accepted and waits. A chat request is refused instead, because a chat client
waits for the reply within one call. Without a serving worker, the request would still fail later: a long prompt as
`PromptExceedsContext`, and a short one after the front's grace runs out.

Every entry of `models` has to be known. The whole request is refused at the first unknown entry with
`404 UnknownChatModel`, whose message starts with the entry's quoted path, such as `'models[1]'`. An unknown entry is
not dropped, since the request served would then differ from the one sent.

### Operation key

`horde.operation_key` is a UUID sent by a native caller, normally the OpenAI-compatible front, to identify one
submission ([ADR 0026](../decisions/0026-classify-client-retries-and-recover-submits-by-operation-key.md)).
It is claimed for the submitting user, or the owner of a shared key when one is used:

- The route looks up the operation key for the authenticated user before the shared generation checks, so a
  repeated submission is handled before the concurrency limit and any availability or model check. With the same
  fingerprint, the route returns `200` with the first request's `{id, kudos}` and does not queue or charge anything,
  even after the request's workers went offline. With a different fingerprint, it returns `400 OperationKeyConflict`.
- An unclaimed key is written to the request in the activation transaction, before the first commit that also
  includes the activation and the horde tax. The unique index on `(user_id, operation_key)` lets only one of two
  concurrent submissions commit. The other submission rolls back. Its inactive row and upfront kudos hold are
  deleted, and the route returns `200` with the winning request, or `400 OperationKeyConflict` when the two requests
  differ.
- The same key from another user is a separate claim.
- A dry run with a key returns a quote without looking up or claiming the key.
- The claim is held only by the request row and lasts as long as the row.

#### Fingerprint

The fingerprint is the SHA-256 hex digest of canonical JSON (sorted keys, insignificant whitespace removed, UTF-8).
The JSON holds the messages as stored (`developer` rewritten to `system`), the mapped text params and the sorted
model list. It also holds every `horde` option with defaults filled in, except the five in
`OPERATION_FINGERPRINT_EXCLUDED_HORDE_KEYS` (`horde/classes/kobold/chat_request.py`): `availability_mode`, `dry_run`,
`include_reasoning`, `max_kudos` and `operation_key`. The stored `chat_extras` are included only when the request has
any.

Sending the same value as `max_tokens` or as `max_completion_tokens` gives the same fingerprint, as does sending an
option at its default or leaving it out. Any listed model may serve the request, so `models` in another order is the
same operation, and `model: "a"` gives the fingerprint of `models: ["a"]`. `stream`, `stream_options`, `user` and
`metadata` are not in it.

How the claim is written during activation, and how it survives a deadlock retry, is under
[Activation and retries](#activation-and-retries).

### Admission flag

`HORDE_CHAT_ADMISSION_ENABLED` (default `true`) gates `POST /v2/generate/chat/async` only. When it is `false`, that
route returns `503 ChatAdmissionDisabled`, dry runs included. The status and cancel routes, and chat handling in text
pop and submit, keep serving requests already queued. A repeated [operation key](#operation-key) still returns `200`
with its existing request, since a repeat does not create anything. A caller recovering an ambiguous submit therefore
gets the id of a request that is queued and charged.

### Rate limits

The [rate-limit inventory](service_limits.md#rate-limits-and-retained-progress) collects these rates, their defining
symbols and their relationship to retained progress limits.

`POST /v2/generate/chat/async` limits each ordinary address to `HORDE_CHAT_REQUEST_2SEC_LIMIT_PER_IP` and
`HORDE_CHAT_REQUEST_90MIN_LIMIT_PER_IP`, in flask-limiter notation such as `5/second` and `300/minute`. The address is
the forwarded client address when the request includes a known proxy passkey. Clients behind one egress address, such
as the users of one chat front, share both budgets. When unset, each uses the text submit limit, `2/second` and
`90/minute`. A whitelisted service address gets the text route's whitelisted limits, and the per-key limit is the
text route's. Each route counts its requests separately, so chat submits do not spend the text budget. A request over
a limit gets `429`.

## Request body

Examples: [Request](chat_wire_examples.md#request), [Request accepted](chat_wire_examples.md#request-accepted),
[Dry run](chat_wire_examples.md#dry-run), [Status when done](chat_wire_examples.md#status-when-done).

| Key                                      | Mapping                                                                          |
| ---------------------------------------- | -------------------------------------------------------------------------------- |
| `model`                                  | The accepted model. A request sends exactly one of `model` and `models` |
| `models`                                 | Accepted models, 1 to `MAX_CHAT_MODEL_COUNT` (5), each non-empty and listed once: the text request's `models`. Whichever of them an online worker runs serves the request, chosen at pop as for a text request, and the generation's `model` on the status route is the one that served it |
| `messages`                               | Required, at least one. Roles `system`, `developer`, `user`, `assistant`, `tool`. See [Tools](#tools) for the tool keys |
| `max_tokens`, `max_completion_tokens`    | Maps to `max_length`, 16 to 16384, default 512. See [Completion limit](#completion-limit). |
| `temperature`, `top_p`                   | The text params with the same keys                                                |
| `frequency_penalty`, `presence_penalty`  | -2 to 2. Forwarded to the worker, which has to declare the feature for a non-zero value |
| `seed`                                   | Forwarded to the worker, which has to declare the `seed` feature                 |
| `reasoning_effort`                       | Requested reasoning effort. See [Reasoning effort](#reasoning-effort). |
| `stop`                                   | `stop_sequence`. A single string becomes a one-element list                      |
| `n`                                      | Only `1`                                                                         |
| `stream`                                 | `true` stores the stream hint. See [Streaming progress](#streaming-progress)     |
| `stream_options`, `user`, `metadata`     | Accepted and not applied                                                         |
| `tools`, `tool_choice`, `parallel_tool_calls` | Stored and forwarded to the worker. See [Tools](#tools)                     |
| `response_format`                        | Stored and forwarded to the worker. See [Tools](#tools)                          |
| `horde`                                  | Extension object, below                                                          |

### Completion limit

`max_tokens` and `max_completion_tokens` map to `max_length`, from 16 to 16384, with a default of 512.
If both keys are sent, their values must be equal.

A value above the largest `max_length` declared by the online chat workers serving the models is lowered to that
value (see [Context adjustments](#context-adjustments)). Above the [free output allowance](#free-output-allowance),
the request's kudos are held upfront. The reasoning is generated within this limit, together with the answer (see
[Reasoning](#reasoning)).

### Reasoning effort

`reasoning_effort` accepts `none`, `minimal`, `low`, `medium`, `high` or `xhigh`
(`ChatReasoningEffort`). The requested value is stored and forwarded unchanged. Every explicit value, including
`none`, requires the worker's `reasoning_effort` feature. Other values or types return `400`.

When the field is omitted, the request does not require that feature. A worker declaring the feature receives
`medium`, OpenAI's default (`DEFAULT_CHAT_REASONING_EFFORT`). On koboldcpp, this permits thinking for about half
of `max_length`. A worker without the feature does not receive the field, so the Horde does not cap the model's
reasoning. These dispatch defaults do not change the stored parameters.

### Message content and parameter defaults

A message's `content` is a string or an array of parts whose `type` is `text`, or `image_url` on a `user` message (see
[Images](#images)). `system`, `developer` and `user` messages may include `name`. A `developer` message is stored and
sent to workers as `system`, so it loses its precedence over a system message. The Horde does not advertise a
developer-role feature while this is the case.

The default `max_length` is `512` because OpenAI clients usually omit a token limit and the text default of 80 is too
short for a reply. The mapped params are validated against the text params model, so every range enforced for text
requests applies. An out-of-range value returns the same `400` validation error and is not clamped.

Chat payloads fill omitted sampling fields using the SDK's `CHAT_SAMPLING_DEFAULTS`: `temperature: 1`,
`top_p: 1`, `frequency_penalty: 0` and `presence_penalty: 0`. They also send `rep_pen: 1`, `top_k: 0` and
`min_p: 0` to disable those additional filters. These explicit values prevent worker-local defaults from
changing the sampling behavior. They do not make different backends produce identical replies.

### Horde options

The `horde` object contains the request options that OpenAI does not have a key for. It is validated by
`ChatHordeOptions` in `horde/chat_contract.py`. The OpenAI-compatible front validates with the same model, so the two
accept the same keys and values:

| Key                                             | Type                  | Default | Effect                                                         |
| ----------------------------------------------- | --------------------- | ------- | -------------------------------------------------------------- |
| `only`                                          | non-empty array of worker ids | none | Only these workers serve the request                           |
| `ignore`                                        | non-empty array of worker ids | none | These workers do not serve the request. Cannot be combined with `only`   |
| `trusted_workers`, `validated_backends`         | boolean               | `false` | As on text requests                                            |
| `slow_workers`                                  | boolean               | `true`  | As on text requests                                            |
| `max_context_length`                            | positive integer      | none    | An explicit context length                                     |
| `context_fit`                                   | `grow`, `reject` or `truncate_oldest` | `truncate_oldest` | Context sizing policy. See [Context fitting options](#context-fitting-options). |
| `conformance`                                   | `strict` or `best_effort` | `strict` | With `strict`, only workers declaring every required guarantee serve it. `best_effort` drops that requirement. See [Guarantees](#guarantees) |
| `openai_guards`                                 | boolean               | `false` | Turns on the request refusals that OpenAI applies and the Horde relaxes on purpose: a `json_object` response format without the word "json" (any case) in some message text returns `400 ChatRequestConflict` with OpenAI's message. Acts on admission only. Not stored |
| `include_reasoning`                             | boolean               | `true`  | Read by the OpenAI front, which returns the model's reasoning unless it is false. The native route accepts it and does not store it. It is not in the operation fingerprint, and the native status shows a submitted `reasoning_content` either way |
| `availability_mode`                             | `wait` or `fail_fast` | `wait`  | Front admission policy. See [Availability policy](#availability-policy). |
| `max_kudos`                                     | positive integer      | none    | Cap on the kudos estimate. See [Kudos estimate cap](#kudos-estimate-cap). |
| `dry_run`                                       | boolean               | `false` | Return the kudos cost without queueing                         |
| `operation_key`                                 | UUID                  | none    | Claims the submission for its user. See [Operation key](#operation-key) |

#### Context fitting options

With `grow`, the context increases only up to the largest chat context declared by an online chat worker
serving the model. Messages that still do not fit are refused with `400 PromptExceedsContext`.

With `reject`, messages must fit the requested context or its default. The context does not grow, and messages
that do not fit are refused with `400 PromptExceedsContext`.

With `truncate_oldest`, the context grows to the same bound. If the messages still do not fit, whole turns
are dropped from oldest to newest until they fit. See [Context adjustments](#context-adjustments).

#### Availability policy

The OpenAI front reads `availability_mode`. With `wait`, the request stays queued for as long as the front's request budget allows.
With `fail_fast`, the front refuses the request at its first status read if either condition holds:

- `eligible_worker_threads` is zero and a generation is not processing.
- `wait_time` exceeds the remaining request budget.

The native route accepts this option without storing it. It is excluded from the operation fingerprint.

#### Kudos estimate cap

`max_kudos` caps the request's kudos estimate, which is also returned by a dry run. If the estimate exceeds the
cap, the route deletes the inactive row before image upload or an upfront kudos hold, then returns
`400 ChatKudosCapExceeded`. The message states the estimate at current pricing and the cap.
The same check applies to dry runs.

The estimate assumes the full `max_length`. The eventual charge uses the output estimate, so this check may
reject a request whose actual charge would have been lower. See
[ADR 0027](../decisions/0027-price-chat-generations-by-the-text-output-estimate.md).
`max_kudos` is not stored and is excluded from the operation fingerprint.

Styles, template fields, webhooks, soft prompts, extra source images, proxied accounts, downgrading and batching
control are not available on chat requests.

### Images

A `user` message may include image parts, `{"type": "image_url", "image_url": {"url": ..., "detail": ...}}`, where `url`
is a `data:image/...;base64,` URL or an `http(s)` URL and the optional `detail` (`auto`, `low`, `high`) is passed to the
worker unchanged. An image part in any other role returns `400 UnsupportedChatParameter`.

The per-image caps match those for a source image on image requests. The total caps keep storage and transfer costs
at the level of the extra source image caps. The front uses the same caps from `horde/chat_contract.py`:

| Cap                                                  | Refusal                                    |
| ---------------------------------------------------- | ------------------------------------------ |
| At most 20 images per request, for every user (`MAX_CHAT_IMAGE_COUNT`) | `400 TooManyExtraSourceImages` |
| At most 5 MiB decoded or fetched per image (`MAX_CHAT_IMAGE_BYTES`) | `400 SourceImageSizeExceeded` |
| At most 25 MiB in all, decoded or fetched and again as stored JPEGs, for trusted users and [financial supporters](service_limits.md#trust-moderation-and-retained-history) (`MAX_CHAT_IMAGE_TOTAL_BYTES`), 5 MiB for anyone else (`MAX_CHAT_IMAGE_TOTAL_BYTES_UNTRUSTED`) | `400 SourceImageSizeExceeded`, whose message states the total reached and the cap |
| At most 3072*3072 pixels, read from the image header before decoding | `400 SourceImageResolutionExceeded` |
| Readable as an image                                 | `400 SourceImageUnreadable`                |

#### Size checks

Body parsing applies the 25 MiB total before the user's identity is available. Each data URL's decoded size is
estimated from the payload length.

After the other checks, `load_chat_images` applies the user's total. Data URLs are counted before fetching begins.
For remote images, the running total is checked after each fetch and before the next, since the size is available
only after fetching.

The stored JPEGs must fit the same total. If the encoded size exceeds the cap, the request is refused with a
message stating that size. Stored bytes determine storage and transfer costs, including the worker's download.
A compact PNG can become a much larger JPEG.

A dry run checks the data URLs only.

`MAX_CHAT_BODY_BYTES` fits a request at every cap. Under base64, 25 MiB of images as data URLs grows by 4/3 to about
33.3 MiB. The 1 MiB text allowance and room for JSON structure are added, and the sum is rounded to 36 MiB.

#### URL fetching

An `http(s)` URL is fetched by `fetch_public_image` in `horde/image.py`, through `send_public_request` (see
[Outbound requests reference](outbound_requests.md)). For each hop, the host is resolved once. The hop is refused when
any resolved address is private, loopback, link-local, multicast, reserved or unspecified. An IPv4-mapped IPv6 address
is checked as IPv4. The fetch connects to the checked address itself. It sends the URL's host as the `Host` header
and, over https, as the TLS server name used to verify the certificate. The host is not resolved again between the
check and the connection, so a different DNS response cannot redirect the fetch.

Each redirect is checked the same way, and at most 3 are followed. Connecting and each read time out after 2 seconds.
A refused URL returns `400 SourceImageUrlRefused`. A non-200 response returns `400 SourceImageUrlInvalid`.

#### Encoding and storage

After every other check passes, each image is normalised to RGB, or to RGBA when it has transparency, with the
longest side at most 2048 pixels. It is then encoded as JPEG at quality 90, with transparency flattened onto white.
Every chat worker's image loader decodes JPEG. koboldcpp reads images with llama.cpp's multimodal loader, which
decodes PNG and JPEG and does not decode WebP. A dry run counts its images and refuses too many, but does not fetch or
store them.

The request row is written with each image part's `url` replaced by `horde-r2://<request id>_chat_<n>.jpg`, `n`
counting the request's images from 0. The images are then stored under those keys in the source image bucket, before
activation. The row does not hold image bytes or the submitted URL.

Each image adds the extra source image tax (`EXTRA_SOURCE_IMAGE_HORDE_TAX`, 5 kudos) to the activation tax, and the
dry run quote includes it. When storing fails, the row is deleted and the route returns
`503 ChatImageStorageUnavailable`. The request is not charged.

#### Worker transport

Only a worker that declares the `vision` feature and at least one image transport receives a request with images. At
pop, each reference is replaced according to the worker's declared transports:

| Declared `image_transports` | The part's `url`                                                                       |
| --------------------------- | -------------------------------------------------------------------------------------- |
| contains `url`              | A presigned download URL, signed locally, valid for the job's TTL and at least 600 seconds (`MIN_CHAT_IMAGE_URL_SECONDS`) |
| `base64` alone              | `data:image/jpeg;base64,` with the stored bytes, read from the store                   |

Both are built after the commits that assign the generation. Those commits release the queue query's row lock, so
the store is not read while the lock is held. The generation records the transport in
`processing_gens.image_transport`. A worker that cannot fetch a signed URL faults the job.

#### Cleanup

Images are deleted after the request row. `TextWaitingPrompt.delete` deletes the keys referenced by its messages, and
the cleanup thread bulk deletes the keys referenced by expired chat rows removed during cleanup. After a failed
activation, the images stored during submission are deleted.

If the store does not delete a key, the key is added to the Redis set `horde:chat:image_delete_retry` on the primary
(`CHAT_IMAGE_DELETE_RETRY_KEY`). Each cleanup tick retries up to 1000 of these keys and removes each key that is
deleted.

The set does not have a TTL, since an expired key would leave the image stored and unreferenced. The set holds at
most 100,000 keys (`MAX_CHAT_IMAGE_DELETE_RETRY_KEYS`). Keys beyond that are logged instead.

The row is written before any image is stored, so a row references every stored image until that row is deleted.
Deleting the row either deletes the image or queues its key. Every stored image is therefore accounted for by a row
or the retry set, so the Horde does not list the bucket.

#### Screening

Input images on a chat request are not screened by the server or by a chat worker. Image workers screen the images
they generate with a scanner and report a job as `worker_csam`. Chat workers do not run a scanner, so the chat vision
path is not screened for CSAM on any side ([recorded events](moderation_operations.md#recorded-events)).

### Messages offload

The submit route can store a large request's whole `messages` array as one object. A worker then fetches one
self-contained JSON body, and the pop response does not include a large payload. The offload is off unless enabled:

| Setting                               | Default                  | Effect                                                                      |
| ------------------------------------- | ------------------------ | --------------------------------------------------------------------------- |
| `HORDE_CHAT_MESSAGES_OFFLOAD_ENABLED` | `false`                  | Offload requests over the threshold at submit                               |
| `HORDE_CHAT_MESSAGES_OFFLOAD_BYTES`   | `262144`                 | The largest messages size, in bytes, that stays inline                      |
| `HORDE_CHAT_MESSAGES_OFFLOAD_GZIP`    | `false`                  | Store the body gzipped, with `Content-Encoding: gzip`, when that is smaller |
| `R2_CHAT_MESSAGES_BUCKET`             | `R2_SOURCE_IMAGE_BUCKET` | The bucket the messages object is stored in                                 |

The offload threshold applies to the compact JSON representation sent to a `base64` worker. Each image is included
as its stored JPEG in a `data:image/jpeg;base64,` URL. At 256 KiB, text-only requests stay inline, and any request
with a stored image over about 192 KiB is offloaded. A dry run is not offloaded.

#### Object format

The object is the plain JSON messages array in that form, keyed `<request id>_chat_messages.json` in the
`R2_CHAT_MESSAGES_BUCKET` bucket. That bucket defaults to the source image bucket, so the object sits beside the
images unless `R2_CHAT_MESSAGES_BUCKET` sets another bucket. The key suffix distinguishes a messages object from an
image when signing or deleting it, so a queued delete retry reaches the right bucket.

The object is stored with `Content-Type: application/json` and `Cache-Control: no-transform`. With
`HORDE_CHAT_MESSAGES_OFFLOAD_GZIP` on, the whole body is gzipped, the gzipped body is kept only when it is smaller,
and the object then has `Content-Encoding: gzip`. The key is the same either way. Compression is a transport encoding
of the whole body, and the JSON fields themselves are not compressed. Object storage that honours
`Cache-Control: no-transform`, Cloudflare R2 and Garage included, returns the gzip-stored object as stored, with
`Content-Encoding: gzip`, whatever the client's `Accept-Encoding`.

#### Storage and assignment

The row is written with `chat_messages_offloaded` set. The images and the messages object are then stored before
activation. When storing fails, the row and the objects already stored are deleted, and the route returns
`503 ChatImageStorageUnavailable`. The images are stored the same way as without the offload, so every other
transport still works.

At assignment, `select_chat_transport` picks `messages_url` for an offloaded request when the worker declared it, and
otherwise the transports above. The generation records it in `processing_gens.image_transport`, which is NULL for a
request sent inline without images.

A `messages_url` job's payload contains `messages_url` in place of `messages`. It is a presigned download URL, signed
locally after the queue lock is released, and valid for 120 seconds (`CHAT_MESSAGES_URL_SECONDS`). The worker fetches
the body right after the pop, so the URL's lifetime does not cover the job's TTL as an image URL's does. A short
lifetime limits replay of a leaked URL. A worker that did not declare `messages_url` receives an offloaded request
inline, as if it had not been offloaded.

#### Worker fetch requirements

A GET on the URL returns the JSON body either plain or with `Content-Encoding: gzip`, depending on the setting used when the
request was stored. The fetcher has to honour `Content-Encoding` on the response and cannot assume either form.
Python's `urllib`, which koboldcpp's worker uses, does not decode it automatically.

The body is bounded by the request limits. Its non-image part is the stored messages, whose text is at most 1 MiB
(`MAX_CHAT_TEXT_BYTES`) and whose JSON is no larger than the same part of the submitted body. There are at most 20
images, which are JPEGs of at most 25 MiB in all. `MAX_CHAT_IMAGE_TOTAL_BYTES` applies to the stored JPEGs as well as
the sent images. As base64, the images are about 33.3 MiB. The whole body therefore stays under the 36 MiB
`MAX_CHAT_BODY_BYTES`, and a worker can use that value as the fetch cap for the decoded body.

When the fetch fails, the worker faults the job, as for an image URL. `ChatFaultReason` does not include a value for a
failed input fetch, so the fault is sent without `fault_reason`.

#### Object cleanup

The object is deleted with the request's images: `TextWaitingPrompt.delete`, the expiry cleanup in
`collect_expired_chat_image_keys`, a failed activation and the delete retry set all include its key
(`list_stored_chat_object_keys`). The Horde does not set an object store lifecycle rule for `*_chat_messages.json`
objects. A chat request's TTL is 20 minutes.

### Tools

The native route and the front validate tool and response format shapes with the same models in
`horde/chat_contract.py`.

| Key                   | Value                                                                              |
| --------------------- | ---------------------------------------------------------------------------------- |
| `tools`               | At most `MAX_CHAT_TOOL_COUNT` (128) `{type: "function", function: {name, description?, parameters?, strict?}}`. `name` 1 to 64 characters of `[A-Za-z0-9_-]`. An empty list or null is the same as none |
| `tool_choice`         | `none`, `auto`, `required` or `{type: "function", function: {name}}`. Only allowed with a non-empty `tools`. Null is the same as none |
| `parallel_tool_calls` | Boolean. Only allowed with a non-empty `tools`. Null is the same as none           |
| `response_format`     | `{type: "text"}`, `{type: "json_object"}` or `{type: "json_schema", json_schema: {name, schema, description?, strict?}}`. `schema` is required. `text` or null is the same as none |

#### Tool limits and conflicts

The compact JSON of `tools`, `tool_choice` and `response_format` together may be at most `MAX_CHAT_TOOL_SPEC_BYTES`
(256 KiB). A larger spec, or more than 128 tools, returns `400 UnsupportedChatParameter`. A tool `parameters` schema
and a `json_schema` schema may nest at most `MAX_CHAT_SCHEMA_NESTING` (10) levels below their root. This is OpenAI's
limit for strict schemas, and it applies whether `strict` is set or not. Deeper nesting returns
`400 UnsupportedChatParameter`.

A `tool_choice` (any value, `none` included) or a `parallel_tool_calls` without a non-empty `tools`, or a
`tool_choice` for a function that is not defined in `tools`, returns `400 ChatRequestConflict`. The first
two cases use OpenAI's message, for example "Invalid value for 'tool_choice': 'tool_choice' is only allowed
when 'tools' are specified.".

#### Strict schemas

A `json_schema` with `strict` `true` must follow OpenAI's structural rules: every object schema, at the root and in
every subschema (`properties`, array `items`, `$defs`, `anyOf` and the rest), sets `additionalProperties: false` and
lists each of its properties in `required`. A schema that breaks them returns `400 UnsupportedChatParameter` with
OpenAI's message, such as "Invalid schema for response_format 'colour': In context=('properties', 'shade'),
'additionalProperties' is required to be supplied and to be false.". Other keywords, such as `minimum`, are accepted,
as OpenAI accepts them. A schema without `strict` `true` is not checked structurally.

A tool definition with `function.strict` `true` must follow the same rules for its `parameters`. A schema that breaks
them is refused with `param` `tools[i].function.parameters` and a message such as "Invalid schema for function
'get_weather': In context=(), 'additionalProperties' is required to be supplied and to be false.". A tool without it
is not checked structurally.

#### Tool history

An `assistant` message may include `tool_calls`, 1 to `MAX_CHAT_TOOL_CALL_COUNT` (128) `{id, type: "function",
function: {name, arguments}}`, and its `content` may then be null or absent. A `tool` message includes `role`,
`content` (a string or text parts) and `tool_call_id` (1 to 256 characters).

The history must follow OpenAI's rule (`check_tool_history` in `horde/chat_contract.py`, shared with the front). An
assistant message with `tool_calls` is followed at once by `tool` messages that respond to each of its ids exactly
once, in any order among themselves. The ids within one assistant message are unique. An id may recur in a later
round. Each violation returns `400 UnsupportedChatParameter`, with the message prefixed by the request path:

| History                                                         | Path                         | Message (OpenAI's where OpenAI has one) |
| --------------------------------------------------------------- | ---------------------------- | --------------------------------------- |
| A message other than `tool` while calls are unanswered          | `messages[i].role`           | "An assistant message with 'tool_calls' must be followed by tool messages responding to each 'tool_call_id'. The following tool_call_ids did not have response messages: ..." |
| A `tool` message without pending calls, or a second response to an id | `messages[i].role`         | "Invalid parameter: messages with role 'tool' must be a response to a preceding message with 'tool_calls'." |
| A `tool` message responding to an id that the preceding assistant message did not issue | `messages[i].tool_call_id` | "Invalid parameter: 'tool_call_id' of '...' not found in 'tool_calls' of previous message." |
| An id repeated within one assistant message                     | `messages[i].tool_calls`     | The repeated id                          |
| The history ends with calls unanswered                          | `messages`                   | As for the first row                     |

Tool calls and tool messages are stored and sent to the worker unchanged. An assistant message's absent `content` is
stored as null.

#### Stored tool options

The values applied to a request are stored in `waiting_prompts.chat_extras` (`build_chat_extras`), each in the
client's original shape and only when it affects the result:

```json
{
  "tools": [{"type": "function", "function": {"name": "lookup_weather", "parameters": {"type": "object"}}}],
  "tool_choice": "auto",
  "parallel_tool_calls": false,
  "response_format": {"type": "json_schema", "json_schema": {"name": "colour", "schema": {"type": "object"}}}
}
```

`tool_choice` `none` beside tools is stored, since the request's guarantees, the dispatch narrowing below and the
operation fingerprint depend on it. The column is NULL when the request does not apply any of them. Stored values
preserve the client's options. Dispatch adjustments apply only to the worker's copy
(see [Chat job pop response](#chat-job-pop-response)).

### Refused keys and values

Example: [UnsupportedChatParameter](chat_wire_examples.md#unsupportedchatparameter).

Any key outside the lists above returns `400 UnsupportedChatParameter`, and the message includes the key. This covers
`logprobs`, `top_logprobs`, `logit_bias`, `modalities`, `audio` and `prediction`, as well as:

- a message key outside its role's keys: `role`, `content` and `name`, plus `tool_calls` on an `assistant` message,
  and `role`, `content` and `tool_call_id` on a `tool` message (for example `messages[0].tool_calls` on a `user`
  message, or `messages[0].name` on a `tool` message);
- a role other than `system`, `developer`, `user`, `assistant` and `tool` (for example `messages[0].role=function`);
- a content part whose type is not `text` or, on a `user` message, `image_url` (for example
  `messages[0].content[1].type=input_audio`, or `messages[0].content[0].type=image_url` on an `assistant` message);
- an unknown key in `horde` (for example `horde.models`);
- an `n` other than 1 (`n=2`);
- more than `MAX_CHAT_MESSAGE_COUNT` (1024) messages, or message text over `MAX_CHAT_TEXT_BYTES` (1 MiB of UTF-8
  across every string content and text part and every history tool call's function name and arguments). The front
  uses the same limits from `horde/chat_contract.py`.

A body over `MAX_CHAT_BODY_BYTES` returns `413 RequestTooLarge` before any of these checks.

Differing `max_tokens` and `max_completion_tokens`, both `horde.only` and `horde.ignore`, or both `model` and `models`
return `400 ChatRequestConflict`.

These return `400 BadRequest`: a value of the wrong type, a `context_fit` of `ignore`, an `operation_key` that is not
a UUID, neither `model` nor `models`, an empty `messages`, and a `models` that is empty, holds an empty entry, lists a
model twice or has more than 5 entries.

### Context adjustments

Example: [Status with context adjustments](chat_wire_examples.md#status-with-context-adjustments).

#### Adjustment records

When sizing under `grow` or `truncate_oldest` raises the context length to fit the messages, the change is stored,
and the status route returns it as `context_adjustments`: `[{"from": 2048, "to": 4096, "reason": "grow"}]`, where
`from` is the requested `max_context_length` or the default. It is `null` when the horde did not change the context
or `max_length`. The reasons are the values of `ChatContextAdjustmentReason` in `horde/chat_contract.py`.

The adjustment list is stored in a separate nullable JSONB column. Once growth overwrites the requested length,
that length is not kept elsewhere, so the adjustment cannot be recomputed at status time.

#### Output limit

The horde lowers a `max_length` before sizing when it is above the largest `chat_limits.max_length` declared by the
online chat workers serving the request's models. It is lowered to that largest value. Sizing, the free output
allowance and the kudos estimate then use the lowered length. The change is recorded first:
`{"from": 4096, "to": 2048, "reason": "worker_max_length"}`, where `from` is the requested `max_tokens` or the
default.

OpenAI's `max_tokens` is an upper bound, and clients commonly default it above the declared worker limits.
The request is therefore served with the lower limit and is not refused. A dry run is lowered the same way. A
`max_context_length` above every worker's declaration is not lowered and stays a declaration gap (see
[Impossible reason](#impossible-reason)).

#### Conversation truncation

`truncate_oldest` is the default, so a request that keeps a long history is served with its oldest turns dropped and
is not refused. `grow` and `reject` must be chosen explicitly. Under `truncate_oldest`, the context first grows as
under `grow`. When the messages do not fit at the growth bound, the request uses the larger of that bound and the
requested length. Its oldest turns are then dropped one at a time until the token estimate of the remaining messages
fits (`truncate_oldest_messages`, `horde/classes/kobold/chat_request.py`).

A turn is a `user` message with the `assistant` message right after it, or an `assistant` message with `tool_calls`
together with the `tool` messages that respond to it. Any other message is a turn by itself. Every `system` and
`developer` message is kept wherever it sits, as are the latest `user` message and everything after it. A request
that still does not fit returns `400 PromptExceedsContext`, as under `grow`. A trimmed request's adjustments record
both changes:

```json
[
  {"from": 2048, "to": 8192, "reason": "grow"},
  {"from": 21000, "to": 7900, "reason": "truncate_oldest", "dropped_messages": 10}
]
```

On a `truncate_oldest` entry, `from` and `to` are the token estimates of the submitted and the kept messages, and
`dropped_messages` is how many messages were dropped. A `grow` entry does not include it. The grow entry is absent
when the requested context was already at or above the bound. The `horde.text.context_fit` counter records a trimmed
request with the outcome `truncated` and the mode `truncate_oldest`. A dry run is trimmed the same way, so its quote
and `estimated_prompt_tokens` describe the kept messages. Its `resolved.context_fit` reports `grow`, the mode used by
the text sizing.

## Flattened prompt

The request's `prompt` column holds the messages flattened into one string: each message as `role: text`, with the
parts of a message and the messages themselves joined by newlines and each image part rendered as `[image]`
(`CHAT_IMAGE_PLACEHOLDER`).

An assistant message's `tool_calls` follow its text as compact JSON. A `tool` message is flattened as `tool: <text>`.
The compact JSON of the stored `tools` follows the messages, since the worker renders the definitions into its
prompt. A response format schema is not part of the flattened prompt. The reference worker compiles the schema into a
grammar and does not render it into the prompt.

The flattened prompt is used only for estimates and validation. The character-based token estimate, `context_fit`
sizing, kudos and moderation use it. Workers do not receive it. `submitted_prompt` holds
the flattened messages as submitted.

The token estimate of a chat request (`estimate_chat_prompt_tokens`) adds 512 tokens per image part
(`CHAT_IMAGE_PROMPT_TOKENS`, `horde/chat_contract.py`) to the estimate of the flattened text. koboldcpp's worker adds
the same number per image in its context overflow estimate. `context_fit` sizing, `truncate_oldest` trimming,
`estimated_prompt_tokens` and the context used to price the quote all follow from this estimate. A request with many
images is therefore not estimated to fit a context that the worker then refuses.

Validation rewrites of the flattened prompt are mirrored onto the messages. For flagged users and NSFW models,
the replacement filter runs on each message's text. If the filter removes all text, that message contains an empty
string. The prompt is then flattened again, so `messages` matches the worker input.

Under `truncate_oldest`, `messages` and `prompt` contain the retained turns. Images in dropped turns are not
fetched, stored or charged. `submitted_prompt` retains the full flattened submission screened by moderation.

Tool call arguments, tool definitions and response formats are JSON documents and are not rewritten.

## Worker protocol

### Chat declaration on pop

Examples: [Pop request](chat_wire_examples.md#pop-request), [ChatDeclarationInvalid](chat_wire_examples.md#chatdeclarationinvalid).

`POST /v2/generate/text/pop` takes six further fields. They are stored on the worker row at every pop, together with
the rest of the declaration such as the models, text limits and softprompts, and the pop is matched against them. A
pop without `chat_jobs` therefore withdraws the whole declaration and does not receive a chat job.

| Field           | Type                                   | Required        | Meaning                                                            |
| --------------- | -------------------------------------- | --------------- | ------------------------------------------------------------------ |
| `chat_jobs`     | boolean                                | no, `false`     | The worker accepts chat jobs. Stored as `accepts_chat_jobs`         |
| `prompt_jobs`   | boolean                                | no, `true`      | The worker accepts text jobs. `false` needs `chat_jobs` and makes the worker chat-only. Stored as `accepts_prompt_jobs` |
| `chat_features` | array of strings                       | no              | The worker's declared optional features and guarantees, in one list. Unknown values are ignored, absent means none |
| `chat_limits`   | `{max_context_length, max_length, tools_max_temperature?}` | with `chat_jobs` | The limits for chat jobs. The text pop's limits bound only text jobs. `tools_max_temperature` is stored as `workers.chat_tools_max_temperature` |
| `model_id`      | string                                 | with `chat_jobs` | The worker's chat model. Exactly one of `models` |
| `image_transports` | array of `url`, `base64`, `messages_url` | no         | How the worker receives images and offloaded messages. Absent or empty means none. Unknown values are ignored. Only `url` and `base64` let it receive images. `messages_url` is declared beside them ([Messages offload](#messages-offload)) |

A pop that sets `chat_jobs` without `chat_limits` or `model_id`, with a negative `chat_limits.tools_max_temperature`,
or with a `model_id` that is not one of `models`, or sets `prompt_jobs` to `false` without `chat_jobs`, returns
`400 ChatDeclarationInvalid`. The native route handles `model_id` as an opaque string and does not reserve
any character in it.

The feature vocabulary (`ChatFeature`) is extended only by adding values. The meaning of a value does not change:

| Feature             | A request needs it when                       |
| ------------------- | --------------------------------------------- |
| `seed`              | it sends `seed`, whatever its value            |
| `reasoning_effort`  | it sends `reasoning_effort`, whatever its value. `none` included, since a backend that ignores the key reasons anyway. The backend applies the value, and `none` disables thinking |
| `presence_penalty`  | it sends a non-zero `presence_penalty`         |
| `frequency_penalty` | it sends a non-zero `frequency_penalty`        |
| `vision`            | a message includes an image part. The worker also has to declare an image transport |
| `tools`             | it stores `tools` with a `tool_choice` other than `none`, or any message is a `tool` message or includes `tool_calls` |
| `json_object`       | its `response_format` type is `json_object`    |
| `json_schema`       | its `response_format` type is `json_schema`    |
| `tools_with_response_format` | it forwards tool definitions (a `tool_choice` other than `none`) and stores a `response_format`. The backend applies the format to the final text answer and not to tool calls, as OpenAI does |

A field at its documented default does not need a feature. Features are capabilities, so a request needs them under both
conformance modes.

#### Guarantees

A guarantee (`ChatGuarantee`) states that the backend follows one part of the OpenAI contract exactly (ADR 0036).
Guarantees share the `chat_features` list and namespace with the features above:

| Guarantee                    | A `strict` request needs it when                                              |
| ---------------------------- | ----------------------------------------------------------------------------- |
| `tool_choice_enforced`       | it forwards tools under `tool_choice` `required` or a function choice          |
| `single_tool_call_enforced` | A request does not require this guarantee. A worker may declare it. Under `strict`, the Horde retains only the first tool call when `parallel_tool_calls` is `false` |
| `structured_output_enforced` | its `response_format` is `json_schema` with `strict` `true`                   |
| `prompt_overflow_refused`    | always                                                                        |

Tools are not forwarded under `tool_choice` `none`, so `none` does not need a tool guarantee. A `best_effort`
request does not need a guarantee. The SDK's `required_chat_guarantees` defines these rules.

A request's features and guarantees are derived only in `required_chat_features`. It runs once when the request is
created and stores the sorted values in `waiting_prompts.chat_required_features`. `TextWorker.chat_refusal_reason`
compares that column with the worker's `chat_features`, so the eligibility check does not load a candidate's messages
or extras. The conformance mode is stored in `waiting_prompts.chat_conformance`.

#### Tool temperature limit

`chat_limits.tools_max_temperature` is the highest temperature that the backend applies as sent when tools are
present. `waiting_prompts.chat_tools_temperature` holds the job's temperature when the request forwards tools, and is
NULL otherwise. It is written once when the request is created. A worker whose limit is below that value is refused
with `tools_max_temperature` under both conformance modes, since a clamped value changes the request. A worker
without the limit applies every temperature as sent. The SDK's `violated_chat_limit` defines the rule. The server
applies it to the stored value.

#### Eligibility

A chat request goes to a worker only when every rule holds. The queue query applies the cheap ones. `can_generate`
applies the rest and repeats them for worker availability:

1. The worker declared `chat_jobs` on its latest pop and its `model_id` is the request's `model` or one of its
   `models`.
2. Every feature and guarantee in the request's `chat_required_features` is in the worker's `chat_features`.
   A request with images also requires `url` or `base64` in the worker's `image_transports`.
   The queue query withholds image requests from a worker without `vision` and an image transport. It tests
   `messages` for an image part by JSONB containment, on chat rows only. It also computes the same test for the
   returned page, so `can_generate` does not load candidates' messages.
3. The request's `max_context_length` and `max_length` fit the worker's `chat_limits` (its text limits do not
   apply), and its `chat_tools_temperature` does not exceed the worker's `tools_max_temperature`. The queue query
   applies both.
4. The usual restrictions hold: `only` and `ignore`, trusted, validated, slow workers.

A request for models without an online chat worker is refused at submission (see [Known models](#known-models)).
Some requests are accepted and wait with `is_possible` false on the status route. This applies to a request that a
serving worker cannot take. It also applies when the request's workers go offline or change their declaration after
the submit. A worker that predates chat does not receive a chat request. A text request goes to a chat worker under
its text limits.

#### Impossible reason

When a request does not have an eligible worker or a processing generation, the chat status route reports
`impossible_reason` if the cause is the workers' declarations. This requires every online chat worker that serves the
model and passes the queue query's other rules to fail for a missing capability or guarantee (rule 2), or an
exceeded chat limit (rule 3). The limits are `max_context_length`, `max_length` and `tools_max_temperature`.

The availability pass leaves the size limits out of its query. A worker below them then reaches `can_generate`, and
its refusal is counted. The queue query and the check at creation still apply them in SQL.

```json
{"kind": "declaration_gap", "missing_declarations": ["tool_choice_enforced"], "exceeded_limits": []}
```

`missing_declarations` lists required values that are missing from a refused worker's declaration, with
`image_transports` for a worker that declares `vision` without an image transport. `exceeded_limits` lists the
exceeded limits, such as `max_length` or `tools_max_temperature`. The submit lowers `max_length` to the
largest declared value, so a `max_length` gap arises only when the workers' declarations change after the submit.

The field is `null` otherwise, including when the model does not have an online worker or a worker is refused
for another reason, since availability can change while the request waits.
It is computed from the refusal reasons collected during the availability pass, only when that pass ends without an
eligible worker. It is cached with the availability for 60 seconds. Workers come and go, so the reason describes the
online workers at the time of the poll.

The OpenAI front returns a 400 for a gap of only `max_length` or `max_context_length`, and a 404 for every other gap
(see [No eligible worker](chat_front.md#no-eligible-worker)).

When a chat request is assigned, the generation records the worker's `model_id`, chat context and chat length as
`assigned_model`, `assigned_max_context_length` and `assigned_max_length`, so a later change to the declaration does
not redefine work already handed out.

### Chat job pop response

Examples: [Chat job](chat_wire_examples.md#chat-job), [with tools](chat_wire_examples.md#chat-job-with-tools),
[with an image](chat_wire_examples.md#chat-job-with-an-image),
[with offloaded messages](chat_wire_examples.md#chat-job-with-offloaded-messages), [No job](chat_wire_examples.md#no-job).

A text job's pop response does not include a `chat` key. A chat job's response has the same top-level fields plus
`chat: true`, and its payload is:

| Field                                                                  | Value                                                         |
| ---------------------------------------------------------------------- | ------------------------------------------------------------- |
| `messages`                                                             | The stored array. Roles `system`, `user`, `assistant`, `tool`. `tool_calls` and `tool_call_id` as stored. Image parts as in [Images](#images). Absent when `messages_url` is sent |
| `messages_url`                                                         | Only for a generation assigned the `messages_url` transport: a signed URL, valid for 120 seconds, to the array as in [Messages offload](#messages-offload) |
| `tools`, `tool_choice`, `parallel_tool_calls`, `response_format`       | Each only when stored in `chat_extras`, narrowed as below     |
| `temperature`, `top_p`, `frequency_penalty`, `presence_penalty`, `rep_pen`, `top_k`, `min_p` | Always present. The client's value or `1.0`, `1.0`, `0`, `0`, `1.0`, `0`, `0` |
| `stop_sequence`, `seed`                                                | Only when the client sent them                                |
| `reasoning_effort`                                                     | Only for a worker that declares the `reasoning_effort` feature: the client's value, or `medium` when the client did not send one |
| `max_length`, `max_context_length`                                     | The validated budgets                                         |
| `n`                                                                    | `1`                                                           |

The tool keys are narrowed for the worker (`build_worker_chat_extras`). Under `tool_choice` `none`, the pop does not
send `tools`, `tool_choice` or `parallel_tool_calls`. Under a `tool_choice` that specifies a function, only that
function is sent in `tools`, with `tool_choice` `required`. `auto` and `required` are sent as stored.

The payload does not include a `prompt`. The worker applies its chat template, tokenises the rendered input, and
fails a job that does not fit. It does not truncate the input. Every sampling field is present, so a worker's
defaults do not apply to a chat job.

### Job lease

See [worker leases and eligibility](service_limits.md#worker-leases-and-eligibility) for the values, rationale and
implementation references, and [request lifetime](service_limits.md#request-lifetime-and-expiry) for the separate
expiry clock that assignment can refresh.

In short: a worker has 150 seconds from pop to submit. A streamed job's deadline moves forward with each progress
post, up to 200 seconds from pop for an untrusted owner and 600 seconds for a trusted one. Jobs go first to workers
fast enough to generate the requested `max_length` in 120 seconds. A worker-facing summary is in
[Time and speed limits](../how-to/serve_chat_jobs.md#time-and-speed-limits).

#### Base lease

The pop response's top-level `ttl` is the job's lease in seconds. When it runs out, the stale-generation thread
aborts the job, and a later submit returns `400 AbortedGen`. The thread runs every 60 seconds, so the abort happens
up to 60 seconds after the deadline, and a submit in that window is still accepted. The renewed deadline and the
caps below have the same 60 second window.

`TextProcessingGeneration.set_job_ttl` sets the lease to 150 seconds (`TEXT_JOB_LEASE_SECONDS`) for text and chat
jobs, whatever the request's `max_length`.

#### Progress renewal

A streamed chat job's lease is renewed by progress. A post whose delta is appended extends the lease to end 150
seconds after the post, rounded up to whole seconds, and the extension is written to the generation's `job_ttl` and
to the stream lease. The lease measured from the pop does not exceed a cap set by the trust of the worker's owner at
pop (`text_job_lease_cap`):

| Worker owner | Cap from pop | Constant                               |
| ------------ | ------------ | -------------------------------------- |
| Trusted      | 600 seconds  | `TRUSTED_TEXT_JOB_LEASE_CAP_SECONDS`   |
| Untrusted    | 200 seconds  | `UNTRUSTED_TEXT_JOB_LEASE_CAP_SECONDS` |

A retried post, which repeats the last delta, does not extend the lease, nor does a post after the lease lapsed or a
post on a cancelled request. Posts after the cap is reached are still accepted and leave the lease at the cap. A
chat job that does not stream, and a text job, keep the base lease.

#### Worker capacity

A worker's lease capacity is the number of tokens it can generate in the base lease, less a 30 second allowance for
reaching the job and processing the prompt (`TEXT_JOB_PREPARATION_SECONDS`). It is `floor(speed * (150 - 30))`,
with `speed` in tokens per second (`get_text_worker_lease_capacity`). `speed` is the average of the worker's recent
completed jobs, each measured as the tokens returned divided by the seconds from pop to submit. A worker without a
recorded speed is treated as running at `UNMEASURED_TEXT_WORKER_TOKENS_PER_SECOND` (10 tokens per second), a capacity
of 1200 tokens.

The pop offers a chat job first to the workers whose capacity is at least its `max_length` (ADR 0041). A slower
worker is offered it only when a capable chat worker is not online. The job's `max_length` and context are not
lowered for a slower worker. A capable chat worker:

- checked in within the last 300 seconds (`CHAT_WORKER_ONLINE_WINDOW`),
- accepts chat jobs and serves one of the request's models as its chat model,
- is not in maintenance and not paused,
- declares a chat `max_length` and `max_context_length` at or above the request's,
- declares every feature in the request's `chat_required_features`,
- declares the `url` or `base64` image transport when `chat_required_features` holds `vision` (`messages_url` alone
  does not deliver images),
- has a capacity of at least the request's `max_length`.

A chat job refused by this rule has the refusal reason `lease_speed`. Status, availability and the wait estimate use
the same check. When a chat request's `max_length` is above the capacity of every online chat worker, the slower
workers count as eligible, so the request is not refused as `no_eligible_worker`. A legacy text job is offered
whatever its `max_length`. How the queries apply the rule is under
[Capacity check implementation](#capacity-check-implementation).

#### Over-capacity assignments

When a legacy text or chat job is assigned over the worker's capacity, the generation stores `over_capacity_at_assignment`, an INFO log line records the generation, request and
worker ids with the `max_length`, capacity and speed, and the job's assignment and end are counted below. A fake
generation is not recorded.

#### Lease metrics

These counters, in `horde/metrics.py`, show how the rule behaves:

| Counter                           | Attributes                                                | Counts                                                            |
| --------------------------------- | --------------------------------------------------------- | ----------------------------------------------------------------- |
| `horde.text.lease_renewals`       | `horde.outcome` (`granted`, `at_cap`), `horde.worker_trusted` | Posts that extended a lease, and posts made while it was at its cap |
| `horde.text.stale_aborts`         | `horde.worker_trusted`, `horde.chat`                      | Text and chat jobs aborted because the lease lapsed               |
| `horde.pop.lease_capacity_limited` | `horde.gentype`                                          | Pops by a chat worker whose capacity is below its declared chat output, so longer chat jobs reach it only when a capable chat worker is not online |
| `horde.text.gate_shadow.assignments` | `horde.worker_trusted`, `horde.size_bucket`, `horde.chat` | Legacy text and chat jobs assigned over the worker's capacity |
| `horde.text.gate_shadow.outcomes` | `horde.worker_trusted`, `horde.size_bucket`, `horde.chat`, `horde.outcome` (`completed`, `faulted`, `aborted`) | How those jobs ended: a stored submit, the submit that faulted the job, or a lapsed lease |

`horde.size_bucket` is the request's `max_length` as `<=512`, `513-1024`, `1025-2048`, `2049-4096` or `>4096`. The
histogram `horde.text.gate_shadow.service_seconds`, with the same attributes as the assignment counter, records the
pop to submit time of each completed over-capacity job. `horde.chat` is true for a chat job.

The capacity-limited count comes from values already held by the pop, so it does not add a query. The requests left
to faster workers at a given pop are not counted. The stream lease and a chat image URL's lifetime derive from the
`ttl` at pop.

### Worker details

Example: [Worker details](chat_wire_examples.md#worker-details).

Text worker details include the declaration of the worker's last pop. `accepts_chat_jobs` and `accepts_prompt_jobs` are
the pop's `chat_jobs` and `prompt_jobs`. `chat` mirrors the pop's chat fields, and is absent when the worker does not
accept chat jobs:

| `chat` key         | Pop field          |
| ------------------ | ------------------ |
| `model_id`         | `model_id`         |
| `features`         | `chat_features`    |
| `limits`           | `chat_limits`      |
| `image_transports` | `image_transports` |

`features` and `image_transports` list only the recognized names, sorted. Single worker details are cached
for 30 seconds, so a changed declaration can take that long to appear.

## Structured submit

Examples: [Reply](chat_wire_examples.md#reply), [Tool-call reply](chat_wire_examples.md#tool-call-reply),
[Reply with reasoning](chat_wire_examples.md#reply-with-reasoning), [Fault](chat_wire_examples.md#fault), and the
refusals from [ChatSubmitInvalid](chat_wire_examples.md#chatsubmitinvalid) on.

`POST /v2/generate/text/submit` keeps `generation` for text jobs. A chat job sends these instead:

| Field                  | Type                                      | Required | Meaning                                                    |
| ---------------------- | ----------------------------------------- | -------- | ---------------------------------------------------------- |
| `message`              | `{role: "assistant", content, tool_calls?, reasoning_content?}` | yes    | The reply. An empty `content` is a completed reply. `tool_calls` holds 1 to 128 calls as generated by the backend. `content` may be null only with them. `reasoning_content` is the model's reasoning, separate from `content`. See [Reasoning](#reasoning) |
| `finish_reason`        | `stop`, `length`, `content_filter` or `tool_calls` | yes | Why the worker stopped. `tool_calls` needs a non-empty `message.tool_calls`. A forced `tool_choice` may finish with `stop` and calls |
| `native_finish_reason` | string, at most 32 characters             | no       | The backend's reason                                       |
| `prompt_tokens`, `completion_tokens` | integer, 0 to 10,000,000    | no       | Omit a count that the backend did not report. Stored as null     |
| `reasoning_tokens`     | integer, 0 to 10,000,000                  | no       | How many of `completion_tokens` were reasoning. Omit it when the backend did not report it. Stored as null |
| `model_id`             | string                                    | yes      | Has to be the generation's `assigned_model`                 |
| `state`                | `ok`, `censored`, `csam`, `faulted`       | no       | As for text jobs                                           |
| `fault_reason`         | string                                    | no       | With `state` `faulted` only: why the worker faulted the job. See [Worker fault reasons](#worker-fault-reasons) |

### Submit validation

A body with `message`, `model_id`, `finish_reason` or `fault_reason` is parsed as a chat submit, which does not require
`generation`. Any other body is parsed as a text submit, so the parser refuses a text submit without `generation`.
A chat submit without a valid `message` or `finish_reason`, or with `generation` as well as `message`, returns
`400 ChatSubmitInvalid`, as does a text job's submit with `message`. A `model_id` other than the assigned model
returns `400 ChatModelMismatch`. A faulted chat job submits `{id, state: "faulted", model_id}` without `generation`
or `message`, and optionally `fault_reason`. It is handled like any faulted text submission.

A chat reply for a faulted generation returns `400 AbortedGen` before the reply is checked. A refusal is therefore
not stored on the request, and the abort counts as a dropped job.

### Completion and cancellation

A request whose faulted jobs exceed `FAULTED_GENERATIONS_LIMIT` (2) is faulted on the submit that crosses the limit.
This applies to text and image requests alike. A chat request publishes its `faulted` signal at once. Without this
rule, a request that fails on every attempt would be handed out again after each fault until the stale-generation
thread faulted it, and each fault would count toward the worker's aborted-job threshold. The thread applies the same
limit to requests whose jobs timed out.

A request is `done` when it is `faulted`. It is also `done` when jobs are not waiting or processing and either all
requested results are stored or the remaining jobs were cancelled. Cancellation keeps partial results and lets
in-flight jobs finish, but faults after cancellation do not restart jobs. A cancelled request can therefore be `done`
without a generation. The front reports `ChatRequestNoGeneration` when it does not have a reply to deliver.

The cancel route also signals any worker that streams progress for the request to stop (see
[Streaming progress](#streaming-progress)). For a streamed request, the route settles each in-flight generation on the
content posted by the worker (see [Pricing](#pricing)). The generation is faulted as cancelled, does not count toward
the worker's aborted-job threshold and is not restarted.

Faulted generations do not count as results. A job's fault and its restart are committed together, as are the job
taken by a pop and its first generation. When a worker reports an image fault that is not restarted, and no jobs are
left waiting or processing while results are missing, the request is faulted in the same commit. Image timeouts keep
their retry policy.

### Reply storage

The submit uses the text path's compare-and-set. One update claims the pending generation and writes `generation`
(the message content), `message`, `finish_reason`, `native_finish_reason`, the counts and `charge_basis` together. A
submit that loses to a cancel or a duplicate therefore does not write any of them. Every predicate on `generation`
applies to chat and text alike.

`message` is stored with `tool_calls` when present and NUL replaced in every string (`build_stored_reply`).
`generation` holds the content, or an empty string when it is null. An empty `content` completes the generation, is
charged and rewarded, and counts towards the per-model empty-generation counter. It is not counted there when the
reply includes tool calls, since those are a complete reply.

### Reasoning

A reasoning model, such as Qwen3, emits a `<think>` block before the answer. The worker submits it as
`message.reasoning_content`, separately from `content`. This includes an unclosed block cut off at `max_length`. When
the reasoning is submitted, the Horde stores it in `message` beside `content`, with NUL replaced, and the status shows
it there. `generation` holds the content alone, and the conformance rules do not check the reasoning.

Reasoning is model output, so its characters are counted with the content and tool calls in the charge, the reward
and the worker's speed sample (`chat_reply_characters`), capped at the requested `max_length`.

The reasoning's UTF-8 length is capped at the SDK's `MAX_CHAT_TEXT_BYTES` (1 MiB), the request's maximum message text
size, since the kudos cost does not bound what is stored as reasoning. A longer one returns `400 ChatSubmitInvalid`.
`reasoning_tokens` is stored in a separate column and shown on the status. Like the other reported counts, it does
not change the charge or reward, since the Horde pays only for the measured output.

The reasoning is generated within `max_length`, together with the answer. A reply with `finish_reason` `length`, an
empty `content` and reasoning in `reasoning_content` ran out of tokens while thinking, and it cannot be continued.
The OpenAI API cannot resume reasoning. Reasoning sent back inside an assistant message is treated as a prior turn.
`reasoning_content` on a request message is dropped. Send a fresh request with a larger `max_tokens` or a lower
`reasoning_effort` (`none` disables thinking).

koboldcpp applies `reasoning_effort` as a thinking budget, a fraction of `max_length`. When the budget runs out, it
appends `(Reasoning budget exceeded)` and a short instruction to the reasoning, closes the thinking block and writes
the reply. [Reasoning metrics](#reasoning-metrics) show how often the budget runs out.

### Reply verification

Before the compare-and-set, `verify_chat_reply` checks the reply against the request's stored `chat_extras` under its
`chat_conformance`. These are the client's values, not the narrowed copy sent to the worker. The check is the third
layer of ADR 0036, after eligibility and dispatch narrowing, and does not rely on any worker declaration. A refused
submit leaves the generation pending for the worker to fault ([Fault a job](../how-to/serve_chat_jobs.md#7-fault-a-job)),
and the request is faulted after `FAULTED_GENERATIONS_LIMIT` faulted jobs. The checks therefore cover only what the
payload proves and what OpenAI does not return.

| Rule                                                                                | `strict`                         | `best_effort`      |
| ----------------------------------------------------------------------------------- | -------------------------------- | ------------------ |
| A call to a function not among the request's `tools`, or any call when it has none   | `400 ChatSubmitInvalid`          | same               |
| Two calls with the same `id`                                                        | `400 ChatSubmitInvalid`          | same               |
| A call under `tool_choice` `none`                                                   | `400 ChatSubmitNonconformant`    | passes             |
| No call under `tool_choice` `required`                                              | `400 ChatSubmitNonconformant`    | passes             |
| No call, or a call to another function, under a function `tool_choice`              | `400 ChatSubmitNonconformant`    | passes             |
| More than one call under `parallel_tool_calls` `false`                              | the first call is kept           | all calls kept     |
| `json_object`, or `json_schema` without `strict`: content that is not a JSON object  | `400 ChatSubmitNonconformant`    | passes             |
| `json_schema` with `strict` `true`: content that does not match the schema           | `400 ChatSubmitNonconformant`    | passes             |

The single-call reduction runs first, so a dropped call is not checked. The finish reason is kept as submitted.
Under either mode, when a request's `tool_choice` specifies a function, a reply with calls and a `tool_calls` finish
is stored with `stop` (`chat_reply_finish_reason`). OpenAI finishes such a choice with `stop`, and the worker received
the choice as `required`.

The submit's `horde.job_submit.done` log record includes `dropped_tool_calls`. A reply with empty or null `content`
and tool calls is exempt from the response format.

JSON is parsed by Python's `json` with `NaN` and `Infinity` refused. A strict schema is validated with `jsonschema`,
using the draft declared by its `$schema`, or Draft 2020-12 otherwise. References resolve only inside the schema. If
the library cannot compile the schema, or its references do not resolve, the reply is refused with
`ChatSubmitNonconformant` and a message saying the schema cannot be compiled. The reply cannot be shown to match such
a schema. The request's schema is not checked when the request is created.

### Refusal record and worker counters

When the submit route refuses a reply to a pending generation (`ChatSubmitInvalid`, `ChatSubmitNonconformant` or
`ChatModelMismatch`), the refusal is stored in its own commit before the `400` is sent
(`TextJobSubmit.record_chat_refusal`, `TextWaitingPrompt.record_chat_refusal`). The request's `chat_fault_reason` is
set to the message, cut to `MAX_CHAT_FAULT_REASON_LENGTH` (1000) characters, and `chat_fault_rc` to the return code.
A later refusal overwrites both, and they are not cleared. The generation's `chat_refusal_rc` is set to the return
code. A failed write is logged and the refusal is still sent.

Once the request is faulted, the chat status reports `fault_reason` and `fault_rc` from those columns. Both are null
while it is not faulted, or when the Horde did not refuse a reply to it and a worker did not send a known
[fault reason](#worker-fault-reasons). The `faulted` signal includes them too (see
[Completion signal](#completion-signal)).

When the worker submits a fault, the Horde checks the stored refusal first, then the worker's reported reason.

| Condition | Accounting |
| --- | --- |
| Stored refusal is `ChatSubmitNonconformant` | Increment `nonconformant_replies`. |
| `unbuildable_grammar`, `tool_violation`, or a plausible `prompt_overflow` | Export the exemption under [Worker fault metrics](#worker-fault-metrics). |
| Any other fault | Increment `aborted_jobs` and `uncompleted_jobs`. |

A nonconformant reply is a well-formed reply that broke a `strict` request's contract. The worker did generate a
reply, and the model failed the contract. Only the last row counts toward the hourly aborted-job threshold that
puts a worker into maintenance. Faulted jobs earn zero kudos. The same refusal rule applies when the stale-generation
thread aborts a generation whose reply was refused as nonconformant. Worker details (`GET /v2/workers`,
`/v2/workers/{id}`, `/v2/workers/name/{name}`) and the moderation worker report include `nonconformant_replies`.

For `prompt_overflow`, the Horde adds the UTF-8 byte length of the flattened prompt, 256 tokens for the template,
16 tokens per line, and the requested output length. Overflow is plausible when that estimate exceeds the worker's
context limit at assignment. Requests with images qualify because image token counts depend on the worker's projector.

### Worker fault reasons

A faulted chat submit may include `fault_reason`, one of the SDK's `ChatFaultReason` values
(`horde_sdk.worker.chat_declaration`). The horde stores the message for the value from
`CHAT_WORKER_FAULT_MESSAGES` in `horde/classes/kobold/chat_request.py` and does not store text from the worker:

| `fault_reason`        | When the worker sends it                                                | Stored `chat_fault_reason`                                                             |
| --------------------- | ----------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| `prompt_overflow`     | The rendered messages do not fit the worker's context                   | The worker could not fit the prompt into its context.                                  |
| `unbuildable_grammar` | The backend cannot build the grammar for `tool_choice` or `response_format` | The worker could not build the grammar the request's tool choice or response format needs. |
| `tool_violation`      | The model's reply broke the request's tool controls and was not submitted | The model's reply broke the request's tool controls.                                   |
| `reply_refused`       | The horde refused the worker's reply with a `400`                       | The AI Horde refused the worker's reply.                                               |
| `generation_error`    | The backend failed while generating                                     | The worker's backend failed while generating.                                          |

`TextJobSubmit.record_chat_worker_fault` writes the message to `chat_fault_reason` and `ChatWorkerFault` to
`chat_fault_rc` before the fault is applied, in its own commit (`TextWaitingPrompt.record_chat_worker_fault`), so the
status and the `faulted` signal include it when a fault crosses `FAULTED_GENERATIONS_LIMIT`.

The route does not write anything when the generation is not pending, or when the horde refused a reply of the same
generation. That refusal's message is more specific, so it is kept in place of a worker's `reply_refused`. A missing or unknown
value is not stored, and the fault is accepted without a reason, so an unrecognized reason does not prevent faulting
the job. The value is ignored on every submit other than a chat job's fault.

A failed write is logged and the fault is still applied. The fault counts toward the worker's counters as shown in
the table in [Refusal record and worker counters](#refusal-record-and-worker-counters).
Faulted submits are counted by reason under [Worker fault metrics](#worker-fault-metrics).

## Pricing

The [admission and charging constants](service_limits.md#admission-and-charging) collect free-output thresholds,
token estimates, floors and surcharges, including the different units used for context sizing and settlement.

A chat generation is charged and rewarded exactly as a text generation with the same reply, through the text kudos
formula, and stores `charge_basis` `output_estimate`.

The reply's characters are the content, the reasoning, and each tool call's function name and arguments
(`chat_reply_characters`, read by `TextProcessingGeneration.get_things_count`). The same count is the worker's speed
sample. The submit route passes the verified message to `get_things_count` before it is stored
(`TextJobSubmit.get_submitted_things_count`), since `generation` holds the content alone. A reply whose budget went to
reasoning is not recorded as a slow one.

The formula's token count is those characters divided by 4, rounded up, at least 20 and at most the requested
`max_length`, so a short reply to a large `max_tokens` is not charged the full request. Reported token counts
are stored and shown on the status route and do not change the charge. The basis is computed in one place,
`TextProcessingGeneration.get_charge_basis`.

The status route returns, per generation, `message` (with `tool_calls` and `reasoning_content` when the worker
submitted them), `finish_reason` (normalized for a forced function choice as described under
[Reply verification](#reply-verification)), `native_finish_reason`, `prompt_tokens`, `completion_tokens`,
`reasoning_tokens`, `charge_basis` and `queue_wait_seconds`, the seconds from the request's creation to the
generation's assignment. The text status route does not return any of them.

A request listing several `models` is priced as a text request with the same list. The quote, the upfront hold and
the shared key check use the costliest model in the list, so a cheap model listed beside an expensive one does not
lower them. The quote is also the value checked against `horde.max_kudos`
([ADR 0045](../decisions/0045-quote-hold-and-charge-text-requests-from-one-price.md)). The generation is charged at
the model that served it, and the charge is never more than the quote.

### Settlement on cancellation

When the client cancels, a streamed generation still in flight is settled at the cancel on the content posted by its
worker, under the same output estimate. `read_posted_progress` (`horde/chat_progress.py`) joins the generation's
`content` entries from the request's stream in `seq` order, leaving out reasoning.
`TextProcessingGeneration.settle_cancelled` prices those characters, pays the worker, charges the requester with the
usual extra burn and faults the generation as cancelled. The Horde measures the posted content itself, so it can be a
charge input. A worker-reported count cannot. A cancel before any post pays the floor of 20 tokens.

When the stream does not hold the generation's entries, the lease's accepted `bytes` are used in place of the
characters. They count a multibyte character more than once and include reasoning, so this rare fallback favours the
worker. On a Redis failure, the generation is settled at the floor.

The settlement stores the priced character count in the generation's `settled_character_count`. That column is null
on every other generation and is not shown on the status route. The posted content is not stored as the generation's
reply, so the status does not list a generation for it. `charge_basis` and `finish_reason` stay null on the cancelled
generation.

The Horde does not measure partial work on a request that does not stream. Its worker submits after the cancel and is
paid for the reply as usual.

### Free output and input allowances {#free-output-allowance}

A text or chat request within two allowances is admitted without holding its kudos upfront and is charged when its
generations settle:

- The free output allowance applies to `max_length`, the tokens to generate.
- The free input allowance applies to the prompt tokens processed by a worker. A worker cuts the front of a prompt
  away until the prompt and `max_length` fit `max_context_length`. A prompt longer than the space left beside
  `max_length` is therefore measured at that space, and a context larger than the prompt is measured at the prompt.

Above either allowance, the requester has to have kudos available, and they are held at admission. The amount held
is the same for both overages. It is computed from `max_length` and the highest multiplier among the requested
models, as for any text request, so prompt length does not change it. A chat request is not downgraded, so a requester who cannot cover the hold gets `403 KudosUpfront`, whose
message states the exceeded allowance. A text request with `allow_downgrade` is lowered instead:

- Over the output allowance, `max_length` is lowered to it.
- `max_context_length` is lowered to at most the input allowance plus `max_length`. Without this, a lower
  `max_length` would leave more of the context to the prompt. For a prompt over the input allowance, the worker cuts
  the front of the prompt away. This happens only under `context_fit: ignore`, where the client already accepts that
  cut. Under `reject` or `grow`, a request over the input allowance is refused.

A request without an eligible worker gets both floors. When it cannot be served by any online worker and it would be
refused for kudos (`KudosUpfront` or `SharedKeyInsufficientKudos`), the route deletes its row and returns
`403 NoEligibleWorker` instead, since kudos do not help it until such a worker comes online.

The message reads "No online worker can serve this request". When the workers' declarations are the cause, the gap
follows: "no online worker serving the model declares vision" for missing declarations, or "the request exceeds the
max_length limit of every online worker serving the model" for exceeded limits. With a gap, the body also includes
`impossible_reason` in the status route's format (see [Impossible reason](#impossible-reason)):

```json
--8<-- "docs/reference/chat_wire_examples.md:refusal-no-eligible-worker"
```

A request that covers its hold, or fits both floors, is created and queued whether or not a worker can serve it.

#### Allowance calculation

Both allowances are measured when the request is created, from the request's estimated wait on the workers eligible
for it at its requested `max_length` (`TextWaitingPrompt.require_upfront_kudos`, `compute_free_allowance`). They
follow the same curve, each with its own ceiling and floor:

```text
wait      = competing_tokens / (tokens_per_second * min(competing_jobs, eligible_threads) / eligible_threads)
allowance = ceiling   if wait <= full_wait
allowance = floor     if wait >= floor_wait
allowance = round(ceiling - (ceiling - floor) * (wait - full_wait) / (floor_wait - full_wait))   otherwise
```

The prompt tokens compared with the input allowance are
`min(estimated_prompt_tokens, max_context_length - max_length)` (`processed_prompt_tokens`). The estimate is the same
one used by context sizing. It is the prompt's characters divided by 3, and for a chat request each image is counted
as a worker counts it. It is taken after any style template and context sizing, so a context raised by `grow` is measured at its
raised size.

| Input               | Value |
| ------------------- | ----- |
| `competing_tokens`, `competing_jobs` | The outstanding tokens and generations of every queued text or chat request that at least one eligible worker could take, read from the in-process copy of the stored queue. The horde-wide queued text tokens and generations when a queue is not stored |
| `eligible_threads`  | The advertised threads of the eligible workers. With none, each allowance is its floor |
| `tokens_per_second` | The eligible workers' measured speed, each counted once per thread. A worker that has not recorded a speed counts at the assumed speed of an unmeasured worker, 10 tokens per second |
| Output `ceiling`    | `HORDE_TEXT_FREE_OUTPUT_CEILING`, default 4096: what an idle fleet serves free |
| Output `floor`      | `HORDE_TEXT_FREE_OUTPUT_FLOOR`, default 512: the chat default `max_tokens` stays free under any load |
| Input `ceiling`     | `HORDE_TEXT_FREE_INPUT_CEILING`, default 16384: the default context of current koboldcpp releases, so an idle fleet serves a default client's full context free |
| Input `floor`       | `HORDE_TEXT_FREE_INPUT_FLOOR`, default 4096: on a backed-up queue, only a short conversation's worth of input is free |
| `full_wait`         | `HORDE_TEXT_FREE_OUTPUT_WAIT_FULL_SECONDS`, default 60: a worker that clears its queue within a minute keeps its users at the ceilings however many requests the queue holds |
| `floor_wait`        | `HORDE_TEXT_FREE_OUTPUT_WAIT_FLOOR_SECONDS`, default 300: from five minutes of queue ahead, only the floors are free |

The wait is the estimate that the status route reports as `wait_time` (`estimate_queue_wait_seconds`), over the same
competing requests and the same throughput. It leaves out the request's own output. That output is not queued yet,
and its length determines whether an upfront hold is required. The wait counts queued output only, so a queue of
long-prompt requests looks shorter than it is until the workers' measured speed falls.

A queued request competes when one eligible worker could take it, based on the worker's models, chat opt-in and
length limits. A chat request needs a worker that serves one of its models with chat, within the worker's chat
limits. A text request needs a worker that takes text requests, within its text limits. A chat request queued on a
model shared with text-only workers therefore does not count against a text request served by those workers.

The kudos of a request that does not allow slow workers are always held upfront. With
`HORDE_UPFRONT_KUDOS_ON_WORKERLIST` set to `1`, the kudos of a request that lists workers are held upfront as well,
and the request cannot be downgraded. The availability measured for the allowance is cached for the request's status
and reused by the worker check after activation, so the eligible-worker query runs once at creation. It also runs
for a dry run. A downgrade changes the eligible workers, so the check after a downgrade queries them again.

The instruments for the allowances are listed under [Allowance metrics](#allowance-metrics).

## Chat model list

Example: [Chat model list](chat_wire_examples.md#chat-model-list).

`GET /v2/status/models?type=text&chat=true` lists only the text models that at least one online chat worker serves,
each with the usual fields plus a `chat` object. Without `chat=true` the entries do not include `chat` and the
response is the plain list. `chat=true` with another `type` returns `400`.

The text `count` leaves out the threads of workers that set `prompt_jobs: false`, since they do not serve text requests.
A model served only by such workers is still listed, with `count` 0, and `chat.workers` reports its chat workers.

| `chat` field         | Value                                                                                  |
| -------------------- | -------------------------------------------------------------------------------------- |
| `workers`            | Online workers, not in maintenance, that serve chat jobs with the model                |
| `max_context_length` | The largest `chat_limits.max_context_length` among them                                |
| `max_length`         | The largest `chat_limits.max_length` among them                                        |
| `features`           | The sorted union of their `chat_features`, guarantees included                         |
| `created`            | Unix seconds of the earliest `workers.created` among them. `null` when none records it |

The entry's `queued` and `jobs` are the model's queue, which chat requests share with text requests. The entries come
from the same `models_cache` that the plain list reads, filtered as usual. The chat object comes from one query over
the online chat workers. Both responses go through the route's two-second cache, keyed by the query string.
`created` changes when the earliest of those workers goes offline. The Horde does not keep a first-seen time per
model.

## Streaming progress

Examples: [Progress post](chat_wire_examples.md#progress-post), [Progress accepted](chat_wire_examples.md#progress-accepted),
[Progress after a cancel](chat_wire_examples.md#progress-after-a-cancel),
[Progress out of sequence](chat_wire_examples.md#progress-out-of-sequence).

A request sent with `stream: true` is stored with the stream hint, `stream_progress: true` in `chat_extras`, and its
job payload includes the same key. The hint does not change the reply and is not in the operation fingerprint. A
worker posts the text generated so far to `POST /v2/generate/text/progress` only for a job whose payload includes the
hint, and still submits the whole reply to the submit route.

| Field           | Value                                                                                     |
| --------------- | ----------------------------------------------------------------------------------------- |
| `apikey` header | The worker owner's API key, as on submit                                                  |
| `id`            | The generation id from the pop                                                            |
| `seq`           | 1 for the first post of the generation, then one more for each                            |
| `delta.content` | The text since the previous post. Empty only when `delta.reasoning_content` is set        |
| `delta.reasoning_content` | Optional: the reasoning since the previous post, separate from `delta.content`  |

A delta whose `content` and `reasoning_content` are both empty or absent returns `400 BadRequest`. Reasoning
counts toward the byte cap with the content. An accepted post returns `200` with
`{"accepted_seq": <seq>, "cancelled": <bool>}`. `cancelled` is `true` once the request was cancelled. A post that
repeats the last accepted `seq` with the same content and reasoning returns the same body and does not append an
entry. After a lost response, the worker retries the post unchanged.

| Status | Return code                 | Meaning                                                                      |
| ------ | --------------------------- | ---------------------------------------------------------------------------- |
| `400`  | `BadRequest`                | The delta includes neither content nor reasoning                              |
| `404`  | `ChatJobAborted`            | The generation does not have a lease and is faulted, as after its lease lapsed or its request was cancelled, or is not stored, as after its request expired. Stop generating. Do not submit |
| `404`  | `ChatProgressNotStreaming`  | The generation does not have a lease and is stored and not faulted: not streamed, already submitted or past its lease. Stop posting. Still submit |
| `403`  | `WrongCredentials`          | The API key is not the key of the worker's owner                             |
| `409`  | `ChatProgressOutOfSequence` | `seq` is not the next one, or repeats the last one with other content. The body adds `expected_seq` |
| `413`  | `ChatProgressCapReached`    | The generation reached its entry or byte cap. Stop posting. Still submit     |
| `503`  | `ChatProgressUnavailable`   | Redis could not be reached                                                   |

### Progress lease

When a generation with the hint is assigned, the pop writes the lease `horde:chat:lease:<generation id>` on the chat
signal database. The lease is a hash of `request`, `worker`, `model`, `owner` (the owner's user id), `key` (a SHA-256
of the owner's stored key hash), `max_bytes`, `fake`, the job lease's `started` (Unix seconds), `job_ttl`,
`lease_cap` and `trusted` (`1` or `0`) and, once the request is cancelled, `cancelled` (`1`). It expires
`CHAT_PROGRESS_LEASE_GRACE_SECONDS` (90) after the job's TTL, which covers the stale-generation thread's 60 second
tick. A job lease renewal moves that expiry with it.

The route authenticates from the lease alone and does not read Postgres. A key reset during the job therefore takes
effect for posts only once the lease ends.

For a post without a lease, the route reads the generation once to distinguish `ChatJobAborted` from
`ChatProgressNotStreaming`. Only a post that extends the job lease writes to Postgres (see [Job lease](#job-lease)).
A fake generation's posts receive the same responses as a real generation's posts, but are not appended to the
stream.

### Stream entries and caps

One Lua script checks and appends a post atomically. The lease hash also holds the last accepted `seq`, the bytes
accepted so far and the last content and reasoning. An accepted delta is appended to the stream
`horde:chat:stream:<request id>` with fields `gen` (the generation id), `seq`, `content`, `reasoning_content` when the
delta includes reasoning, and the lease's `worker` and `model`. The front computes the reply's `system_fingerprint`
from `worker` and `model` at the first delta. A lease without a `model` field gives entries without one. Caps, in
`horde/chat_progress.py`:

| Constant                            | Value                     | Reason                                                                 |
| ----------------------------------- | ------------------------- | ---------------------------------------------------------------------- |
| `MAX_CHAT_PROGRESS_ENTRIES`         | 1000 per generation       | One post per second covers past the front's 600 second stream budget   |
| `CHAT_PROGRESS_BYTES_PER_TOKEN`     | 16 bytes per `max_length` token | A token decodes to a few characters of at most four UTF-8 bytes  |
| `CHAT_PROGRESS_STREAM_TTL_SECONDS`  | 900, reset on each append | The front's stream budget plus 300 seconds for a stalled reader        |
| `CHAT_PROGRESS_STREAM_MAX_ENTRIES`  | 4000, approximate trim    | Room for every attempt a request gets before it is faulted              |

A successful submit deletes the lease and leaves the stream to expire, so a reader reconciles what it relayed with
the final reply. When a generation with a lease faults, on a faulted submit or in the stale-generation thread, an
entry with `gen` and `ended: 1` is appended to the stream and the lease is deleted. The route does not publish on the
completion signal channel.

### Progress cancellation

When the cancel route claims a streamed request's cancellation, it sets `cancelled` on the lease of each generation
still in flight and appends that generation's `gen` and `ended: 1` entry. Both happen in one transaction, which
writes only leases that still exist. The leases are kept, so the worker's next post is still accepted, and its `200`
includes `cancelled: true`. The delta in that post was generated before the worker read the flag, and it is harmless
after the ended marker. The worker then stops generating and does not submit.

Before flagging the leases, the route settles each of those generations on its streamed content (see
[Pricing](#pricing)). A submit that arrives after the cancel, from a worker that did not post again, therefore
returns `400 AbortedGen`.

Maintenance mode's abort does not flag the leases, since it lets in-flight jobs settle. A fake generation's lease is
flagged without an `ended` entry.

Writing, flagging and deleting the lease and the `ended` entry are best effort. A Redis failure is logged and does not
fail the pop, submit, fault or cancel.

## Completion signal

Chat requests publish to Redis channel `horde:chat:<request id>` on the cache's Redis host. The publishing client
uses logical database `chat_signal_db` (7). Redis delivers a pub/sub message to subscribers on any logical database,
so a subscriber only needs the host.

Each message is `{"id": "<request id>", "event": "<event>", "generations": <n>}`,
where `generations` counts the generations with a stored result. A `faulted` message also includes `fault_reason`
and `fault_rc` when a reply to the request was refused or a worker sent a known fault reason. A client can then learn
why the request faulted even after the expired row is deleted. A message does not include generated text.

| Event        | Published when                                                                    |
| ------------ | --------------------------------------------------------------------------------- |
| `generation` | A submit stored a generation, after its commit                                     |
| `done`       | After `generation`, when the submit completed the request                          |
| `cancelled`  | The cancel route claimed the cancellation, or maintenance mode aborted the request |
| `faulted`    | The cleanup thread faulted the request, or claimed its expiry                      |

An expired request's row is deleted in the same cleanup pass that claims its expiry, as a text request's is, so the
status route then returns `404`. The `faulted` event for an expiry is published after that deletion commits, so a
client woken by it reads that settled state. A request faulted by repeated worker faults keeps its row until it
expires, and its status reports `faulted`.

Publishing is best effort. A Redis failure is logged and does not fail the submit, cancel or cleanup that published.
A subscriber that misses a message can get the result from the status route. A client can subscribe only after it
has the request id, so it checks the status once after subscribing to cover an event published in between.

## Metrics

The instruments below are in `horde/metrics.py`. The job lease counters are listed beside the rule they measure,
under [Lease metrics](#lease-metrics).

### Adjustment metrics

The `horde.chat.max_length_lowered` counter records each request whose `max_length` was lowered (see
[Output limit](#output-limit)). Its attributes are `horde.requested_bucket` and `horde.declared_bucket`, both in the
`TEXT_LENGTH_BUCKETS` labels, and `horde.dry_run`. The front's `horde.oai.completions` counter records the
`finish_reason` of a delivered completion and whether its request was lowered, and the `horde.oai.request.max_tokens`
histogram records each request's completion limit by its source (see [Metrics](chat_front.md#metrics)).

### Reasoning metrics

Two counters and the front's instruments show how often the reasoning budget runs out and how often a reply is lost
to reasoning (see [Reasoning](#reasoning)):

| Counter                               | Attributes                                                     | Counts |
| ------------------------------------- | -------------------------------------------------------------- | ------ |
| `horde.chat.reasoning_effort_default` | `horde.model`, `horde.applied`                                 | Chat job pops whose client did not send `reasoning_effort`. `horde.applied` is `true` when the worker declares the feature and received `medium`, and `false` when it does not declare it, so its reasoning is not capped by the Horde |
| `horde.chat.reasoning_marker`         | `horde.model`, `horde.where` (`ReasoningMarkerPlace`)          | Stored chat replies with a sign of the budget. `reasoning` is the marker in `reasoning_content`, `content` is the marker in `content`, and `open_think` is a `content` that starts with a `<think>` opening tag, after leading whitespace, with empty `reasoning_content`. A reply is counted once for each place it matches |

The marker match (`REASONING_BUDGET_EXCEEDED_MARKER` in `horde/classes/kobold/chat_request.py`) is used for
telemetry. It does not establish a worker contract. Only a submit that stored its reply is counted, so a repeated
submit is not counted again. The front's `horde.oai.completions` counter classifies each delivered completion by
`content` and `reasoning_effort`. The `horde.oai.reasoning_share` histogram records the share of its tokens spent on
reasoning. A completion without visible text is logged with its completion limit (see [Metrics](chat_front.md#metrics)
and [No-visible-text log line](chat_front.md#no-visible-text-log-line)).

### Worker fault metrics

The submit route counts every faulted chat submit by the worker's reason (see
[Worker fault reasons](#worker-fault-reasons)):

| Counter                    | Attributes                                                                                   | Counts                    |
| -------------------------- | -------------------------------------------------------------------------------------------- | ------------------------- |
| `horde.chat.worker_faults` | `horde.reason` (a `fault_reason`, `unknown` or `none`), `horde.worker_trusted`               | Faulted chat submits      |
| `horde.chat.worker_fault_exemptions` | `horde.reason`, `horde.worker_trusted` | Generations exempted from dropped-job accounting by a worker-reported reason |

`unknown` is a value that is not in `CHAT_WORKER_FAULT_MESSAGES`, and `none` is a submit without `fault_reason`. The
text sent by a worker is not used as an attribute. The count is recorded before the fault is applied, so a repeated
fault submit for a generation that is already faulted is counted again. The counter records only the worker's reason.
A refusal stored by the Horde is not counted. The worker's fault after it is counted once, with the worker's reason
(`reply_refused` from a worker that follows the SDK).

The exemption counter increments once per generation when the worker's submit applies the fault and the reported
reason qualifies for an exemption.

That same exemption emits the OpenTelemetry log event `horde.chat.worker_fault_exempted` with `worker_id`,
`generation_id`, and `reason`. The logs can be filtered or grouped by worker over a time window independently of
trace sampling. Export them through `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` or the shared `OTEL_EXPORTER_OTLP_ENDPOINT`.
In Loki, keep the UUIDs as structured metadata so they do not create indexed streams per worker or generation.

### Allowance metrics

These instruments show the effect of the [free output and input allowances](#free-output-allowance). Only
`horde.generate.dry_run_cache_lookups` records dry runs.

| Instrument | Attributes | Records |
| --- | --- | --- |
| `horde.text.free_allowance.decisions` (counter) | `horde.requester` (`anonymous`, `registered`, `shared_key`), `horde.outcome` (`free`, `funded`, `refused`, `downgraded`), `horde.requested_bucket`, `horde.allowance_bucket`, `horde.prompt_bucket`, `horde.exceeded` (`none`, `output`, `input`, `both`), `horde.context_lowered`, `horde.chat` | Each request creation: admitted without a hold, admitted with kudos reserved, refused with `KudosUpfront` (including `SharedKeyInsufficientKudos`) or with `NoEligibleWorker` in their place, or lowered to the allowances |
| `horde.text.free_allowance.estimated_wait_seconds` (histogram) | `horde.chat`, `horde.requester` | The wait used to size the allowances. Not recorded when an eligible worker is not available |
| `horde.generate.dry_run_cache_lookups` (counter) | `horde.gentype`, `horde.chat`, `horde.outcome` (`hit`, `miss`, `bypassed`), `horde.quote_unknown` (`none`, `style`), `horde.admission_dependent` (`none`, `upfront_kudos`, `context_fit`) | Each dry run's quote cache lookup. A dry run is bypassed when either of the two attributes is not `none`, and it then takes the full admission path. `horde.quote_unknown` gives why the params changed after the lookup. `horde.admission_dependent` gives why the answer can depend on more than the quote: `upfront_kudos` for a request that could need kudos upfront, and `context_fit` for a prompt that does not fit the requested context under `grow`, `reject` or `truncate_oldest`. `upfront_kudos` with `horde.quote_unknown` `none` counts the dry runs kept off the cache by the allowances alone. A cached chat quote is checked against `horde.max_kudos` |
| `horde.text.upfront_hold.charge_ratio` (histogram) | `horde.chat`, `horde.requested_bucket` | At a request's completion, the total kudos charged to it divided by the kudos it held upfront. Recorded only for a request that held kudos. The hold is the request's quote, the most it can be charged, so the ratio is at most 1. A value above 1 is a charge that the hold did not cover |
| `horde.text.queue_wait_seconds` (histogram) | `horde.requester`, `horde.chat`, `horde.requested_bucket` | Each assignment's time from request creation to pop. A fake generation is not recorded |

The size buckets are those of `horde.size_bucket` under [Lease metrics](#lease-metrics): `<=512` (at most the
floor), `513-1024`, `1025-2048`, `2049-4096` (up to the ceiling) and `>4096`. At creation, `horde.requested_bucket`
uses the requested `max_length` before any downgrade. At assignment, it uses the stored `max_length`. The downgrade
log line is kept beside the `downgraded` outcome.

`horde.allowance_bucket` holds the output allowance. `horde.prompt_bucket` holds the prompt tokens compared with the
input allowance, before any downgrade: `<=4096` (at most the input floor), `4097-8192`, `8193-16384` (up to the input
ceiling), `16385-32768` and `>32768`. `horde.exceeded` lists the exceeded allowances. `horde.context_lowered` is true
when a downgrade lowered `max_context_length`, so the worker cuts more of a long prompt away. A downgrade for the
output allowance alone can also lower the context, so `horde.exceeded` does not show this.

## Implementation notes

### Activation and retries

The [operation key](#operation-key) claim is written during activation. The activation path commits in several
places. The `WaitingPrompt` constructor does not commit. `initiate_waiting_prompt` commits the inactive row with its
model rows and payload right after constructing it. The row counts toward the user's concurrency limit only after
activation. If admission fails before activation, the row is deleted. Admissions that run at the same moment are not
in each other's counts. The limit is therefore approximate for simultaneous submissions, and the route rate limits
bound the excess. The upfront kudos hold is committed before activation. Inside `WaitingPrompt._activate`,
`record_usage` commits the activation and the tax through `WaitingPrompt.refresh`, and a final commit follows the
style reward. The claim is set at the start of `TextWaitingPrompt._activate`, so the first of the two activation
commits writes it. The claim is kept on the waiting-prompt ORM object as a plain attribute. A deadlock retry rolls back and runs
`_activate` again, so the claim is written again.

### Capacity check implementation

The pop query applies the [worker capacity](#worker-capacity) rule as a correlated `NOT EXISTS` over the workers table
(`text_wp_speed_gate_clause`, `capable_chat_worker_clauses`). The feature test is `TextArrayContainsAll` in
`horde/classes/base/sql_constructs.py`:
`coalesce(chat_features, '{}'::text[]) @> coalesce(chat_required_features, '{}'::text[])` on PostgreSQL, and on
SQLite a `NOT EXISTS` over `json_each` of the required array for an element missing from `json_each` of the declared
array, with SQL NULL and JSON `null` read as `[]`.

`TextWorker.can_generate_with_eligibility_inputs` applies the same rule through
`TextWaitingPrompt.has_capable_chat_worker`, which keeps its result on the request object until the request's lengths
change.

### Status reads

The status route reads completion, cancellation, the fault flag and fault details in one statement before loading
the generations (see [Completion and cancellation](#completion-and-cancellation)). That statement adds one query to
every status read and every completion check of a waiting request, image `/check` included.

## Schema

`sql_statements/5.1.15.txt` adds the following columns. Columns are nullable unless a default is stated.
A constant default does not require a table rewrite.

| Table | Columns and types |
| --- | --- |
| `waiting_prompts` | `is_chat` (boolean, not null, default false), `messages` (JSONB, deferred in the ORM) |
| `waiting_prompts` | `operation_key` (UUID), `operation_fingerprint` (char 64), `context_adjustments` (JSONB) |
| `waiting_prompts` | `chat_extras` (JSONB, deferred in the ORM), `chat_required_features` (text array), `chat_conformance` (varchar, not null, default `strict`) |
| `waiting_prompts` | `chat_tools_temperature` (double precision), `chat_messages_offloaded` (boolean, not null, default false), `chat_fault_reason` (varchar 1000), `chat_fault_rc` (varchar 32) |
| `workers` | `accepts_chat_jobs` (boolean, not null, default false), `accepts_prompt_jobs` (boolean, not null, default true) |
| `workers` | `chat_features` (text array), `chat_max_context_length`, `chat_max_length`, `chat_model_id`, `image_transports` (text array) |
| `workers` | `chat_tools_max_temperature` (double precision), `nonconformant_replies` (integer, not null, default 0) |
| `processing_gens` | `message` (JSONB), `finish_reason` and `native_finish_reason` (varchar 32) |
| `processing_gens` | `prompt_tokens`, `completion_tokens`, `reasoning_tokens`, `charge_basis` (varchar 16) |
| `processing_gens` | `assigned_model`, `assigned_max_context_length`, `assigned_max_length`, `image_transport` (varchar 16) |
| `processing_gens` | `chat_refusal_rc` (varchar 32), `settled_character_count` (integer) |

The unique partial index `ix_waiting_prompts_user_operation_key` covers
`(user_id, operation_key) WHERE operation_key IS NOT NULL`. It is built with `CREATE UNIQUE INDEX CONCURRENTLY`, which
cannot run inside a transaction block. A failed build leaves an invalid index.

`db.create_all()` does not add columns to existing tables.

## Contract tests

The integration tests exercise the native routes with worker requests and submissions. See
`tests/integration/test_chat.py`:

| Contract | Test |
| --- | --- |
| Structured reply, status and signal | `test_a_chat_request_completes_with_its_structured_reply_and_signals` |
| Declaration validation | `test_an_invalid_chat_declaration_is_refused_on_pop` |
| Model and limits fixed at assignment | `test_the_assigned_model_and_limits_survive_a_later_change_of_declaration` |
| Tool reply and pricing | `test_a_tool_call_reply_is_popped_submitted_shown_and_charged_by_its_arguments` |
| Strict reply verification | `test_a_strict_request_refuses_a_reply_its_tool_choice_or_response_format_rules_out` |
| Text job compatibility | `test_a_chat_worker_still_pops_text_jobs_with_an_unchanged_response` |

Image transport and offload tests are in `tests/integration/test_chat_images.py`.
Progress and lease tests are in `tests/integration/test_chat_progress.py` and `tests/unit/test_chat_progress.py`.

## Code map

| Concept                          | File                                            | Symbol                                                |
| -------------------------------- | ----------------------------------------------- | ----------------------------------------------------- |
| Body validation and mapping      | `horde/classes/kobold/chat_request.py`          | `parse_chat_request`, `build_text_params`             |
| Worker targeting                 | `horde/classes/kobold/chat_request.py`          | `build_worker_targeting`                              |
| `horde` object and size limits   | `horde/chat_contract.py`                        | `ChatHordeOptions`, `MAX_CHAT_MESSAGE_COUNT`          |
| Flattened estimate               | `horde/classes/kobold/chat_request.py`          | `flatten_messages`, `estimate_chat_prompt_tokens`     |
| Declaration vocabulary           | `horde_sdk.generation_parameters.text.chat_policy` | `ChatFeature`, `ChatGuarantee`, `ChatConformance`, `required_chat_guarantees` |
| Request requirements             | `horde/classes/kobold/chat_request.py`          | `build_chat_request_traits`, `required_chat_features`, `chat_tools_temperature` |
| Client-side requirements (SDK)   | `horde_sdk.generation_parameters.text.chat_policy` | `chat_request_requirements`, `chat_service_gap`. `TestRequirementParity` in `tests/unit/test_chat_request.py` keeps both derivations equal |
| Request limits and defaults (SDK) | `horde_sdk.generation_parameters.text.chat_limits` | `MAX_CHAT_TOOL_COUNT`, `MAX_CHAT_TOOL_SPEC_BYTES`, `MAX_CHAT_TEXT_BYTES`, `MAX_CHAT_SCHEMA_NESTING`, `OPENAI_SAMPLING_RANGES`, `CHAT_SAMPLING_DEFAULTS` |
| Worker builders and fault reasons (SDK) | `horde_sdk.worker.chat_declaration`       | `ChatFaultReason`, `ChatFinishReason`, `ChatImageTransport` |
| Dispatch narrowing               | `horde/classes/kobold/chat_request.py`          | `build_worker_chat_extras`                            |
| Tool and format shapes           | `horde/chat_contract.py`                        | `ChatTool`, `ChatToolCall`, `ChatResponseFormat`      |
| Stored tools and format          | `horde/classes/kobold/chat_request.py`          | `build_chat_extras`                                   |
| Charged reply characters         | `horde/classes/kobold/chat_request.py`          | `chat_reply_characters`, `build_stored_reply`         |
| Sampling defaults in the payload | `horde/classes/kobold/chat_request.py`          | `build_chat_job_payload`                              |
| Submit route                     | `horde/apis/v2/kobold.py`                       | `ChatAsyncGenerate`                                   |
| Body size bound                  | `horde/apis/v2/kobold.py`                       | `read_chat_request_body`                              |
| Known model check                | `horde/apis/v2/kobold.py`                       | `ChatAsyncGenerate.ensure_model_known`                |
| Operation key claim              | `horde/apis/v2/kobold.py`                       | `ChatAsyncGenerate.activate_waiting_prompt`           |
| Operation fingerprint            | `horde/classes/kobold/chat_request.py`          | `build_operation_fingerprint`                         |
| Claim in the activation          | `horde/classes/kobold/waiting_prompt.py`        | `TextWaitingPrompt._activate`                         |
| Claim lookup and worker queries  | `horde/database/text_functions.py`              | `find_chat_operation_claim`, `is_chat_model_served`, `get_chat_model_offers` |
| Chat model list                  | `horde/apis/v2/base.py`                         | `Models.add_chat_offers`                              |
| Admission flag                   | `horde/config.py`                               | `Config.chat_admission_enabled`                       |
| Status and cancel route          | `horde/apis/v2/kobold.py`                       | `ChatAsyncStatus`                                     |
| Discriminator and messages       | `horde/classes/kobold/waiting_prompt.py`        | `TextWaitingPrompt.is_chat`, `TextWaitingPrompt.messages` |
| Stored features and extras       | `horde/classes/kobold/waiting_prompt.py`        | `TextWaitingPrompt.chat_required_features`, `TextWaitingPrompt.chat_extras` |
| Pop payload                      | `horde/classes/kobold/waiting_prompt.py`        | `TextWaitingPrompt.prepare_job_payload`               |
| Assignment snapshot              | `horde/classes/kobold/waiting_prompt.py`        | `TextWaitingPrompt.get_generation_assignment`         |
| Chat declaration on pop          | `horde/apis/v2/kobold.py`                       | `TextJobPop.validate_chat_declaration`                |
| Stored declaration               | `horde/classes/kobold/worker.py`                | `TextWorker.check_in`                                 |
| Worker eligibility               | `horde/classes/kobold/worker.py`                | `TextWorker.chat_refusal_reason`                      |
| Queue filter                     | `horde/database/text_functions.py`              | `get_sorted_text_wp_filtered_to_worker`               |
| Stream hint                      | `horde/classes/kobold/chat_request.py`          | `build_stored_chat_extras`, `CHAT_STREAM_PROGRESS_KEY`, `streams_progress` |
| Stream lease at pop and fault    | `horde/classes/kobold/processing_generation.py` | `TextProcessingGeneration._write_stream_lease`, `TextProcessingGeneration.end_progress_after_fault` |
| Progress route                   | `horde/apis/v2/kobold.py`                       | `TextJobProgress`                                     |
| Job lease and its renewal        | `horde/classes/kobold/processing_generation.py` | `TextProcessingGeneration.set_job_ttl`, `renew_text_job_ttl`, `renew_text_job_lease`, `text_job_lease_cap` |
| Speed gate (chat requests only)  | `horde/classes/kobold/worker.py`, `horde/classes/base/sql_constructs.py`, `horde/classes/kobold/waiting_prompt.py`, `horde/database/text_functions.py` | `get_text_worker_lease_capacity`, `get_effective_text_worker_speed`, `text_worker_lease_capacity_covers_clause`, `capable_chat_worker_clauses`, `TextArrayContainsAll`, `TextWaitingPrompt.has_capable_chat_worker`, `text_wp_speed_gate_clause`, `worker_may_be_speed_gated` |
| Over-capacity assignment records | `horde/classes/kobold/processing_generation.py` | `TextProcessingGeneration.over_capacity_at_assignment`, `TextProcessingGeneration._record_over_capacity_assignment`, `GateShadowOutcome` |
| Lease, append script and stream  | `horde/chat_progress.py`                        | `write_stream_lease`, `append_progress`, `end_progress_stream`, `APPEND_PROGRESS_SCRIPT` |
| Structured submit                | `horde/apis/v2/kobold.py`                       | `TextJobSubmit.prepare_chat_submission`               |
| Reply verification               | `horde/classes/kobold/chat_request.py`          | `verify_chat_reply`                                   |
| Stored reply and charge basis    | `horde/classes/kobold/processing_generation.py` | `TextProcessingGeneration.get_submission_columns`     |
| Completion signal                | `horde/chat_signal.py`                          | `publish_chat_event`                                  |
| Expiry and fault signals         | `horde/database/threads.py`                     | `collect_chat_faults`, `publish_chat_faults`          |
| Fault on repeated faulted jobs   | `horde/classes/base/processing_generation.py`, `horde/classes/base/waiting_prompt.py`, `horde/database/threads.py` | `ProcessingGeneration.fault_and_restart`, `WaitingPrompt.mark_faulted_after_repeated_faults`, `FAULTED_GENERATIONS_LIMIT`, `check_waiting_prompts` |
| Declaration gap on the status    | `horde/database/functions.py`                   | `find_chat_declaration_gap`, `get_worker_availability_for_request` |
| Signal database                  | `horde/redis_ctrl.py`                           | `chat_signal_db`                                      |
| Image fetch, normalise, encode   | `horde/image.py`                                | `fetch_public_image`, `load_chat_image`, `encode_chat_image` |
| Image storage at submit          | `horde/apis/v2/kobold.py`                       | `ChatAsyncGenerate.load_chat_images`, `ChatAsyncGenerate.upload_source_images` |
| Image references and transport   | `horde/classes/kobold/chat_request.py`          | `replace_image_urls`, `select_chat_transport`         |
| Messages offload                 | `horde/classes/kobold/chat_request.py`, `horde/apis/v2/kobold.py`, `horde/r2.py` | `build_chat_messages_offload`, `ChatAsyncGenerate.prepare_messages_offload`, `upload_chat_messages` |
| Messages URL at pop              | `horde/classes/kobold/waiting_prompt.py`        | `TextWaitingPrompt.get_pop_payload`, `CHAT_MESSAGES_URL_SECONDS` |
| Image parts at pop               | `horde/classes/kobold/waiting_prompt.py`        | `TextWaitingPrompt.build_worker_messages`             |
| Image cleanup                    | `horde/database/threads.py`                     | `collect_expired_chat_image_keys`                     |
| Image delete retry               | `horde/classes/kobold/waiting_prompt.py`        | `delete_stored_chat_images`, `retry_chat_image_deletes` |
| Schema migration                 | `sql_statements/5.1.15.txt`                     |                                                       |

## Related

- [Prompt provenance reference](prompt_provenance.md)
- [Style contract reference](style_contract.md), for `context_fit`
