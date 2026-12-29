# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Application metrics.

Two unrelated kinds of metric live here:

* :class:`WaitressMetrics` exposes the live Waitress task-dispatcher gauges
  via the legacy ``/metrics`` endpoint.

* The module-level histogram and counter constants below are the OpenTelemetry
  metric instruments used throughout the codebase. They are created via the
  documented Logfire API (``logfire.metric_histogram`` / ``logfire.metric_counter``),
  which returns a *proxy* instrument: the real SDK instrument is materialised
  on first ``record()`` / ``add()`` call, so module-level construction is safe
  even when this module is imported before ``logfire.configure()`` runs.

  Custom histogram bucket boundaries are configured by
  :func:`horde.telemetry.init_telemetry_early` via
  ``MetricsOptions(views=histogram_views())``. See :func:`histogram_views`.

Adding a new metric is one line: pick the right section, call the matching
``_*_histogram`` / ``logfire.metric_counter`` helper, and assign to a
module-level constant. The helper auto-registers the bucket profile.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import logfire

if TYPE_CHECKING:
    from opentelemetry.metrics import Histogram
    from opentelemetry.sdk.metrics.view import View


class WaitressMetrics:
    task_dispatcher: Any = None

    def setup(self, td: Any) -> None:
        self.task_dispatcher = td

    @property
    def queue(self) -> int:
        return len(self.task_dispatcher.queue)

    @property
    def threads(self) -> int:
        return len(self.task_dispatcher.threads)

    @property
    def active_count(self) -> int:
        # -1 to ignore the /metrics task
        return int(self.task_dispatcher.active_count) - 1


waitress_metrics = WaitressMetrics()


# ---------------------------------------------------------------------------
# OTel histogram bucket profiles
#
# Logfire's ``metric_histogram`` wrapper does not expose
# ``explicit_bucket_boundaries_advisory``, so we attach explicit boundaries
# via SDK ``View`` objects passed into ``logfire.configure(metrics=...)``
# (see ``histogram_views`` below).
# ---------------------------------------------------------------------------

BUCKETS_SECONDS = (
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    1.5,
    2.0,
    3.0,
    4.0,
    5.0,
    7.5,
    10.0,
    30.0,
    60.0,
    300.0,
    1800.0,
)
BUCKETS_COUNT = (0, 1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 5000)
BUCKETS_KUDOS = (0, 1, 10, 100, 1000, 10000, 100000)
BUCKETS_RATIO = (0, 0.05, 0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 1)
BUCKETS_RECAPTCHA_SCORE = (0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1)
BUCKETS_REQUEST_LIFECYCLE_SECONDS = (
    0,
    1,
    2,
    5,
    10,
    15,
    20,
    30,
    45,
    60,
    90,
    120,
    180,
    240,
    300,
    450,
    600,
    900,
    1200,
    1800,
    3600,
)
BUCKETS_FREE_ALLOWANCE_WAIT_SECONDS = (
    0,
    10,
    30,
    60,
    120,
    180,
    240,
    300,
    600,
)
"""The bucket boundaries of the estimated wait the free output allowance is sized by. The allowance is the ceiling up to
60 s and falls linearly to the floor at 300 s, so the boundaries split that span into 60 s steps; 600 s separates a
backed-up queue from one just past the floor."""

BUCKETS_CHARGE_TO_HOLD_RATIO = (
    0.1,
    0.25,
    0.5,
    0.75,
    1,
    1.5,
    2,
    3,
    5,
    10,
)
"""The bucket boundaries of a request's total charge divided by its upfront hold. The hold is computed from
``max_length`` and the charge from the delivered output and the prompt, so the ratio can fall well below 1 for a short
output and rise several times above it for a long output with a long prompt. 1 separates the requests charged more
than they held."""

BUCKETS_WORKER_ROWS_PASS_SECONDS = (
    60,
    120,
    300,
    600,
    900,
    1200,
    1800,
    2700,
    3600,
    7200,
)
"""The bucket boundaries of the time the rolling worker row refresh takes to rewrite every registered worker once. A pass
over tens of thousands of workers at a few hundred per tick takes tens of minutes, so the boundaries are dense between
10 and 30 minutes. 3600 is the lifetime of the row hashes: a pass longer than that leaves rows that were last written
by the rolling refresh older than the hashes would be kept for a dead builder."""

REQUEST_ESTIMATE_MINIMUM_ABSOLUTE_TOLERANCE_SECONDS = 60
REQUEST_ESTIMATE_RELATIVE_TOLERANCE = 0.5
REQUEST_ASSIGNMENT_PRESSURE_EVIDENCE = frozenset(
    {
        "none_eligible",
        "insufficient_window",
        "incomplete_return_history",
        "insufficient_replacement",
        "target_opportunity_seen",
        "compatible_capacity_returning",
        "preceding_arrivals_not_outpacing_drain",
        "arrival_outpaces_drain",
    },
)


_BUCKET_REGISTRY: dict[str, tuple[float, ...]] = {}


def _seconds_histogram(name: str, description: str) -> Histogram:
    _BUCKET_REGISTRY[name] = BUCKETS_SECONDS
    return logfire.metric_histogram(name, unit="s", description=description)


def _count_histogram(name: str, description: str) -> Histogram:
    _BUCKET_REGISTRY[name] = BUCKETS_COUNT
    return logfire.metric_histogram(name, unit="1", description=description)


def _kudos_histogram(name: str, description: str) -> Histogram:
    _BUCKET_REGISTRY[name] = BUCKETS_KUDOS
    return logfire.metric_histogram(name, unit="kudos", description=description)


def _ratio_histogram(name: str, description: str) -> Histogram:
    _BUCKET_REGISTRY[name] = BUCKETS_RATIO
    return logfire.metric_histogram(name, unit="1", description=description)


def _recaptcha_score_histogram(name: str, description: str) -> Histogram:
    _BUCKET_REGISTRY[name] = BUCKETS_RECAPTCHA_SCORE
    return logfire.metric_histogram(name, unit="1", description=description)


def _request_lifecycle_histogram(name: str, description: str) -> Histogram:
    _BUCKET_REGISTRY[name] = BUCKETS_REQUEST_LIFECYCLE_SECONDS
    return logfire.metric_histogram(name, unit="s", description=description)


def _free_allowance_wait_histogram(name: str, description: str) -> Histogram:
    _BUCKET_REGISTRY[name] = BUCKETS_FREE_ALLOWANCE_WAIT_SECONDS
    return logfire.metric_histogram(name, unit="s", description=description)


def _charge_to_hold_histogram(name: str, description: str) -> Histogram:
    _BUCKET_REGISTRY[name] = BUCKETS_CHARGE_TO_HOLD_RATIO
    return logfire.metric_histogram(name, unit="1", description=description)


def _worker_rows_pass_histogram(name: str, description: str) -> Histogram:
    _BUCKET_REGISTRY[name] = BUCKETS_WORKER_ROWS_PASS_SECONDS
    return logfire.metric_histogram(name, unit="s", description=description)


def histogram_views() -> list[View]:
    """Return SDK ``View`` objects mapping each registered histogram to its
    explicit bucket boundaries. Pass into
    ``logfire.configure(metrics=logfire.MetricsOptions(views=...))``.
    """
    from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View

    return [
        View(
            instrument_name=name,
            aggregation=ExplicitBucketHistogramAggregation(boundaries=list(boundaries)),
        )
        for name, boundaries in _BUCKET_REGISTRY.items()
    ]


# --- /generate request lifecycle ---------------------------------------------
generate_duration = _seconds_histogram(
    "horde.generate.duration",
    "End-to-end duration of a generate request",
)
generate_validate_duration = _seconds_histogram(
    "horde.generate.validate.duration",
    "Duration of GenerateTemplate.validate",
)
generate_initiate_wp_duration = _seconds_histogram(
    "horde.generate.initiate_wp.duration",
    "Duration of GenerateTemplate.initiate_waiting_prompt",
)
generate_activate_wp_duration = _seconds_histogram(
    "horde.generate.activate_wp.duration",
    "Duration of GenerateTemplate.activate_waiting_prompt",
)
generate_init_wp_build_duration = _seconds_histogram(
    "horde.generate.init_wp.build.duration",
    "Duration of WaitingPrompt constructor within initiate_waiting_prompt",
)
generate_init_wp_kudos_check_duration = _seconds_histogram(
    "horde.generate.init_wp.kudos_check.duration",
    "Duration of upfront-kudos/active-workers check within initiate_waiting_prompt",
)
generate_validate_find_user_duration = _seconds_histogram(
    "horde.generate.validate.find_user.duration",
    "Duration of the shared-key/api-key user resolution within generate validate",
)
generate_validate_wp_count_duration = _seconds_histogram(
    "horde.generate.validate.wp_count.duration",
    "Duration of count_waiting_requests within generate validate",
)
generate_validate_prompt_filter_duration = _seconds_histogram(
    "horde.generate.validate.prompt_filter.duration",
    "Duration of the prompt regex suspicion check within generate validate",
)
generate_source_upload_duration = _seconds_histogram(
    "horde.generate.source_upload.duration",
    "Duration of the source image/mask object-storage uploads within image activate_waiting_prompt",
)

# --- waiting-prompt activation / kudos ---------------------------------------
wp_calculate_kudos_duration = _seconds_histogram(
    "horde.wp.calculate_kudos.duration",
    "Duration of ImageWaitingPrompt.calculate_kudos",
)
wp_kudos_model_duration = _seconds_histogram(
    "horde.wp.kudos.torch.duration",
    "Duration of KudosModel.calculate_kudos model forward pass",
)
wp_kudos_commit_duration = _seconds_histogram(
    "horde.wp.kudos.commit.duration",
    "Duration of db.session.commit() at end of calculate_kudos",
)
wp_activate_post_super_duration = _seconds_histogram(
    "horde.wp.activate.post_super.duration",
    "Duration of stable WP.activate body after super().activate()",
)
wp_activate_post_kudos_duration = _seconds_histogram(
    "horde.wp.activate.post_kudos.duration",
    "Duration of post_super body after calculate_kudos returns",
)
wp_activate_base_record_usage_duration = _seconds_histogram(
    "horde.wp.activate.base.record_usage.duration",
    "Duration of base WP.activate->record_usage (horde tax)",
)
wp_activate_base_commit_duration = _seconds_histogram(
    "horde.wp.activate.base.commit.duration",
    "Duration of trailing db.session.commit() in base WP.activate",
)
wp_activate_duration = _seconds_histogram(
    "horde.wp.activate.duration",
    "Duration of WaitingPrompt.activate inner body",
)
wp_activation_age = _seconds_histogram(
    "horde.wp.activation_age",
    "Elapsed time between WP create and activation",
)
request_time_to_first_start = _request_lifecycle_histogram(
    "horde.request.time_to_first_start",
    "Elapsed time between request creation and its first real worker assignment",
)
request_time_to_completion = _request_lifecycle_histogram(
    "horde.request.time_to_completion",
    "Elapsed time between request creation and successful completion",
)
request_time_to_expiry = _request_lifecycle_histogram(
    "horde.request.time_to_expiry",
    "Elapsed time between request creation and expiry",
)
request_outcomes = logfire.metric_counter(
    "horde.request.outcomes",
    unit="1",
    description="Terminal request outcomes used to interpret lifecycle latency",
)
text_empty_generations = logfire.metric_counter(
    "horde.text.empty_generations",
    unit="1",
    description="Text generations submitted with empty or whitespace-only text, split by model, bridge agent and state",
)
text_lease_renewals = logfire.metric_counter(
    "horde.text.lease_renewals",
    unit="1",
    description="Chat progress posts that extended the job lease or found it at its cap, split by worker trust",
)
text_stale_aborts = logfire.metric_counter(
    "horde.text.stale_aborts",
    unit="1",
    description="Text and chat jobs aborted because their lease lapsed before a submit, split by worker trust and horde.chat",
)


@dataclass(frozen=True)
class LengthBuckets:
    """Represents a bounded vocabulary of labels for a token length recorded as a metric attribute.

    A length is labelled by the first upper bound it does not exceed, and by the last label when it exceeds them all,
    so an attribute never carries the raw length.
    """

    upper_bounds: tuple[int, ...]
    """The inclusive upper bound of each label but the last, ascending."""
    labels: tuple[str, ...]
    """One label per upper bound, then the label for a length above the last bound."""

    def label(self, length: int) -> str:
        """Return the label of ``length``."""
        for upper_bound, bucket_label in zip(self.upper_bounds, self.labels, strict=False):
            if length <= upper_bound:
                return bucket_label
        return self.labels[-1]


TEXT_LENGTH_BUCKETS = LengthBuckets(
    upper_bounds=(
        512,
        1024,
        2048,
        4096,
    ),
    labels=(
        "<=512",
        "513-1024",
        "1025-2048",
        "2049-4096",
        ">4096",
    ),
)
"""The labels of a text request's ``max_length`` and of its free output allowance in every text metric that records a
length. Nearly every legacy request asks for at most 512 tokens, the free allowance floor. 1024 and 2048 are the output
limits slow workers commonly declare, so the gate shadow records separate the requests each of those workers would be
refused. 4096 is the free allowance ceiling, so ``>4096`` holds the requests that always need kudos upfront."""

TEXT_PROMPT_BUCKETS = LengthBuckets(
    upper_bounds=(
        4096,
        8192,
        16384,
        32768,
    ),
    labels=(
        "<=4096",
        "4097-8192",
        "8193-16384",
        "16385-32768",
        ">32768",
    ),
)
"""The labels of a text request's processed prompt tokens in the free allowance decisions. 4096 and 16384 are the free
input allowance floor and ceiling, so ``<=4096`` holds the prompts that are always free and the two buckets above 16384
hold the prompts that always need kudos upfront."""

text_gate_shadow_assignments = logfire.metric_counter(
    "horde.text.gate_shadow.assignments",
    unit="1",
    description=(
        "Text and chat jobs assigned to a worker whose measured speed does not finish their max_length inside the "
        "base lease, split by worker trust, size bucket and chat"
    ),
)
text_gate_shadow_outcomes = logfire.metric_counter(
    "horde.text.gate_shadow.outcomes",
    unit="1",
    description=(
        "Outcomes (completed, faulted, aborted) of text and chat jobs assigned over the worker's lease capacity, split "
        "by worker trust, size bucket and chat"
    ),
)
text_gate_shadow_service_seconds = _request_lifecycle_histogram(
    "horde.text.gate_shadow.service_seconds",
    "Pop to submit time of completed text and chat jobs assigned over the worker's lease capacity",
)


class TextRequester(enum.StrEnum):
    """The kind of requester a text request was created by, as a metric attribute."""

    ANONYMOUS = "anonymous"
    """The anonymous user, without a shared key."""

    REGISTERED = "registered"
    """A registered user with the user's own API key."""

    SHARED_KEY = "shared_key"
    """Any user through a shared key."""

    @classmethod
    def from_request(cls, *, anonymous: bool, shared_key: bool) -> TextRequester:
        """Return the kind of requester of a request.

        Args:
            anonymous: Whether the requesting user is the anonymous user.
            shared_key: Whether the request was made with a shared key, which takes precedence.
        """
        if shared_key:
            return cls.SHARED_KEY
        if anonymous:
            return cls.ANONYMOUS
        return cls.REGISTERED


class FreeAllowanceOutcome(enum.StrEnum):
    """The outcome of the free output and input allowances for a text request at its creation."""

    FREE = "free"
    """The request was created without kudos held upfront."""

    FUNDED = "funded"
    """The request needed kudos upfront and the requester's kudos were reserved."""

    REFUSED = "refused"
    """The request was refused with ``KudosUpfront`` for want of kudos."""

    DOWNGRADED = "downgraded"
    """The request's ``max_length`` or ``max_context_length`` was lowered to the allowances, which the requester
    allowed."""


class FreeAllowanceExceeded(enum.StrEnum):
    """Which free allowances a text request exceeded at its creation, as a metric attribute."""

    NONE = "none"
    """The request was within both allowances."""

    OUTPUT = "output"
    """The request's ``max_length`` was above the free output allowance."""

    INPUT = "input"
    """The request's processed prompt tokens were above the free input allowance."""

    BOTH = "both"
    """The request was above both allowances."""

    @classmethod
    def from_flags(cls, *, exceeds_output: bool, exceeds_input: bool) -> FreeAllowanceExceeded:
        """Return the value for a request.

        Args:
            exceeds_output: Whether the request exceeded the free output allowance.
            exceeds_input: Whether the request exceeded the free input allowance.
        """
        if exceeds_output and exceeds_input:
            return cls.BOTH
        if exceeds_output:
            return cls.OUTPUT
        if exceeds_input:
            return cls.INPUT
        return cls.NONE


text_free_allowance_decisions = logfire.metric_counter(
    "horde.text.free_allowance.decisions",
    unit="1",
    description=(
        "Free output and input allowance decisions at text request creation, split by requester, outcome, requested "
        "and allowance size bucket, prompt size bucket, the allowances exceeded, whether a downgrade lowered the "
        "context and whether the request is a chat request"
    ),
)
text_free_allowance_estimated_wait_seconds = _free_allowance_wait_histogram(
    "horde.text.free_allowance.estimated_wait_seconds",
    "Estimated wait used to size the free output and input allowances of a text request, at the request's creation",
)

text_upfront_hold_charge_ratio = _charge_to_hold_histogram(
    "horde.text.upfront_hold.charge_ratio",
    (
        "Total kudos charged to a completed text request divided by the kudos it held upfront, split by requested size "
        "bucket and whether the request is a chat request"
    ),
)


class DryRunCacheOutcome(enum.StrEnum):
    """The result of looking up a dry run's quote in the quote cache."""

    HIT = "hit"
    """The cached quote was returned."""

    MISS = "miss"
    """The quote could have come from the cache, but none was cached, so it was computed."""

    BYPASSED = "bypassed"
    """The cache was not used, for a reason in ``DryRunQuoteUnknown`` or ``DryRunAdmissionDependent``, so the quote was
    computed."""


class DryRunQuoteUnknown(enum.StrEnum):
    """Why the quote cache key of a dry run is not known when the cache is read.

    The cache is read before validation, keyed by the params as sent. A step that changes the params after that read
    makes the cached quote belong to other params.
    """

    NONE = "none"
    """The params as sent are the params the quote is computed from."""

    STYLE = "style"
    """The request uses a style or template fields, which change the resolved request."""


class DryRunAdmissionDependent(enum.StrEnum):
    """Why a dry run's answer can depend on more than its quote.

    A dry run also previews admission, which depends on the requester, the queue and the prompt. A cached quote cannot
    stand in for that preview.
    """

    NONE = "none"
    """Admission does not depend on anything the quote leaves out."""

    UPFRONT_KUDOS = "upfront_kudos"
    """The request could need kudos upfront, so the dry run can be refused for a requester without them."""

    CONTEXT_FIT = "context_fit"
    """The prompt does not fit the requested context and ``context_fit`` is not ``ignore``, so context fitting can
    refuse the dry run."""


dry_run_cache_lookups = logfire.metric_counter(
    "horde.generate.dry_run_cache_lookups",
    unit="1",
    description=(
        "Dry-run quote cache lookups, split by gentype, chat, outcome (hit, miss, bypassed), why the quote key was"
        " unknown at lookup and why admission depends on more than the quote"
    ),
)
text_queue_wait_seconds = _request_lifecycle_histogram(
    "horde.text.queue_wait_seconds",
    "Time from a text request's creation to a job's assignment, split by requester, chat and requested size bucket",
)

# These instruments form the shadow-validation contract for scheduling
# estimators. Candidate code records paired forecasts and observations through
# the helpers below. Monitoring opens promotion only after every request type
# and milestone satisfies the sample, accuracy, calibration, and error thresholds.
request_estimate_absolute_error = _request_lifecycle_histogram(
    "horde.request.estimate.absolute_error",
    "Absolute error of a shadow request scheduling estimate",
)
request_estimate_validations = logfire.metric_counter(
    "horde.request.estimate.validations",
    unit="1",
    description="Shadow scheduling-estimate validations split by tolerance result",
)
request_estimate_quantile_coverage = logfire.metric_counter(
    "horde.request.estimate.quantile_coverage",
    unit="1",
    description="Observed coverage of a shadow scheduling estimate's p90 bound",
)
request_stall_validations = logfire.metric_counter(
    "horde.request.stall.validations",
    unit="1",
    description="Shadow stall-signal validations split by confusion-matrix outcome",
)
request_scheduling_events_dropped = logfire.metric_counter(
    "horde.request.scheduling_events_dropped",
    unit="1",
    description="Shadow scheduling events dropped before validation",
)
request_assignment_pressure_dispatch_opportunities = _count_histogram(
    "horde.request.assignment_pressure.dispatch_opportunities",
    "Compatible worker dispatch opportunities observed while a request waited",
)
request_assignment_pressure_lost_opportunities = _count_histogram(
    "horde.request.assignment_pressure.lost_opportunities",
    "Compatible dispatch opportunities consumed by work preceding the request",
)
request_assignment_pressure_returned_capacity = _count_histogram(
    "horde.request.assignment_pressure.returned_capacity",
    "Compatible pop batches that returned capacity while a request waited",
)
request_assignment_pressure_active_preceding = _count_histogram(
    "horde.request.assignment_pressure.active_preceding_dispatches",
    "Preceding compatible pop batches still occupying worker threads",
)
request_assignment_pressure_arriving_work = _count_histogram(
    "horde.request.assignment_pressure.arriving_preceding_work",
    "Normalized compatible work that arrived ahead during the observation window",
)
request_assignment_pressure_returned_work = _count_histogram(
    "horde.request.assignment_pressure.returned_work",
    "Normalized work returned by compatible capacity during the observation window",
)
request_assignment_pressure_lost_share = _ratio_histogram(
    "horde.request.assignment_pressure.lost_opportunity_share",
    "Share of compatible dispatch opportunities consumed by preceding work",
)
request_assignment_pressure_samples = logfire.metric_counter(
    "horde.request.assignment_pressure.samples",
    unit="1",
    description="Request-specific assignment-pressure samples split by bounded evidence state and advisory verdict",
)
worker_availability_cache_lookups = logfire.metric_counter(
    "horde.worker_availability.cache_lookups",
    unit="1",
    description=(
        "Per-request worker-availability cache reads, split by outcome (hit, absent, generation_mismatch, malformed), "
        "gentype and whether the request is a chat request"
    ),
)


class WorkerRowsTier(enum.StrEnum):
    """The background refresh that wrote a worker's stored details rows, as the ``horde.worker_rows.tier`` attribute.

    The attribute is not named ``horde.tier``, because a deployment can promote the ``horde.tier`` resource attribute
    to a metric label, and a data point attribute of the same name would be merged into that label.
    """

    ACTIVE = "active"
    """The worker list job, which rewrites every active worker on each run."""

    DIRTY = "dirty"
    """The drain of workers marked dirty by a change to their details."""

    ROLLING = "rolling"
    """The rolling pass, which rewrites every registered worker in ID order."""


worker_rows_written = logfire.metric_counter(
    "horde.worker_rows.written",
    unit="1",
    description="Worker details rows written to the row store, one per worker and view, split by horde.worker_rows.tier",
)
worker_rows_rolling_pass_duration = _worker_rows_pass_histogram(
    "horde.worker_rows.rolling_pass_duration",
    "Time between two wraps of the rolling worker row refresh, which rewrites every registered worker once per pass",
)


def record_request_assignment_pressure(
    *,
    gentype: str,
    evidence: str,
    might_stall: bool,
    dispatch_opportunities: int,
    lost_opportunities: int,
    returned_capacity: int,
    active_preceding_dispatches: int,
    arriving_preceding_work: float,
    returned_work: float,
) -> None:
    """Record bounded diagnostics for one assignment-pressure calculation."""

    counts = (
        dispatch_opportunities,
        lost_opportunities,
        returned_capacity,
        active_preceding_dispatches,
        arriving_preceding_work,
        returned_work,
    )
    if any(count < 0 for count in counts):
        raise ValueError("Assignment-pressure values must be non-negative")
    if lost_opportunities > dispatch_opportunities:
        raise ValueError("Lost opportunities cannot exceed compatible dispatch opportunities")
    if evidence not in REQUEST_ASSIGNMENT_PRESSURE_EVIDENCE:
        raise ValueError(f"Unknown assignment-pressure evidence state: {evidence}")

    histogram_attributes: dict[str, str | bool] = {
        "horde.gentype": gentype,
        "horde.might_stall": might_stall,
    }
    request_assignment_pressure_dispatch_opportunities.record(dispatch_opportunities, histogram_attributes)
    request_assignment_pressure_lost_opportunities.record(lost_opportunities, histogram_attributes)
    request_assignment_pressure_returned_capacity.record(returned_capacity, histogram_attributes)
    request_assignment_pressure_active_preceding.record(active_preceding_dispatches, histogram_attributes)
    request_assignment_pressure_arriving_work.record(arriving_preceding_work, histogram_attributes)
    request_assignment_pressure_returned_work.record(returned_work, histogram_attributes)
    if dispatch_opportunities > 0:
        request_assignment_pressure_lost_share.record(
            lost_opportunities / dispatch_opportunities,
            histogram_attributes,
        )
    request_assignment_pressure_samples.add(
        1,
        {
            **histogram_attributes,
            "horde.evidence": evidence,
        },
    )


def record_request_estimate_validation(
    *,
    estimator: str,
    gentype: str,
    phase: str,
    predicted_p50_seconds: float,
    predicted_p90_seconds: float,
    observed_seconds: float,
) -> None:
    """Record one paired shadow estimate and observed scheduling outcome.

    The point-accuracy tolerance is the larger of 60 seconds and 50 percent of
    the observed duration. The monitoring promotion gate additionally checks
    p90 absolute error and aggregate p90 coverage.

    Args:
        estimator: Bounded version label for the candidate estimator.
        gentype: Generation type, currently ``image`` or ``text``.
        phase: Predicted milestone, currently ``start`` or ``completion``.
        predicted_p50_seconds: Candidate median duration in seconds.
        predicted_p90_seconds: Candidate 90th-percentile duration in seconds.
        observed_seconds: Actual duration in seconds.

    Raises:
        ValueError: If a duration is negative or p90 is below p50.
    """

    durations = (predicted_p50_seconds, predicted_p90_seconds, observed_seconds)
    if any(duration < 0 for duration in durations):
        raise ValueError("Request estimate durations must be non-negative")
    if predicted_p90_seconds < predicted_p50_seconds:
        raise ValueError("The p90 request estimate must be greater than or equal to p50")

    absolute_error = abs(predicted_p50_seconds - observed_seconds)
    tolerance = max(
        REQUEST_ESTIMATE_MINIMUM_ABSOLUTE_TOLERANCE_SECONDS,
        observed_seconds * REQUEST_ESTIMATE_RELATIVE_TOLERANCE,
    )
    attributes = {
        "horde.estimator": estimator,
        "horde.gentype": gentype,
        "horde.phase": phase,
    }
    request_estimate_absolute_error.record(absolute_error, attributes)
    request_estimate_validations.add(
        1,
        {
            **attributes,
            "horde.result": "within_tolerance" if absolute_error <= tolerance else "outside_tolerance",
        },
    )
    request_estimate_quantile_coverage.add(
        1,
        {
            **attributes,
            "horde.quantile": "0.9",
            "horde.result": "covered" if observed_seconds <= predicted_p90_seconds else "missed",
        },
    )


def record_request_stall_validation(
    *,
    estimator: str,
    gentype: str,
    predicted_stall: bool,
    expired_without_start: bool,
) -> None:
    """Compare one shadow stall prediction with an unstarted expiry."""

    outcome = {
        (True, True): "true_positive",
        (True, False): "false_positive",
        (False, True): "false_negative",
        (False, False): "true_negative",
    }[(predicted_stall, expired_without_start)]
    request_stall_validations.add(
        1,
        {
            "horde.estimator": estimator,
            "horde.gentype": gentype,
            "horde.result": outcome,
        },
    )


# --- pop ---------------------------------------------------------------------
pop_duration = _seconds_histogram(
    "horde.pop.duration",
    "End-to-end duration of a job_pop request",
)
pop_query_duration = _seconds_histogram(
    "horde.pop.wp_query.duration",
    "Duration of get_sorted_wp_filtered_to_worker query",
)
pop_pre_eval_duration = _seconds_histogram(
    "horde.pop.pre_eval.duration",
    "Duration of pop validate + check_in + wp_query",
)
pop_validate_duration = _seconds_histogram(
    "horde.pop.validate.duration",
    "Duration of pop validate()",
)
pop_check_in_duration = _seconds_histogram(
    "horde.pop.check_in.duration",
    "Duration of pop worker.check_in()",
)
pop_eval_duration = _seconds_histogram(
    "horde.pop.eval_loop.duration",
    "Duration of pop candidate evaluation loop",
)
pop_start_gen_duration = _seconds_histogram(
    "horde.pop.start_generation.duration",
    "Duration of WP.start_generation dispatch on a successful pop",
)
pop_candidates = _count_histogram(
    "horde.pop.candidates_evaluated",
    "Number of WaitingPrompts evaluated per pop",
)
pop_returned_jobs = _count_histogram(
    "horde.pop.returned_jobs",
    "Jobs returned to the worker per pop (0=no-match)",
)
pop_claim_misses = logfire.metric_counter(
    "horde.pop.claim_misses",
    unit="1",
    description="Eligible WPs that a pop could not claim because another pop held or took them, or they stopped waiting",
)
pop_skipped = logfire.metric_counter(
    "horde.pop.skipped",
    unit="1",
    description="WPs skipped during pop, by reason",
)
pop_lease_capacity_limited = logfire.metric_counter(
    "horde.pop.lease_capacity_limited",
    unit="1",
    description=(
        "Text pops by a chat worker whose lease capacity is below its declared chat max_length, so it is offered a "
        "longer chat request only when no capable chat worker is online"
    ),
)

# --- submit ------------------------------------------------------------------
submit_duration = _seconds_histogram(
    "horde.submit.duration",
    "End-to-end duration of a job_submit request",
)
submit_get_progen_duration = _seconds_histogram(
    "horde.submit.get_progen.duration",
    "Duration of get_progen_by_id during submit validate",
)
submit_find_user_duration = _seconds_histogram(
    "horde.submit.find_user.duration",
    "Duration of find_user_by_api_key during submit validate",
)
submit_set_gen_duration = _seconds_histogram(
    "horde.submit.set_generation.duration",
    "Duration of procgen.set_generation",
)
submit_state_handling_duration = _seconds_histogram(
    "horde.submit.state_handling.duration",
    "Duration of the gentype-specific censorship/faulted handling preceding base set_generation",
)
submit_claim_duration = _seconds_histogram(
    "horde.submit.claim.duration",
    "Duration of the compare-and-set UPDATE claiming a procgen for this submission",
)
submit_gen_kudos_duration = _seconds_histogram(
    "horde.submit.get_gen_kudos.duration",
    "Duration of procgen.get_gen_kudos within set_generation",
)
submit_record_duration = _seconds_histogram(
    "horde.submit.record.duration",
    "Duration of procgen.record",
)
submit_statistics_duration = _seconds_histogram(
    "horde.submit.statistics.duration",
    "Duration of the submit statistics transaction after the submit commit (model performance, fulfilment and "
    "worker performance samples and the generation statistic)",
)
submit_wp_completion_duration = _seconds_histogram(
    "horde.submit.wp_completion.duration",
    "Duration of the wp completion check and upfront reservation release after the submit commit",
)
submit_worker_contrib_duration = _seconds_histogram(
    "horde.submit.worker_contribution.duration",
    "Duration of worker.record_contribution within procgen.record",
)
submit_wp_record_usage_duration = _seconds_histogram(
    "horde.submit.wp_record_usage.duration",
    "Duration of wp.record_usage within procgen.record",
)
submit_webhook_call_duration = _seconds_histogram(
    "horde.submit.webhook_call.duration",
    "Duration of procgen.send_webhook in submit",
)
submit_server_upload_duration = _seconds_histogram(
    "horde.submit.server_upload.duration",
    "Duration of server-side image uploads for base64 submissions",
)
submit_commit_duration = _seconds_histogram(
    "horde.submit.commit.duration",
    "Duration of db.session.commit() at end of procgen.set_generation",
)
submit_kudos = _kudos_histogram(
    "horde.submit.kudos",
    "Kudos awarded per job submission",
)
cancelled_unreserved_debit = _kudos_histogram(
    "horde.request.cancelled_unreserved_debit",
    "Kudos debited by a job that settled after its request's cancel released the upfront hold, split by gentype",
)
submit_outcomes = logfire.metric_counter(
    "horde.submit.outcomes",
    unit="1",
    description="/generate/submit outcomes",
)
chat_progress_outcomes = logfire.metric_counter(
    "horde.chat_progress.outcomes",
    unit="1",
    description="/generate/text/progress outcomes, one of horde.chat_progress.ProgressOutcome",
)
chat_worker_faults = logfire.metric_counter(
    "horde.chat.worker_faults",
    unit="1",
    description="Faulted chat submits, split by the fault_reason the worker sent (a known reason, unknown or none) and worker trust",
)
chat_worker_fault_exemptions = logfire.metric_counter(
    "horde.chat.worker_fault_exemptions",
    unit="1",
    description="Chat generations exempted from dropped-job accounting by a worker-reported reason, split by reason and worker trust",
)

# --- styles ------------------------------------------------------------------
style_applications = logfire.metric_counter(
    "horde.style.applications",
    unit="1",
    description=(
        "Generate requests that ran under a style, split by gentype, whether a collection supplied the style, "
        "the style's policy mode, whether it declares template fields, whether the surcharge applied, and dry run"
    ),
)
style_author_credits = logfire.metric_counter(
    "horde.style.author_credits",
    unit="kudos",
    description="Kudos credited to style authors from the surcharge their requesters paid, split by style type",
)
style_forgiven_surcharges = logfire.metric_counter(
    "horde.style.forgiven_surcharges",
    unit="kudos",
    description="Style surcharge the minimum-balance floor forgave, and so was not credited, split by style type",
)
text_context_fit = logfire.metric_counter(
    "horde.text.context_fit",
    unit="1",
    description="Text requests sized against their prompt, split by context_fit mode and outcome",
)
chat_max_length_lowered = logfire.metric_counter(
    "horde.chat.max_length_lowered",
    unit="1",
    description=(
        "Chat requests whose max_tokens was lowered to the largest max_length declared by the online chat workers "
        "serving the models, split by the requested length bucket, the declared length bucket and dry run"
    ),
)
chat_reasoning_effort_default = logfire.metric_counter(
    "horde.chat.reasoning_effort_default",
    unit="1",
    description=(
        "Chat job pops whose client did not send reasoning_effort, split by model and by whether the worker declares "
        "the feature and received medium (applied true) or reasons without a budget (applied false)"
    ),
)
chat_reasoning_marker = logfire.metric_counter(
    "horde.chat.reasoning_marker",
    unit="1",
    description=(
        "Stored chat replies with a sign of koboldcpp's reasoning budget, split by model and by where it appears, "
        "one of horde.classes.kobold.chat_request.ReasoningMarkerPlace"
    ),
)

# --- API refusals -------------------------------------------------------------
api_rejections = logfire.metric_counter(
    "horde.api.rejections",
    unit="1",
    description="Client errors the API returned, split by return code, HTTP status, route and method",
)

# --- worker list ----------------------------------------------------------------
# The full list reads a cached snapshot of the active workers. The paged list and the owner's list read worker IDs
# from worker_list_entries and the rows from the row store. The read and row counts of each endpoint show how many
# requests read each list.
worker_list_reads = logfire.metric_counter(
    "horde.workers.list.reads",
    unit="1",
    description=(
        "Worker list reads, split by endpoint (full, page or mine), view (public, moderator or owner), sort, the filters "
        "in use, and whether the read continued a walk from a cursor"
    ),
)
worker_list_rows = _count_histogram(
    "horde.workers.list.rows",
    "Workers returned by one worker list read, split by endpoint",
)
worker_list_snapshot_misses = logfire.metric_counter(
    "horde.workers.list.snapshot_misses",
    unit="1",
    description=(
        "Full worker list reads that rebuilt the list from the database because the cached snapshot was missing, split by view. "
        "A steady rate means the snapshot job on the quorum node has stopped"
    ),
)


class WorkerListUnavailableReason(enum.StrEnum):
    """Why a page of a paged worker list was refused with 503, as the ``horde.workers.list.reason`` attribute."""

    REDIS_NOT_CONNECTED = "redis_not_connected"
    """Redis is not connected, so neither the active worker IDs nor the rows can be read."""

    ACTIVE_WORKER_IDS_UNREADABLE = "active_worker_ids_unreadable"
    """Reading the active worker IDs for the ``online`` filter failed."""

    ROWS_UNREADABLE = "rows_unreadable"
    """Reading the page's rows from the row store failed."""

    TOO_MANY_ROWS_MISSING = "too_many_rows_missing"
    """The row store lacks too many of the page's rows, according to ``page_is_missing_too_many_rows``."""


worker_list_unavailable = logfire.metric_counter(
    "horde.workers.list.unavailable",
    unit="1",
    description=(
        "Paged worker list requests refused with 503 WorkerListUnavailable, split by endpoint (page or mine) and reason. "
        "A burst of too_many_rows_missing follows a loss of the row store and lasts while the rows are rebuilt"
    ),
)

# --- /generate/check & /generate/status --------------------------------------
check_duration = _seconds_histogram(
    "horde.generate.check.duration",
    "Duration of a /generate/check handler execution. A poll answered from the response cache is not recorded",
)
status_duration = _seconds_histogram(
    "horde.generate.status.duration",
    "End-to-end duration of a /generate/status fetch",
)
check_outcomes = logfire.metric_counter(
    "horde.generate.check.outcomes",
    unit="1",
    description="/generate/check handler executions by outcome. A poll served from the response cache is not counted",
)
check_cache_hits = logfire.metric_counter(
    "horde.generate.check.cache_hits",
    unit="1",
    description="/generate/check polls served from the response cache, without a handler execution",
)

# --- webhooks ----------------------------------------------------------------
webhook_duration = _seconds_histogram(
    "horde.webhook.attempt.duration",
    "Duration of a single webhook POST attempt",
)
webhook_queue_wait = _seconds_histogram(
    "horde.webhook.queue_wait.duration",
    "Time a webhook delivery waited in the queue before a sender took it",
)
webhook_outcomes = logfire.metric_counter(
    "horde.webhook.outcomes",
    unit="1",
    description="Terminal webhook outcomes",
)

# --- background jobs / countermeasures / db ----------------------------------
job_duration = _seconds_histogram(
    "horde.job.duration",
    "Duration of a PrimaryTimedFunction invocation",
)
job_failures = logfire.metric_counter(
    "horde.job.failures",
    unit="1",
    description="PrimaryTimedFunction invocations that raised",
)
model_reference_snapshot_age_seconds = logfire.metric_gauge(
    "horde.model_reference.snapshot_age",
    unit="s",
    description="Seconds since the fleet image-reference snapshot this process serves was published",
)
model_reference_snapshot_degraded = logfire.metric_gauge(
    "horde.model_reference.snapshot_degraded",
    unit="1",
    description="1 while the served image-reference snapshot was built from fallback sources instead of the PRIMARY",
)
ip_check_duration = _seconds_histogram(
    "horde.countermeasures.ip_check.duration",
    "Duration of is_ip_safe external check",
)
db_pool_timeout = logfire.metric_counter(
    "horde.db.pool.timeout",
    unit="1",
    description="SQLAlchemy QueuePool TimeoutError occurrences",
)
kudos_applier_lag_seconds = logfire.metric_gauge(
    "horde.kudos.applier_lag",
    unit="s",
    description="Seconds between now and the kudos ledger applier's last fold",
)
kudos_applier_observation_timestamp = logfire.metric_gauge(
    "horde.kudos.applier.observation_timestamp",
    unit="s",
    description="Unix timestamp of the newest quorum-owned kudos health observation",
)
kudos_oldest_pending_seconds = logfire.metric_gauge(
    "horde.kudos.oldest_pending",
    unit="s",
    description="Age of the oldest drainable unapplied kudos posting",
)
kudos_pending_rows = logfire.metric_gauge(
    "horde.kudos.pending_rows",
    unit="{posting}",
    description="Number of unapplied kudos postings",
)
kudos_pending_rows_by_type = logfire.metric_gauge(
    "horde.kudos.pending_rows_by_type",
    unit="{posting}",
    description="Number of drainable unapplied kudos postings, by row_type (currency/stat)",
)
kudos_oldest_pending_seconds_by_type = logfire.metric_gauge(
    "horde.kudos.oldest_pending_by_type",
    unit="s",
    description="Age of the oldest drainable unapplied kudos posting, by row_type (currency/stat)",
)
kudos_quarantined_rows = logfire.metric_gauge(
    "horde.kudos.quarantined_rows",
    unit="{posting}",
    description="Total statistics events retained in quarantine as permanent evidence",
)
kudos_newest_quarantine_seconds = logfire.metric_gauge(
    "horde.kudos.newest_quarantine_age",
    unit="s",
    description="Age of the newest retained quarantine event, or zero when quarantine is empty",
)
kudos_active_reservations = logfire.metric_gauge(
    "horde.kudos.active_reservations",
    unit="{reservation}",
    description="Number of active kudos holds",
)
kudos_oldest_reservation_seconds = logfire.metric_gauge(
    "horde.kudos.oldest_reservation",
    unit="s",
    description="Age of the oldest active kudos hold",
)
kudos_applier_folded = logfire.metric_counter(
    "horde.kudos.applier.folded",
    unit="1",
    description="Ledger rows folded by the applier, by row_type (currency/stat)",
)
kudos_applier_quarantined = logfire.metric_counter(
    "horde.kudos.applier.quarantined",
    unit="1",
    description="Invalid statistics events durably quarantined by the applier",
)
# A one-time zero add does not materialize the series downstream: intervals
# with no recordings export nothing, so the applier tick re-adds zero every
# cycle (horde.database.threads) to keep the series warm and make the first
# quarantine visible to increase()-based queries.
kudos_applier_quarantined.add(0)
kudos_applier_quarantined_by_reason = logfire.metric_counter(
    "horde.kudos.applier.quarantined_by_reason",
    unit="1",
    description="Invalid statistics events durably quarantined by the applier, by reason",
)
kudos_applier_cycles = logfire.metric_counter(
    "horde.kudos.applier.cycles",
    unit="1",
    description="Applier fold cycles run",
)
kudos_applier_phase_duration = _seconds_histogram(
    "horde.kudos.applier.phase.duration",
    "Duration of one applier cycle phase, by horde.kudos.phase",
)
kudos_applier_saturation = logfire.metric_counter(
    "horde.kudos.applier.saturation",
    unit="1",
    description="Applier ticks that exhausted the catch-up cycle bound with a full final batch",
)
kudos_applier_batch_size = logfire.metric_gauge(
    "horde.kudos.applier.batch_size",
    unit="{posting}",
    description="Configured maximum currency rows and stat rows claimed per applier cycle",
)
kudos_applier_max_catchup_cycles = logfire.metric_gauge(
    "horde.kudos.applier.max_catchup_cycles",
    unit="{cycle}",
    description="Configured maximum applier cycles run in one outer tick",
)
kudos_applier_cycles_per_tick = logfire.metric_histogram(
    "horde.kudos.applier.cycles_per_tick",
    unit="{cycle}",
    description="Applier cycles used by a completed outer tick",
)
kudos_floor_adjustments = logfire.metric_counter(
    "horde.kudos.floor_adjustments",
    unit="1",
    description="Floor-adjustment postings the applier emitted (currency minted by the balance floor)",
)
kudos_floor_adjustments_created = logfire.metric_counter(
    "horde.kudos.floor_adjustments.kudos",
    unit="kudos",
    description="Total kudos created by floor adjustments",
)
kudos_retention_steps = logfire.metric_counter(
    "horde.kudos.retention.steps",
    unit="1",
    description=("Kudos retention ticks, by horde.kudos.dataset, horde.kudos.retention.step and horde.kudos.retention.outcome"),
)
kudos_retention_oldest_eligible_age = logfire.metric_gauge(
    "horde.kudos.retention.oldest_eligible_age",
    unit="s",
    description="How long the oldest event partition still online has been past its window, by horde.kudos.dataset",
)
kudos_retention_blocked_units = logfire.metric_gauge(
    "horde.kudos.retention.blocked_units",
    unit="{unit}",
    description="Kudos retention units blocked until an operator resets them, by horde.kudos.block_reason",
)
kudos_retention_partition_coverage = logfire.metric_gauge(
    "horde.kudos.retention.partition_coverage",
    unit="1",
    description="1 when each kudos event table has a partition for now and for now plus one partition width, else 0",
)
kudos_retention_held_partitions = logfire.metric_gauge(
    "horde.kudos.retention.held_partitions",
    unit="{partition}",
    description="Drop-ready kudos event partitions kept attached because KUDOS_RETENTION_HOLD_DROPS is set",
)
kudos_retention_pending_units = logfire.metric_gauge(
    "horde.kudos.retention.pending_units",
    unit="{unit}",
    description="Kudos retention units neither dropped nor blocked, by horde.kudos.dataset. High for a whole catch-up",
)
kudos_retention_restored_partitions = logfire.metric_gauge(
    "horde.kudos.retention.restored_partitions",
    unit="{partition}",
    description="Attached kudos event partitions whose catalog units are dropped. Their dataset does not make a retention transition",
)
kudos_retention_dump_failures = logfire.metric_counter(
    "horde.kudos.retention.dump_failures",
    unit="{failure}",
    description="Failed kudos statistics dump attempts, by horde.kudos.dataset",
)
kudos_archive_tier_bytes = logfire.metric_gauge(
    "horde.kudos.archive.tier_bytes",
    unit="By",
    description="Stored bytes of kudos archive objects, by horde.kudos.archive.tier",
)
kudos_archive_budget_bytes = logfire.metric_gauge(
    "horde.kudos.archive.budget_bytes",
    unit="By",
    description="The configured kudos archive byte budget, by horde.kudos.archive.tier, for each tier that has one",
)
kudos_archive_listing_age = logfire.metric_gauge(
    "horde.kudos.archive.listing_age",
    unit="s",
    description="Seconds since the last successful kudos archive listing, which the tier bytes come from",
)
kudos_archive_operation_duration = _seconds_histogram(
    "horde.kudos.archive.operation.duration",
    "Duration of a KudosArchive operation, by horde.kudos.archive.operation and horde.kudos.archive.failed",
)
kudos_reservations_rejected = logfire.metric_counter(
    "horde.kudos.reservations.rejected",
    unit="1",
    description="reserve_kudos admission denials (insufficient available balance)",
)
kudos_transfers_idempotent_replays = logfire.metric_counter(
    "horde.kudos.transfers.idempotent_replays",
    unit="1",
    description="transfer_kudos calls short-circuited as an idempotent replay",
)
kudos_transfers_completed = logfire.metric_counter(
    "horde.kudos.transfers",
    unit="1",
    description=(
        "Completed kudos transfers, by horde.transfer_type (gifted, donated) and horde.link_status (unlinked, linked, "
        "exempt). An idempotent replay is not counted again"
    ),
)
kudos_transfers_kudos = logfire.metric_counter(
    "horde.kudos.transfers.kudos",
    unit="kudos",
    description="Kudos moved by completed transfers, by horde.transfer_type and horde.link_status",
)
moderation_evidence_captured = logfire.metric_counter(
    "horde.moderation.evidence.captured",
    unit="1",
    description="Prompt moderation events recorded, by horde.reason and horde.text_state",
)
moderation_evidence_write_failures = logfire.metric_counter(
    "horde.moderation.evidence.write_failures",
    unit="1",
    description="Prompt moderation evidence writes the database refused",
)
moderation_evidence_pending_rows = logfire.metric_gauge(
    "horde.moderation.evidence.pending_rows",
    unit="{event}",
    description="Prompt moderation events whose text awaits upload to object storage",
)
moderation_evidence_oldest_pending_seconds = logfire.metric_gauge(
    "horde.moderation.evidence.oldest_pending_seconds",
    unit="s",
    description="Age of the oldest prompt moderation event whose text awaits upload, or zero when none does",
)
moderation_evidence_uploads = logfire.metric_counter(
    "horde.moderation.evidence.uploads",
    unit="1",
    description="Prompt moderation event texts moved to object storage",
)
moderation_evidence_upload_failures = logfire.metric_counter(
    "horde.moderation.evidence.upload_failures",
    unit="1",
    description="Prompt moderation event text uploads the object store refused or could not take",
)
moderation_rejections_per_minute = logfire.metric_gauge(
    "horde.moderation.rejections_per_minute",
    unit="{event}/min",
    description="Prompt rejection events per minute over the trailing five minutes",
)
moderation_rejecting_subjects = logfire.metric_gauge(
    "horde.moderation.rejecting_subjects",
    unit="{subject}",
    description="Distinct IP subject pseudonyms among prompt rejections over the trailing five minutes",
)
moderation_observation_timestamp = logfire.metric_gauge(
    "horde.moderation.observation_timestamp",
    unit="s",
    description="Unix time of the quorum node's latest moderation detection sample; recording rules select the live process by it",
)
moderation_countermeasures = logfire.metric_counter(
    "horde.moderation.countermeasures",
    unit="1",
    description="IP subjects first timed out for model rejections within the hour, by horde.action (always timeout)",
)
moderation_retention_rows = logfire.metric_counter(
    "horde.moderation.retention.rows",
    unit="1",
    description=(
        "Rows the moderation retention pass changed or deleted, by horde.step (anonymized, text_redacted, "
        "ipaddr_redacted, problem_jobs_deleted, problem_job_ipaddr_redacted)"
    ),
)
moderation_retention_cycles = logfire.metric_counter(
    "horde.moderation.retention.cycles",
    unit="1",
    description="Moderation retention passes run",
)
moderation_retention_saturation = logfire.metric_counter(
    "horde.moderation.retention.saturation",
    unit="1",
    description="Moderation retention ticks that used every catch-up cycle with a full final batch",
)

# --- shared key access control -----------------------------------------------
sharedkey_refusals = logfire.metric_counter(
    "horde.sharedkey.refusals",
    unit="1",
    description="Generation requests refused by a shared key's policy, by horde.rc",
)
sharedkey_status_changes = logfire.metric_counter(
    "horde.sharedkey.status_changes",
    unit="1",
    description="Shared key suspensions and reinstatements, by horde.actor (owner, moderator) and horde.status",
)
sharedkey_filtered_prompts = logfire.metric_counter(
    "horde.sharedkey.filtered_prompts",
    unit="1",
    description="Generation requests through a shared key that the prompt filter refused",
)

# --- linked accounts -----------------------------------------------------------
account_links_decisions = logfire.metric_counter(
    "horde.account_links.decisions",
    unit="1",
    description=(
        "Decisions of the linked-account policies, by horde.policy (pseudonymous_registration, oauth_registration, "
        "kudos_transfer, style_surcharge) and horde.outcome (allowed, refused, flagged, advisory, verified)"
    ),
)
account_links_shared_network_generations = logfire.metric_counter(
    "horde.account_links.shared_network_generations",
    unit="1",
    description=(
        "Completed generations where the requester and the worker were on the same network and are different "
        "accounts, by horde.requester (registered, anonymous)"
    ),
)
account_links_shared_network_generation_kudos = logfire.metric_counter(
    "horde.account_links.shared_network_generations.kudos",
    unit="kudos",
    description="Kudos of the generations counted in horde.account_links.shared_network_generations, by horde.requester",
)
account_links_purged = logfire.metric_counter(
    "horde.account_links.purged",
    unit="1",
    description="Account and network pseudonym pairs deleted after the retention window",
)
recaptcha_verifications = logfire.metric_counter(
    "horde.recaptcha.verifications",
    unit="1",
    description=(
        "Registration form submissions by reCAPTCHA result, as horde.outcome (passed, low_score, wrong_action, "
        "missing_token, failed, unavailable, disabled). A disabled count means that RECAPTCHA_SECRET_KEY is not set"
    ),
)
recaptcha_scores = _recaptcha_score_histogram(
    "horde.recaptcha.score",
    "reCAPTCHA v3 scores of registration form submissions, from 0 (likely automated) to 1 (likely a person)",
)
