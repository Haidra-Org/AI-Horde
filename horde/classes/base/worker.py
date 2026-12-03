# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NamedTuple, Self

import logfire
from horde_sdk.generation_parameters.text.chat_policy import ChatLimitField
from sqlalchemy import JSON, ScalarSelect, column, func, select, type_coerce
from sqlalchemy.dialects.postgresql import UUID, aggregate_order_by, array_agg
from sqlalchemy.orm import InstrumentedAttribute, Mapped, query_expression, relationship

from horde import vars as hv
from horde.classes.base import settings
from horde.classes.base.kudos import KudosStatEvent, emit_kudos_stat_event, kudos_event
from horde.classes.base.sql_constructs import UtcNow
from horde.database.kudos_legacy_projection import (
    project_worker_contribution,
    project_worker_fulfilment,
    project_worker_kudos,
)
from horde.discord import send_pause_notification
from horde.enums import KudosAggregate, KudosEntryType, KudosStatRecord, KudosUnit
from horde.flask import SQLITE_MODE, db
from horde.horde_redis import horde_redis as hr
from horde.logger import logger
from horde.suspicions import SUSPICION_LOGS, Suspicions
from horde.utils import get_db_uuid, get_message_expiry_date, is_profane, sanitize_string
from horde.worker_rows import mark_worker_rows_dirty, remove_worker_rows

if TYPE_CHECKING:
    from horde.classes.base.user import User
    from horde.classes.base.waiting_prompt import RequestEligibilityInputs, WaitingPrompt

uuid_column_type = lambda: UUID(as_uuid=True) if not SQLITE_MODE else db.String(36)  # FIXME # noqa E731

# The throughput a worker is credited with before it has recorded any performance
# sample, expressed in "things" (megapixelsteps for image, tokens for text) per second.
# It is scaled into the raw units the speed column stores by the worker type's divisor.
# Kept as a named baseline so a fresh worker's speed reproduces the historical
# substitution the old speed expression applied whenever the sample average was NULL.
SPEED_BASELINE_THINGS_PER_SEC = 1

MAX_WORKER_NAME_CHARACTERS: int = 100
"""The longest worker name the workers table stores; ``check_for_bad_actor`` cuts longer names to it.

The suspicion history copies the worker's name, so its column has the same length and a copy never exceeds it.
"""

BLACKLIST_WORD_STORED_CHARACTERS: int = 15
"""How many leading characters of a blacklisted word the worker_blacklists table stores.

``set_blacklist`` cuts a declared word to this length before storing it and before comparing it with the stored rows,
so a longer word does not read as changed on every check-in.
"""

WORKER_ONLINE_SECONDS: int = 300
"""How recently a worker must have checked in to count as online rather than stale.

``WorkerTemplate.is_stale`` and the moderator overview's online filter both read it, so the two agree.
"""


class WorkerStats(db.Model):
    __tablename__ = "worker_stats"
    __table_args__ = (db.UniqueConstraint("worker_id", "action", name="uq_worker_stats_worker_action"),)
    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(
        uuid_column_type(),
        db.ForeignKey("workers.id", ondelete="CASCADE"),
        nullable=False,
    )
    worker = db.relationship("Worker", back_populates="stats")
    action = db.Column(db.String(20), nullable=False, index=True)
    value = db.Column(db.BigInteger, default=0, nullable=False)


class WorkerPerformance(db.Model):
    __tablename__ = "worker_performances"
    id = db.Column(db.Integer, primary_key=True)
    # Indexed because the speed refresh partitions and aggregates this table by
    # ``worker_id`` (see ``horde.database.threads.refresh_worker_speeds``). PostgreSQL
    # does not index foreign key columns automatically, so without this the per-worker
    # prune and average degrade into repeated scans of the full sample table.
    worker_id = db.Column(
        uuid_column_type(),
        db.ForeignKey("workers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    worker = db.relationship("Worker", back_populates="performance")
    performance = db.Column(db.Float, primary_key=False)
    created = db.Column(
        db.DateTime,
        default=datetime.utcnow,
    )  # TODO maybe index here, but I'm not sure how big this table is


class WorkerBlackList(db.Model):
    __tablename__ = "worker_blacklists"
    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(
        uuid_column_type(),
        db.ForeignKey("workers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    worker = db.relationship("Worker", back_populates="blacklist")
    word = db.Column(db.String(20), primary_key=False)


class WorkerSuspicions(db.Model):
    __tablename__ = "worker_suspicions"
    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(
        uuid_column_type(),
        db.ForeignKey("workers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    worker = db.relationship("Worker", back_populates="suspicions")
    suspicion_id = db.Column(db.Integer, primary_key=False)


class WorkerSuspicionEvent(db.Model):
    """Represent the retained moderation record of one worker suspicion report.

    ``WorkerSuspicions`` is the worker's resettable current score and cascades
    away with the worker. This table has no foreign keys so the history remains
    available after a moderator reset or worker deletion.
    """

    __tablename__ = "worker_suspicion_events"
    __table_args__ = (
        db.Index("ix_worker_suspicion_events_created", "created"),
        db.Index("ix_worker_suspicion_events_worker_id", "worker_id", "id"),
        db.Index("ix_worker_suspicion_events_user_id", "user_id", "id"),
    )

    id: Mapped[int] = db.Column(db.BigInteger().with_variant(db.Integer, "sqlite"), primary_key=True)
    """The record identifier, also the history's descending cursor."""
    created: Mapped[datetime] = db.Column(db.DateTime, default=datetime.utcnow, server_default=UtcNow(), nullable=False)
    """The naive UTC time the suspicion was reported; the retention window counts from it."""
    worker_id: Mapped[uuid.UUID | str] = db.Column(uuid_column_type(), nullable=False)
    """The worker the suspicion was raised against; not a foreign key, so the record outlives the worker."""
    worker_name: Mapped[str] = db.Column(db.String(MAX_WORKER_NAME_CHARACTERS), nullable=False)
    """The worker's name when the suspicion was reported, cut to ``MAX_WORKER_NAME_CHARACTERS``."""
    user_id: Mapped[int] = db.Column(db.Integer, nullable=False)
    """The account that owned the worker when the suspicion was reported."""
    suspicion_id: Mapped[int] = db.Column(db.Integer, nullable=False)
    """The kind of suspicion, a ``Suspicions`` value."""
    detail: Mapped[str] = db.Column(db.Text, nullable=False)
    """The suspicion's diagnostic text, the kind's log template filled for this report."""


class WorkerModel(db.Model):
    __tablename__ = "worker_models"
    # wp_has_valid_workers probes this table per worker through an EXISTS
    # subquery; the composite index makes the probe index-only and keeps the
    # planner's cost estimate below the JIT threshold.
    __table_args__ = (db.Index("ix_worker_models_worker_id_model", "worker_id", "model"),)
    id = db.Column(db.Integer, primary_key=True)
    worker_id = db.Column(
        uuid_column_type(),
        db.ForeignKey("workers.id", ondelete="CASCADE"),
        nullable=False,
    )
    worker = db.relationship("Worker", back_populates="models")
    model = db.Column(db.String(255))  # TODO model should be a foreign key to a model table


LOWER_WORKER_NAME_CHARACTERS: int = 2 * MAX_WORKER_NAME_CHARACTERS
"""The longest lower-cased worker name ``worker_list_entries`` stores.

``str.lower()`` maps one character, U+0130, to two, so a lower-cased name can be up to twice as long as the name.
"""


class WorkerListEntry(db.Model):
    """Represents the columns of one registered worker that order and filter the paged worker list.

    The refresh job on the quorum node copies them from ``workers`` about once a minute and writes only the entries
    that changed (see ``horde.database.functions.sync_worker_list_entries``). Every check-in updates the counters on
    ``workers``, and an index on those columns there would turn each of those updates into a non-HOT update that
    rewrites every index of the row. The indexes live on this table instead.
    """

    __tablename__ = "worker_list_entries"
    __table_args__ = (
        # Each sort index ends with worker_id, the tie-breaker of every order. A page in that order is then a range
        # scan of the index that starts at the cursor and stops after the limit, whatever the number of workers.
        # Pages in uptime order: ORDER BY uptime DESC, worker_id.
        db.Index("ix_worker_list_entries_uptime", column("uptime").desc(), "worker_id"),
        # Pages in fulfilled requests order: ORDER BY fulfilments DESC, worker_id.
        db.Index("ix_worker_list_entries_fulfilments", column("fulfilments").desc(), "worker_id"),
        # Pages in kudos order: ORDER BY kudos DESC, worker_id.
        db.Index("ix_worker_list_entries_kudos", column("kudos").desc(), "worker_id"),
        # Pages in name order: ORDER BY lower_name, worker_id.
        db.Index("ix_worker_list_entries_lower_name", "lower_name", "worker_id"),
        # The owner filter and an owner's list of their own workers: WHERE user_id = :account.
        db.Index("ix_worker_list_entries_user_id", "user_id"),
        # The team filter: WHERE team_id = :team.
        db.Index("ix_worker_list_entries_team_id", "team_id"),
    )

    worker_id: Mapped[uuid.UUID | str] = db.Column(
        uuid_column_type(),
        db.ForeignKey("workers.id", ondelete="CASCADE"),
        primary_key=True,
    )
    """The worker's ID. Deleting the worker deletes its entry."""
    worker_type: Mapped[str] = db.Column(db.String(30), nullable=False)
    """The worker's polymorphic identity, the value of ``workers.worker_type``."""
    user_id: Mapped[int | None] = db.Column(db.Integer)
    """The owner's account ID.

    It is not a foreign key, so deleting an account is not blocked by this copy. The worker's own foreign key deletes
    the worker, and with it the entry.
    """
    team_id: Mapped[uuid.UUID | str | None] = db.Column(uuid_column_type())
    """The team's ID, or None for a worker without a team.

    It is not a foreign key, so deleting a team is not blocked by this copy. The next refresh clears it.
    """
    lower_name: Mapped[str] = db.Column(db.String(LOWER_WORKER_NAME_CHARACTERS), nullable=False)
    """The worker's name lower-cased with ``str.lower()``.

    The page query lower-cases its search text with the same function, so a name search matches the same names on
    every database. A database ``lower()`` depends on the dialect and its locale.
    """
    uptime: Mapped[int] = db.Column(db.BigInteger, nullable=False)
    """The value of ``workers.uptime``."""
    fulfilments: Mapped[int] = db.Column(db.Integer, nullable=False)
    """The value of ``workers.fulfilments``."""
    kudos: Mapped[int] = db.Column(db.BigInteger, nullable=False)
    """The value of ``workers.kudos``."""


@dataclass(frozen=True)
class WorkerEligibilityInputs:
    """Represents the worker-side facts the eligibility rules read beyond the worker's columns.

    ``Worker.read_eligibility_inputs`` reads them from the worker's relationships and caches, and a pop builds them from
    the stored declaration selected with its worker row (see ``StoredWorkerDeclaration``). A pop reads them once
    and judges every candidate request with them, as they do not change during the pop. The availability query
    selects the first four as aggregates in the same statement as the worker, so evaluating many workers does not
    hydrate their collections. That query leaves the other fields at their defaults.
    """

    model_names: tuple[str, ...]
    """The models the worker advertises."""
    softprompt_names: tuple[str, ...]
    """The softprompts a text worker holds; empty for image workers."""
    blacklist_words: tuple[str, ...] | None
    """The worker's blacklisted words, or None when they were not read with the other inputs.

    When None, the blacklist rule reads the worker's ``blacklist`` relationship, which loads once per session. A pop
    leaves the words unread, so a pop that finds no candidate does not read them, and a pop whose check-in compared
    the blacklist reuses the rows loaded by the check-in.
    """
    owner_trusted: bool
    """Whether the worker's owner is trusted."""
    maintenance_user_ids: frozenset[int] = frozenset()
    """The users besides the owner whose requests the worker accepts while in maintenance.

    A pop sets these to its priority users, the same users that the priority pass of the pop query admits. When the
    set is empty, a worker in maintenance accepts only its owner's requests.
    """
    bridge_capabilities: frozenset[str] | None = field(default=None, compare=False)
    """The capabilities of the worker's bridge, or None when they were not read with the other inputs.

    When None, the checks read the capabilities from the worker's bridge agent. The field is left out of equality
    because it is derived from the bridge agent.
    """
    model_baselines: Mapping[str, str] = field(default_factory=dict, compare=False)
    """The baseline of each model in ``model_names``, read from the model reference, and empty for text workers.

    A check looks up a model that is missing from the mapping in the model reference, so an empty mapping gives the
    same results. The field is left out of equality because it is derived from ``model_names``.
    """
    supporter_ids: frozenset[int] | None = field(default=None, compare=False)
    """The supporter membership read once by a pop of a worker that requires upfront kudos, or None.

    The upfront kudos rule and the pop's SQL prefilter read the same snapshot, so both use the same membership even
    when the supporter caches are refreshed during the pop. The change applies from the next pop. When None, the rule reads the
    supporter caches for each request. The field is left out of equality because it is read from the caches.
    """


@dataclass
class StoredWorkerDeclaration:
    """Represents the models and softprompts stored for a worker, as a pop holds them.

    A pop selects them with its worker row and passes them to the check-in and then to the eligibility snapshot,
    so a steady pop compares and judges its declaration without reading the Redis caches of these lists. On a host
    where the local Redis does not hold a worker's cache, each cache read is a round trip to the shared Redis.
    The check-in replaces a list it rewrites, so after the check-in the object holds the stored declaration.
    """

    models: tuple[str, ...]
    """The models stored for the worker, in the order they were stored."""
    softprompts: tuple[str, ...]
    """The softprompts stored for a text worker, in the order they were stored. Empty for image workers."""


class EligibilitySkipReason(StrEnum):
    """Represents why a worker was refused a request.

    The values are the keys of the ``skipped`` counts in a pop response and the reasons recorded by the availability
    query, so they are part of the API.
    """

    NSFW = "nsfw"
    """The request is NSFW and the worker does not accept NSFW requests."""
    UNTRUSTED = "untrusted"
    """The request needs a trusted worker, or an untrusted worker would get an untrusted user's request from an unsafe
    IP address."""
    SECRET = "secret"
    """The request tricked this worker before. The pop does not report this reason."""
    BLACKLIST = "blacklist"
    """The prompt contains a word on the worker's blacklist."""
    WORKER_ID = "worker_id"
    """The request's worker list excludes the worker."""
    MODELS = "models"
    """The worker does not serve a model accepted by the request. A text request without a model accepts only workers
    whose models are all commodity models (ADR 0046)."""
    MAX_PIXELS = "max_pixels"
    """The image is larger than the worker's pixel limit."""
    PERFORMANCE = "performance"
    """The worker is slower than the request allows."""
    IMG2IMG = "img2img"
    """The request has a source image and the worker does not take one."""
    PAINTING = "painting"
    """The request is an inpainting or outpainting job and the worker does not take one."""
    BRIDGE_VERSION = "bridge_version"
    """The worker's bridge release does not support a feature of the request."""
    CONTROLNET = "controlnet"
    """The request uses a ControlNet feature the worker opted out of."""
    LORA = "lora"
    """The request uses LoRAs and the worker opted out of them."""
    UNSAFE_IP = "unsafe_ip"
    """The request comes from an unsafe IP address and the worker does not accept those."""
    STEP_COUNT = "step_count"
    """The request needs more sampler work than the worker's step limit allows."""
    POST_PROCESSING = "post-processing"
    """The request uses post-processing and the worker opted out of it."""
    KUDOS = "kudos"
    """The worker requires upfront kudos and the requesting user does not have enough."""
    PROMPT_JOBS = "prompt_jobs"
    """The request is a text prompt job and the worker does not accept those."""
    CHAT_JOBS = "chat_jobs"
    """The request is a chat job and the worker does not serve its model with chat."""
    CHAT_FEATURES = "chat_features"
    """The chat request needs a capability or guarantee the worker does not declare."""
    TOOLS_MAX_TEMPERATURE = ChatLimitField.TOOLS_MAX_TEMPERATURE.value
    """The chat request forwards tools at a temperature the worker's backend would lower."""
    MAX_CONTEXT_LENGTH = "max_context_length"
    """The request's context is longer than the worker's limit."""
    MAX_LENGTH = "max_length"
    """The request asks for more tokens than the worker's limit."""
    LEASE_SPEED = "lease_speed"
    """The worker cannot finish the chat job inside the base lease while a faster worker is online."""
    MATCHING_SOFTPROMPT = "matching_softprompt"
    """The worker does not hold the softprompt the request needs."""


class EligibilityVerdict(NamedTuple):
    """Represents the outcome of judging a worker against a request.

    It indexes and unpacks as ``(eligible, skip_reason)``.
    """

    eligible: bool
    """Whether the worker can serve the request."""
    skip_reason: EligibilitySkipReason | None
    """Why the worker was refused, or None when it is eligible or the refusal is not reported."""

    @classmethod
    def accepted(cls) -> Self:
        """Create the verdict of an eligible worker.

        Returns:
            The eligible verdict.
        """
        return cls(eligible=True, skip_reason=None)

    @classmethod
    def refused(cls, skip_reason: EligibilitySkipReason | None) -> Self:
        """Create the verdict of a refused worker.

        Args:
            skip_reason: Why the worker was refused, or None for a refusal that is not reported.

        Returns:
            The refused verdict.
        """
        return cls(eligible=False, skip_reason=skip_reason)


def _contains_blacklisted_word(prompt: str, blacklist_words: Collection[str]) -> bool:
    """Return whether a prompt contains any of a worker's blacklisted words, ignoring case.

    Args:
        prompt: The request's prompt.
        blacklist_words: The worker's blacklisted words.

    Returns:
        True when a blacklisted word appears in the prompt.
    """
    prompt_lower = prompt.lower()
    return any(word.lower() in prompt_lower for word in blacklist_words)


class WorkerMessage(db.Model):
    __tablename__ = "worker_messages"
    id = db.Column(uuid_column_type(), primary_key=True, default=get_db_uuid)
    worker_id = db.Column(
        uuid_column_type(),
        db.ForeignKey("workers.id", ondelete="CASCADE"),
        nullable=True,
    )
    worker = db.relationship("Worker", back_populates="messages")
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"))
    user = db.relationship("User", back_populates="worker_messages")
    message = db.Column(db.Text)
    origin = db.Column(db.String(255))
    expiry = db.Column(db.DateTime, default=get_message_expiry_date, index=True)
    created = db.Column(db.DateTime, default=datetime.utcnow())


class WorkerTemplate(db.Model):
    __tablename__ = "workers"
    __mapper_args__ = {
        "polymorphic_identity": "worker_template",
        "polymorphic_on": "worker_type",
    }
    suspicion_threshold = 5
    # Every how many seconds does this worker get a kudos reward
    uptime_reward_threshold = 600
    default_maintenance_msg = "This worker has been put into maintenance mode by its owner"

    id = db.Column(uuid_column_type(), primary_key=True, default=get_db_uuid)
    worker_type = db.Column(db.String(30), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), index=True)
    """Indexed because looking up a user's workers, to list or count them, filters by this column."""
    user: Mapped[User] = relationship("User", back_populates="workers")
    name = db.Column(db.String(MAX_WORKER_NAME_CHARACTERS), unique=True, nullable=False, index=True)
    info = db.Column(db.String(1000))
    ipaddr = db.Column(db.String(39))
    created = db.Column(db.DateTime, default=datetime.utcnow)

    last_check_in = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    last_aborted_job = db.Column(db.DateTime, default=datetime.utcnow)

    kudos = db.Column(db.BigInteger, default=0, nullable=False)
    contributions = db.Column(db.BigInteger, default=0, nullable=False)
    fulfilments = db.Column(db.Integer, default=0, nullable=False)
    aborted_jobs = db.Column(db.Integer, default=0, nullable=False)
    uncompleted_jobs = db.Column(db.Integer, default=0, nullable=False)
    nonconformant_replies = db.Column(db.Integer, default=0, nullable=False)
    """Replies the Horde refused because they broke a ``strict`` chat request's contract. Kept apart from dropped jobs
    because the worker did generate and the model, not the worker, failed the contract; a worker declaring guarantees
    it cannot keep earns nothing for these jobs."""
    uptime = db.Column(db.BigInteger, default=0, nullable=False)
    threads = db.Column(db.Integer, default=1, nullable=False)
    bridge_agent = db.Column(db.Text, default="unknown:0:unknown", nullable=False)
    last_reward_uptime = db.Column(db.BigInteger, default=0, nullable=False)
    # Used by all workers to record how much they can pick up to generate
    # The value of this column is dfferent per worker type
    max_power = db.Column(db.Integer, default=20, nullable=False)
    extra_slow_worker = db.Column(db.Boolean, default=False, nullable=False)

    paused = db.Column(db.Boolean, default=False, nullable=False)
    maintenance = db.Column(db.Boolean, default=False, nullable=False)
    maintenance_msg = db.Column(db.String(300), unique=False, default=default_maintenance_msg, nullable=False)
    team_id = db.Column(uuid_column_type(), db.ForeignKey("teams.id"), default=None)
    team = db.relationship("Team", back_populates="workers")

    allow_unsafe_ipaddr = db.Column(db.Boolean, default=True, nullable=False)

    stats: Mapped[list[WorkerStats]] = relationship(
        "WorkerStats",
        back_populates="worker",
        cascade="all, delete-orphan",
    )
    performance: Mapped[list[WorkerPerformance]] = relationship(
        "WorkerPerformance",
        back_populates="worker",
        cascade="all, delete-orphan",
    )
    suspicions: Mapped[list[WorkerSuspicions]] = relationship(
        "WorkerSuspicions",
        back_populates="worker",
        cascade="all, delete-orphan",
    )
    suspicion_count: Mapped[int | None] = query_expression()
    """The number of the worker's ``suspicions`` rows, counted in SQL by
    [`get_active_workers_for_details`][horde.database.functions.get_active_workers_for_details]. It is None when the
    loading query did not compute it. A worker can hold tens of thousands of suspicion rows, so the
    bulk worker list reads this count instead of loading the rows."""
    messages = db.relationship("WorkerMessage", back_populates="worker", cascade="all, delete-orphan")

    require_upfront_kudos = False
    prioritized_users = []
    # Because I didn't use worker_type correctly. I should have called them "text" and "image"
    # TODO: Normalize this to the standard
    wtype = "image"

    # ``speed`` is the worker's rolling-average throughput (raw things per second),
    # materialized on the row rather than derived on read. It was previously a
    # hybrid_property whose SQL form embedded a correlated
    # ``avg(worker_performances.performance)`` subquery, re-evaluated for every candidate
    # worker in every pop candidate filter: the single largest cumulative-time query on
    # the database. It is now seeded on construction (``__init__``) and maintained by a
    # single set-based writer on the quorum node
    # (``horde.database.threads.refresh_worker_speeds``), so every reader becomes a
    # plain column access and no request-path transaction writes the column. The stored
    # value therefore trails the newest samples by up to one refresh interval, which is
    # within the intent of a rolling average over the retained samples.
    #
    # A worker with no samples stores the per-type baseline (see ``_baseline_speed``),
    # reproducing the historical CASE expression that substituted that baseline whenever
    # the average was NULL. This preserves the exact pop-filter outcomes for fresh
    # workers: image workers clear the ``>= 500000`` threshold, while text and
    # interrogation workers stay below theirs until real samples arrive.
    #
    # The stored value falls back to the baseline on a zero average as well as on a NULL
    # one, matching the former Python getter's truthiness check rather than the former
    # SQL expression's NULL-only CASE. The two forms disagreed, and the Python form is
    # the one that must be preserved: ``speed`` is a divisor in
    # ``ProcessingGeneration.get_seconds_needed``, so a stored zero raises
    # ZeroDivisionError there. The substitution is invisible to every pop filter, since
    # zero and the baseline fall on the same side of all four thresholds
    # (``>= 500000``, ``>= 2``, ``>= slow_speed`` where slow_speed is 3 to 5, and
    # ``< 10``).
    speed = db.Column(db.Float, nullable=False)

    def __init__(self, **kwargs: Any) -> None:
        """Seed the materialized ``speed`` to the per-type baseline on construction.

        ``speed`` is NOT NULL and is maintained thereafter by the periodic refresh.
        Seeding in ``__init__`` (the single construction chokepoint shared by every
        worker subclass) rather than in ``create`` guarantees the column is populated on
        every path that persists a worker, including callers that build and commit a
        worker without going through ``create``. A worker with no performance samples
        therefore reports the same baseline throughput it did when speed was derived on
        read.
        """
        super().__init__(**kwargs)
        if self.speed is None:
            self.speed = self._baseline_speed()

    def _baseline_speed(self) -> float:
        """Return the throughput a worker reports before it has any performance samples.

        Mirrors the historical speed expression, which substituted one thing per second
        (scaled into raw units by the worker type's divisor) whenever the performance
        average was NULL, keeping fresh workers on the same side of the pop-filter
        thresholds as when speed was derived on read.
        """
        return SPEED_BASELINE_THINGS_PER_SEC * hv.thing_divisors[self.wtype]

    def create(self, **kwargs):
        self.check_for_bad_actor()
        db.session.add(self)
        db.session.commit()
        if self.is_suspicious():
            pass
            # TODO: Doesn't work
            # db.delete(self)

    def check_for_bad_actor(self):
        # Each worker starts at the suspicion level of its user
        if len(self.name) > MAX_WORKER_NAME_CHARACTERS:
            if len(self.name) > 200:
                self.report_suspicion(reason=Suspicions.WORKER_NAME_EXTREME)
            self.name = self.name[:MAX_WORKER_NAME_CHARACTERS]
            self.report_suspicion(reason=Suspicions.WORKER_NAME_LONG)
        if is_profane(self.name):
            self.report_suspicion(reason=Suspicions.WORKER_PROFANITY, formats=[self.name])

    def report_suspicion(
        self,
        amount: int = 1,
        reason: Suspicions = Suspicions.WORKER_PROFANITY,
        formats: list[Any] | None = None,
        *,
        commit: bool = True,
    ) -> None:
        """Record suspicion in the resettable scores and in the retained worker history.

        Args:
            amount: Suspicion amount attributed to the owner.
            reason: Suspicion category.
            formats: Values interpolated into the category's diagnostic template.
            commit: Let the owner's ``report_suspicion`` commit the suspicion rows at once. A submit's settlement
                passes False, so the suspicion rows and the automatic pause are committed or rolled back with the
                reward.
        """
        if not formats:
            formats = []
        # Unreasonable Fast can be added multiple times and it increases suspicion each time
        if reason not in [Suspicions.UNREASONABLY_FAST, Suspicions.TOO_MANY_JOBS_ABORTED] and int(reason) in self.get_suspicion_reasons():
            return
        reason_log = SUSPICION_LOGS[reason].format(*formats)
        new_suspicion = WorkerSuspicions(worker_id=self.id, suspicion_id=int(reason))
        db.session.add(new_suspicion)
        db.session.add(
            WorkerSuspicionEvent(
                worker_id=self.id,
                # The column is bounded to the worker name limit.
                worker_name=self.name[:MAX_WORKER_NAME_CHARACTERS],
                user_id=self.user_id,
                suspicion_id=int(reason),
                detail=reason_log,
            ),
        )
        self.user.report_suspicion(amount, reason, formats, commit=commit)
        if reason:
            logger.warning(f"Worker '{self.id}' suspicion increased. Reason: {reason_log}")
        if self.is_suspicious() and not self.paused:
            self.paused = True
            send_pause_notification(
                f"Worker {self.name} ({self.id}) automatically set to paused.\n"
                f"Last suspicion log: {reason.name}.\n"
                f"Total Suspicion {self.get_suspicion()}",
            )
        db.session.flush()

    def get_suspicion_reasons(self):
        return set([s.suspicion_id for s in self.suspicions])

    def reset_suspicion(self):
        """Clears the worker's suspicion and resets their reasons"""
        db.session.query(WorkerSuspicions).filter_by(worker_id=self.id).delete()
        db.session.commit()
        # The moderator row shows the suspicion count.
        mark_worker_rows_dirty([str(self.id)])

    def get_suspicion(self):
        return len(self.suspicions)

    def is_suspicious(self):
        # Trusted users are never suspicious
        if self.user.trusted:
            return False
        if self.get_suspicion() >= self.suspicion_threshold:
            return True
        return False

    def set_name(self, new_name):
        if self.name == new_name:
            return "OK"
        if is_profane(new_name):
            return "Profanity"
        if len(new_name) > MAX_WORKER_NAME_CHARACTERS:
            return "Too Long"
        new_name = sanitize_string(new_name)
        # Worker.name carries a unique constraint (ix_workers_name). Detect the
        # collision here and report it, rather than letting the commit raise an
        # IntegrityError (a 500 that also leaves the session needing a rollback).
        name_taken = db.session.query(WorkerTemplate.id).filter(WorkerTemplate.name == new_name, WorkerTemplate.id != self.id).first()
        if name_taken:
            return "Already Exists"
        self.name = new_name
        db.session.commit()
        return "OK"

    def set_info(self, new_info):
        if self.info == new_info:
            return "OK"
        if is_profane(new_info):
            return "Profanity"
        if len(new_info) > 1000:
            return "Too Long"
        self.info = sanitize_string(new_info)
        db.session.commit()
        return "OK"

    def set_team(self, new_team):
        self.team_id = new_team.id if new_team else None
        db.session.commit()
        return "OK"

    # This should be overwriten by each specific horde
    def calculate_uptime_reward(self):
        return 100

    def uptime_reward_bypasses_eval(self):
        """Whether an uptime reward credits the owner's spendable balance directly.

        The default routes uptime rewards through the normal trust evaluation
        (untrusted non-anonymous owners accrue them in escrow). Worker types that
        need untrusted owners to spend the reward immediately override this.
        """
        return False

    def toggle_maintenance(self, is_maintenance_active, maintenance_msg=None):
        self.maintenance = is_maintenance_active
        self.maintenance_msg = self.default_maintenance_msg
        if self.maintenance and maintenance_msg not in [None, ""]:
            self.maintenance_msg = sanitize_string(maintenance_msg)
        db.session.commit()

    def toggle_paused(self, is_paused_active):
        self.paused = is_paused_active
        db.session.commit()

    # This should be extended by each worker type
    def check_in(self, **kwargs: Any) -> bool:
        # The worker's declaration (the fields it offers, set here and in the subclasses before they call this) is
        # applied on every pop. The pop query and the eligibility check read it from this row, and a bridge such as
        # reGen changes its offer between pops. Reassigning an unchanged value leaves the row clean, so a steady worker
        # does not add an UPDATE. The bookkeeping below changes on every pop, so it is written at most every 30 seconds
        # after the first 30 seconds of life. Writing it on every pop would add an UPDATE per pop under heavy load.
        # Returns True if the bookkeeping ran and False if it was debounced. Subclasses return early on False.
        self.require_upfront_kudos = kwargs.get("require_upfront_kudos", False)
        self.prioritized_users = kwargs.get("priority_usernames", [])
        self.bridge_agent = sanitize_string(kwargs.get("bridge_agent", "unknown:0:unknown"))
        self.threads = kwargs.get("threads", 1)
        self.allow_unsafe_ipaddr = kwargs.get("allow_unsafe_ipaddr", True)
        now = datetime.utcnow()
        if (now - self.last_check_in).total_seconds() < 30 and (now - self.created).total_seconds() > 30:
            return False
        self.ipaddr = kwargs.get("ipaddr", None)
        if not kwargs.get("safe_ip", True) and not self.user.trusted:
            self.report_suspicion(reason=Suspicions.UNSAFE_IP)
        if not self.is_stale() and not self.paused and not self.maintenance:
            self.uptime += (now - self.last_check_in).total_seconds()
            # Every 10 minutes of uptime gets 100 kudos rewarded
            if self.uptime - self.last_reward_uptime > self.uptime_reward_threshold:
                if self.team:
                    self.team.record_uptime(self.uptime_reward_threshold, commit=False)
                kudos = self.calculate_uptime_reward()
                with kudos_event(wp_type=self.wtype):
                    self.modify_kudos(kudos, "uptime", commit=False, entry_type=KudosEntryType.UPTIME_REWARD)
                    self.user.record_uptime(
                        kudos,
                        bypass_eval=self.uptime_reward_bypasses_eval(),
                        commit=False,
                    )
                logger.debug(
                    f"Worker '{self.name}' received {kudos} kudos for uptime of {self.uptime_reward_threshold} seconds.",
                )
                self.last_reward_uptime = self.uptime
        else:
            # If the worker comes back from being stale, we just reset their last_reward_uptime
            # So that they have to stay up at least 10 mins to get uptime kudos
            self.last_reward_uptime = self.uptime
        self.last_check_in = now
        return True

    def get_human_readable_uptime(self):
        if self.uptime < 60:
            return f"{self.uptime} seconds"
        elif self.uptime < 60 * 60:
            return f"{round(self.uptime / 60, 2)} minutes"
        elif self.uptime < 60 * 60 * 24:
            return f"{round(self.uptime / 60 / 60, 2)} hours"
        else:
            return f"{round(self.uptime / 60 / 60 / 24, 2)} days"

    # We split it to its own function to make it extendable
    def convert_contribution(self, raw_things: float, team_id: uuid.UUID | None = None) -> float:
        converted = round(raw_things / hv.thing_divisors[self.wtype], 2)
        # workers.contributions is applier-maintained: append a STAT_CONTRIBUTION
        # posting (things) the applier folds into the row instead of mutating the
        # hot workers row here. team_id, when set, also folds into the team's
        # contribution aggregate. We return the converted amount for the caller.
        project_worker_contribution(self, converted)
        emit_kudos_stat_event(
            KudosEntryType.STAT_CONTRIBUTION,
            converted,
            worker_id=self.id,
            worker_user_id=self.user_id,
            team_id=team_id,
            unit=KudosUnit.THINGS,
            stat_action=KudosAggregate.CONTRIBUTIONS,
        )
        return converted

    def get_bridge_kudos_multiplier(self) -> float:
        """To override in case we want to adjust the worker reward based on their bridge version"""
        return 1

    def record_contribution(self, raw_things: float, kudos: float, things_per_sec: float) -> None:
        with logfire.span("horde.worker.record_contribution", worker_id=str(self.id), kudos=kudos):
            self._record_contribution(raw_things, kudos, things_per_sec)

    @logger.catch(reraise=True)
    def _record_contribution(self, raw_things: float, kudos: float, things_per_sec: float) -> None:
        """We record the servers newest contribution
        We do not need to know what type the contribution is, to avoid unnecessarily extending this method
        """
        kudos = kudos * self.get_bridge_kudos_multiplier()
        # The team aggregates are derived by stamping team_id on this worker's own
        # postings, so the settlement writes no team row. The gate matches the prior
        # inline write: an image worker that belongs to a team. Attribution is fixed
        # here, in the emitting transaction, so a later team change cannot move it.
        team_id = self.team_id if (self.team and self.wtype == "image") else None
        self.user.record_contributions(raw_things=raw_things, kudos=kudos, contrib_type=self.wtype, commit=False)
        self.modify_kudos(kudos, "generated", commit=False, entry_type=KudosEntryType.GENERATION, team_id=team_id)
        self.convert_contribution(raw_things, team_id=team_id)
        # workers.fulfilments is applier-maintained: append a STAT_CONTRIBUTION
        # count posting the applier folds into the row instead of incrementing the
        # hot workers row here. team_id, when set, also folds the team fulfilment.
        emit_kudos_stat_event(
            KudosEntryType.STAT_CONTRIBUTION,
            1,
            worker_id=self.id,
            worker_user_id=self.user_id,
            team_id=team_id,
            unit=KudosUnit.COUNT,
            stat_action=KudosAggregate.FULFILMENTS,
        )
        project_worker_fulfilment(self, team_id=team_id, raw_things=raw_things, kudos=kudos)
        # Note: deferred commit; caller (procgen.set_generation) commits once at the end.
        # The worker_performances insert is intentionally NOT done here; it is persisted
        # separately via record_performance() after the main commit so it does not
        # lengthen the hot `users` row lock hold. See record_performance().
        if things_per_sec / hv.thing_divisors[self.wtype] > hv.suspicion_thresholds[self.wtype]:
            # Committed with the settlement. A commit here would split the settlement and store the
            # reward without the requester's charge if the rest of the settlement then failed.
            self.report_suspicion(
                reason=Suspicions.UNREASONABLY_FAST,
                formats=[round(things_per_sec / hv.thing_divisors[self.wtype], 2)],
                commit=False,
            )

    def record_performance(self, things_per_sec: float, commit: bool = True) -> None:
        """Append a worker performance sample.

        Split out of _record_contribution so it runs after the submission's main
        commit, in the submit statistics transaction, keeping the worker_performances
        insert out of the window where the hot `users` rows are locked. Performance
        samples are telemetry, so persisting them separately (and losing at most one
        sample on a crash between commits) is safe.

        This is an append only: retaining the most recent samples and refreshing the
        materialized ``Worker.speed`` average from them belong to
        ``horde.database.threads.refresh_worker_speeds`` on the quorum node. Doing
        that maintenance here made every submit take a count, a prune DELETE and an
        aggregate against the sample table plus a write of the hot ``workers`` row,
        all serialized against the pops and submits touching the same row.
        """
        db.session.add(WorkerPerformance(worker_id=self.id, performance=things_per_sec))
        if commit:
            db.session.commit()

    def modify_kudos(
        self,
        kudos: float,
        action: str = "generated",
        commit: bool = True,
        entry_type: KudosEntryType = KudosEntryType.GENERATION,
        team_id: uuid.UUID | None = None,
    ) -> None:
        # The worker balance and the per-action WorkerStats total are both
        # applier-maintained: record the movement as a signed worker-balance ledger
        # posting (owner id kept for audit) stamped with the stats bucket, and the
        # applier folds workers.kudos and worker_stats from it. No inline write of
        # the hot workers row or stats row. team_id, set only on an image-submit
        # credit, also folds into the team's display kudos total.
        project_worker_kudos(self, kudos, action)
        emit_kudos_stat_event(
            entry_type,
            kudos,
            worker_id=self.id,
            worker_user_id=self.user_id,
            team_id=team_id,
            unit=KudosUnit.KUDOS,
            stat_action=action,
            record=KudosStatRecord.WORKER_KUDOS,
        )
        if commit:
            db.session.commit()
        logger.trace(f"modified {kudos} worker kudos stat ({action}) for {self.id}")

    def log_aborted_job(self):
        # We count the number of jobs aborted in an 1 hour period. So we only log the new timer each time an hour expires.
        if (datetime.utcnow() - self.last_aborted_job).total_seconds() > 3600:
            self.aborted_jobs = 0
            self.last_aborted_job = datetime.utcnow()
        self.aborted_jobs += 1
        # These are accumulating too fast at 5. Increasing to 20
        dropped_job_threshold = 20
        if settings.mode_raid():
            dropped_job_threshold = 10
        # Avoid putting stability.ai into maintenance until I figure out why I'm getting wrong payloads
        if self.user.id == 6901:
            dropped_job_threshold = 100
        # Avoiding putting into maintenance interrogation workers due to crashes from the model
        # TODO: Remove once crashes are fixed
        if self.worker_type == "interrogation_worker":
            dropped_job_threshold = 100
        if self.aborted_jobs > dropped_job_threshold:
            # if a worker drops too many jobs in an hour, we put them in maintenance
            # except during a raid, as we don't want them to know we detected them.
            if not settings.mode_raid():
                self.toggle_maintenance(
                    True,
                    "Maintenance mode activated because worker is dropping too many jobs."
                    "Please investigate if your performance has been impacted and consider reducing your max_power or your max_threads",
                )
            self.report_suspicion(reason=Suspicions.TOO_MANY_JOBS_ABORTED)
            self.aborted_jobs = 0
        self.uncompleted_jobs += 1
        db.session.commit()

    def log_nonconformant_reply(self) -> None:
        """Count a faulted job whose reply the Horde refused as breaking a ``strict`` chat request's contract.

        Neither ``aborted_jobs`` nor ``uncompleted_jobs`` moves, so these faults do not lead to maintenance.
        """
        self.nonconformant_replies += 1
        db.session.commit()

    # def is_slow(self):

    def get_performance(self):
        return f"{round(self.speed / hv.thing_divisors[self.wtype], 1)} {hv.thing_names[self.wtype]} per second"
        # #TODO: Need to figure how to handle this using self.speed
        return "No requests fulfilled yet"

    def is_stale(self):
        try:
            if (datetime.utcnow() - self.last_check_in).total_seconds() > WORKER_ONLINE_SECONDS:
                return True
        # If the last_check_in isn't set, it's a new worker, so it's stale by default
        except AttributeError:
            return True
        return False

    def delete(self):
        # Worker-targeted events are immutable audit rows and may also carry a
        # surviving team's attribution. Lock pending events without consuming
        # them before deleting child rows. This shares the projector's lock
        # order (event, then worker/stat rows), closes the delete-vs-upsert FK
        # race, and leaves the projector able to fold the surviving team while
        # skipping materialization for the now-missing worker.
        (
            db.session.query(KudosStatEvent.id)
            .filter(
                KudosStatEvent.worker_id == self.id,
                KudosStatEvent.applied.is_(False),
                KudosStatEvent.quarantined.is_(False),
            )
            .with_for_update()
            .all()
        )
        for stat in self.stats:
            db.session.delete(stat)
        for performance in self.performance:
            db.session.delete(performance)
        for suspicion in self.suspicions:
            db.session.delete(suspicion)
        db.session.delete(self)
        db.session.commit()
        # Every deletion of a worker of any type ends here, including a user wipe, so the stored rows cannot outlive
        # the worker.
        remove_worker_rows([str(self.id)])

    def get_kudos_details(self) -> dict[str, int]:
        """Return the per-action kudos totals of this worker, keyed by ``WorkerStats.action``.

        Reads the ``stats`` relationship rather than issuing its own query, so callers that eager-load it
        (``get_active_workers_for_details``) pay no per-worker round-trip.
        """
        return {worker_stat.action: worker_stat.value for worker_stat in self.stats}

    def import_kudos_details(self, kudos_details):
        for key in kudos_details:
            new_kd = WorkerStats(worker_id=self.id, action=key, value=kudos_details[key])
            db.session.add(new_kd)
        db.session.commit()

    def import_performances(self, performances):
        for p in performances:
            new_kd = WorkerPerformance(worker_id=self.id, performance=p)
            db.session.add(new_kd)
        db.session.commit()

    def import_suspicions(self, suspicions):
        for s in suspicions:
            new_suspicion = WorkerSuspicions(worker_id=self.id, suspicion_id=int(s))
            db.session.add(new_suspicion)
        db.session.commit()

    def get_active_messages(self):
        return [m for m in self.messages if m.expiry > datetime.utcnow()]

    # Should be extended by each specific horde
    @logger.catch(reraise=True)
    def get_details(self, details_privilege=0):
        """We display these in the workers list json"""
        ret_dict = {
            "name": self.name,
            "id": str(self.id),
            "type": self.wtype,
            "requests_fulfilled": self.fulfilments,
            "uncompleted_jobs": self.uncompleted_jobs,
            "nonconformant_replies": self.nonconformant_replies,
            "kudos_rewards": self.kudos,
            "kudos_details": self.get_kudos_details(),
            "performance": self.get_performance(),
            "threads": self.threads,
            "uptime": self.uptime,
            "maintenance_mode": self.maintenance,
            "info": self.info,
            "trusted": self.user.trusted,
            "flagged": self.user.flagged,
            "online": not self.is_stale(),
            "team": {"id": str(self.team.id), "name": self.team.name} if self.team else "None",
            "bridge_agent": self.bridge_agent,
        }
        if details_privilege >= 2:
            ret_dict["paused"] = self.paused
            if self.suspicion_count is None:
                ret_dict["suspicious"] = self.get_suspicion()
            else:
                ret_dict["suspicious"] = self.suspicion_count
        if details_privilege >= 1 or self.user.public_workers:
            ret_dict["owner"] = self.user.get_unique_alias()
            msgs = []
            for m in self.get_active_messages():
                msgs.append(
                    {
                        "worker_id": str(self.id),
                        "user_id": m.user_id,
                        "message": m.message,
                        "origin": m.origin,
                        "created": m.created,
                        "expiry": m.expiry,
                    },
                )
            ret_dict["messages"] = msgs
        if details_privilege >= 1:
            ret_dict["ipaddr"] = self.ipaddr
            ret_dict["contact"] = self.user.contact
        return ret_dict

    # Should be extended by each specific horde
    @logger.catch(reraise=True)
    def get_lite_details(self):
        """We display these in the workers list json"""
        ret_dict = {
            "name": self.name,
            "id": str(self.id),
            "type": self.wtype,
            "online": not self.is_stale(),
        }
        return ret_dict


class Worker[WaitingPromptT: WaitingPrompt](WorkerTemplate):
    """A worker receives a request and passes it through a generative model.

    The type parameter is the request class served by this kind of worker. The eligibility rules of each subclass take a
    request of that class, so type checkers and editors look up the request's attributes on that class.
    """

    __mapper_args__ = {
        "polymorphic_identity": "worker",
    }
    nsfw = db.Column(db.Boolean, default=False, nullable=False)

    blacklist: Mapped[list[WorkerBlackList]] = relationship(
        "WorkerBlackList",
        back_populates="worker",
        cascade="all, delete-orphan",
    )
    models: Mapped[list[WorkerModel]] = relationship(
        "WorkerModel",
        back_populates="worker",
        cascade="all, delete-orphan",
    )
    processing_gens = db.relationship("ImageProcessingGeneration", back_populates="worker", lazy="raise")

    # This should be extended by each specific horde
    def check_in(self, *, stored_declaration: StoredWorkerDeclaration | None = None, **kwargs):
        # The models, nsfw and extra_slow_worker fields are part of the declaration, so they are applied before the
        # bookkeeping debounce (see WorkerTemplate.check_in). The model rows are replaced only when the pop declares a
        # list other than the stored one, because the validation reads the owner's roles from the database. The full
        # validation still runs with the bookkeeping, so a model removed from the model reference is also removed from
        # the stored list. A pop passes the stored declaration selected with its worker row, so a steady pop compares
        # without reading the Redis model cache. Without it, the stored declaration is read from the caches.
        if stored_declaration is None:
            stored_declaration = self.get_stored_declaration()
        declared_models = kwargs.get("models", [])
        models_changed = not self.declares_stored_models(declared_models, stored_models=stored_declaration.models)
        # A declared list that validates to the stored list, for example one with a model dropped by the validation,
        # leaves the rows and the stored declaration unchanged.
        if models_changed and self.set_models_from_stored_declaration(declared_models, stored_models=stored_declaration.models):
            stored_declaration.models = tuple(self.get_model_names())
        self.nsfw = kwargs.get("nsfw", True)
        self.extra_slow_worker = kwargs.get("extra_slow_worker", False)
        if not super().check_in(**kwargs):
            return False
        # Changed declarations were validated before the debounce. Unchanged ones still need periodic validation
        # because the model reference can change between pops.
        if not models_changed and self.set_models_from_stored_declaration(declared_models, stored_models=stored_declaration.models):
            stored_declaration.models = tuple(self.get_model_names())
        # Comparing the blacklist reads its rows, so the blacklist is replaced with the debounced bookkeeping instead
        # of on every pop.
        self.set_blacklist(kwargs.get("blacklist", []))
        # Commit should happen on calling extensions
        return True

    def declares_stored_models(self, models: Sequence[str], *, stored_models: Collection[str]) -> bool:
        """Return whether a pop's declared model list matches the stored models, comparing the names as given.

        Args:
            models: The pop's declared model names, before validation.
            stored_models: The model names stored for the worker.

        Returns:
            True when the declared names and the stored names are the same set.
        """
        return set(models) == set(stored_models)

    def set_blacklist(self, blacklist):
        # We don't allow more workers to claim they can server more than 50 models atm (to prevent abuse)
        blacklist = [sanitize_string(word) for word in blacklist]
        del blacklist[200:]
        # The rows store at most the first fifteen characters of a word, so the comparison uses the same
        # truncation; otherwise a longer word would differ from its stored row on every check-in and the
        # rows would be rewritten each time.
        blacklist = {word[0:BLACKLIST_WORD_STORED_CHARACTERS] for word in blacklist}
        # Compared through the relationship so the pop's blacklist rule reuses the loaded rows instead of reading
        # them again. Only this method writes the rows, and it expires the collection after writing them.
        existing_blacklist_words = set([b.word for b in self.blacklist])
        if existing_blacklist_words == blacklist:
            return
        db.session.query(WorkerBlackList).filter_by(worker_id=self.id).delete()
        for word in blacklist:
            blacklisted_word = WorkerBlackList(worker_id=self.id, word=word)
            db.session.add(blacklisted_word)
        db.session.flush()
        # The bulk delete and the inserts above bypass the loaded collection.
        db.session.expire(self, ["blacklist"])

    def refresh_model_cache(self) -> list[str]:
        # Read the authoritative rows straight from worker_models rather than the
        # self.models relationship collection. Under expire_on_commit=False that
        # collection can remain loaded with pre-change rows across a commit, which
        # would republish a stale list. A direct query always reflects what was written.
        # Ordered by row id, like the aggregate selected with the pop's worker row, so both lists start with the same model.
        models_list = [row.model for row in db.session.query(WorkerModel.model).filter_by(worker_id=self.id).order_by(WorkerModel.id).all()]
        try:
            hr.horde_r_setex(
                f"worker_{self.id}_model_cache",
                timedelta(seconds=600),
                json.dumps(models_list),
            )
        except Exception as err:
            logger.debug(f"Error when trying to set models cache: {err}. Retrieving from DB.")
        return models_list

    def get_model_names(self):
        if hr.horde_r is None:
            return [m.model for m in self.models]
        model_cache = hr.horde_r_get(f"worker_{self.id}_model_cache")
        if not model_cache:
            return self.refresh_model_cache()
        try:
            models_ret = json.loads(model_cache)
        except TypeError:
            logger.error(f"Model cache could not be loaded: {model_cache}")
            return self.refresh_model_cache()
        if models_ret is None:
            return self.refresh_model_cache()
        return models_ret

    def set_models(self, models) -> bool:
        """Replace the worker's advertised models, committing only when they change.

        The stored models are read from the model cache. See
        [`set_models_from_stored_declaration`][horde.classes.base.worker.Worker.set_models_from_stored_declaration].

        Returns:
            True when the stored model list changed.
        """
        return self.set_models_from_stored_declaration(models, stored_models=self.get_model_names())

    def set_models_from_stored_declaration(self, models: Sequence[str], *, stored_models: Collection[str]) -> bool:
        """Replace the worker's stored models with the validated declaration, committing only when they differ.

        Args:
            models: The declared model names, before validation.
            stored_models: The model names stored for the worker, which the validated declaration is compared
                with.

        Returns:
            True when the stored model list changed.
        """
        validated_models = self.parse_models(models)
        existing_model_names = set(stored_models)
        if existing_model_names == validated_models:
            return False
        # logger.debug([existing_model_names,models, existing_model_names == models])
        db.session.query(WorkerModel).filter_by(worker_id=self.id).delete()
        db.session.flush()
        for model_name in validated_models:
            model = WorkerModel(worker_id=self.id, model=model_name)
            db.session.add(model)
        db.session.commit()
        # The bulk delete above bypasses the loaded ``models`` collection; with expire_on_commit=False it would
        # otherwise keep serving the pre-change rows for the rest of this session.
        db.session.expire(self, ["models"])
        self.refresh_model_cache()
        return True

    def parse_models(self, models):
        """Parses the models provided by the worker into a set
        Using an extra function to allow override by different types of worker
        """
        # We don't allow more workers to claim they can server more than 100 models atm (to prevent abuse)
        models = [sanitize_string(model_name[0:100]) for model_name in models]
        del models[200:]
        return set(models)

    def can_generate(self, waiting_prompt: WaitingPromptT) -> EligibilityVerdict:
        """Return whether this worker can serve a request, reading the eligibility inputs from the loaded rows.

        Args:
            waiting_prompt: The request being evaluated.

        Returns:
            The verdict, with the reason when the worker is refused.
        """
        return self.can_generate_with_eligibility_inputs(
            waiting_prompt,
            waiting_prompt.get_eligibility_inputs(),
            self.get_eligibility_inputs(waiting_prompt),
        )

    def get_eligibility_inputs(self, waiting_prompt: WaitingPromptT) -> WorkerEligibilityInputs:
        """Return the worker-side eligibility inputs for judging one request.

        Args:
            waiting_prompt: The request being evaluated.

        Returns:
            The worker's eligibility inputs, with the blacklisted words read.
        """
        return replace(
            self.read_eligibility_inputs(),
            blacklist_words=tuple(blacklisted.word for blacklisted in self.blacklist),
        )

    def read_eligibility_inputs(self, *, maintenance_user_ids: Collection[int] = ()) -> WorkerEligibilityInputs:
        """Return the worker-side eligibility inputs for a pop, read from the worker's caches.

        See [`the stored declaration form`][horde.classes.base.worker.Worker.get_eligibility_inputs_from_stored_declaration].

        Args:
            maintenance_user_ids: The users besides the owner whose requests the worker accepts while in maintenance.

        Returns:
            The worker's eligibility inputs.
        """
        return self.get_eligibility_inputs_from_stored_declaration(self.get_stored_declaration(), maintenance_user_ids=maintenance_user_ids)

    def get_stored_declaration(self) -> StoredWorkerDeclaration:
        """Return the worker's stored models, read from the model cache.

        Returns:
            The stored declaration, with an empty softprompt list.
        """
        return StoredWorkerDeclaration(models=tuple(self.get_model_names()), softprompts=())

    def get_eligibility_inputs_from_stored_declaration(
        self,
        stored_declaration: StoredWorkerDeclaration,
        *,
        maintenance_user_ids: Collection[int] = (),
    ) -> WorkerEligibilityInputs:
        """Return the worker-side eligibility inputs for a pop, judged with the given stored declaration.

        The blacklisted words are left unread. The blacklist rule reads them from the ``blacklist`` relationship when
        a request first reaches the rule.

        Args:
            stored_declaration: The models and softprompts stored for the worker.
            maintenance_user_ids: The users besides the owner whose requests the worker accepts while in maintenance.

        Returns:
            The worker's eligibility inputs.
        """
        return WorkerEligibilityInputs(
            model_names=stored_declaration.models,
            softprompt_names=stored_declaration.softprompts,
            blacklist_words=None,
            owner_trusted=self.user.trusted,
            maintenance_user_ids=frozenset(maintenance_user_ids),
        )

    def can_generate_any(self, worker_inputs: WorkerEligibilityInputs) -> EligibilityVerdict:
        """Return whether this worker can serve any request, judged by the rules that do not depend on the request.

        A pop runs this once before it reads a candidate page. A worker that fails here would be refused by every
        candidate, so the pop does not page through the queue for it.
        [`can_generate_with_eligibility_inputs`][horde.classes.base.worker.Worker.can_generate_with_eligibility_inputs]
        applies the same rules to each request as well.

        Args:
            worker_inputs: This worker's eligibility inputs.

        Returns:
            The verdict. A refusal has the reason that the per-request check reports for the same rule.
        """
        # A stale worker is not offered any request, so the refusal is not reported.
        if self.is_stale():
            return EligibilityVerdict.refused(None)
        return EligibilityVerdict.accepted()

    def can_generate_with_eligibility_inputs(
        self,
        waiting_prompt: WaitingPromptT,
        request_inputs: RequestEligibilityInputs,
        worker_inputs: WorkerEligibilityInputs,
    ) -> EligibilityVerdict:
        """Evaluate the eligibility rules every worker type shares.

        The rules run in a fixed order. The first rule that refuses the worker gives the reason.

        Args:
            waiting_prompt: The request being evaluated.
            request_inputs: The request's eligibility inputs.
            worker_inputs: This worker's eligibility inputs.

        Returns:
            The verdict, with the reason when the worker is refused.
        """
        # A worker in maintenance still serves its owner and the priority users of the pop. The priority pass of the
        # pop query admits the same users. The request's user is compared only for a worker in maintenance.
        if self.maintenance:
            served_during_maintenance = waiting_prompt.user == self.user or waiting_prompt.user_id in worker_inputs.maintenance_user_ids
            if not served_during_maintenance:
                return EligibilityVerdict.refused(None)
        # A stale worker is not offered any request, so the refusal is not reported.
        if self.is_stale():
            return EligibilityVerdict.refused(None)
        if waiting_prompt.nsfw and not self.nsfw:
            return EligibilityVerdict.refused(EligibilitySkipReason.NSFW)
        if waiting_prompt.trusted_workers and not worker_inputs.owner_trusted:
            return EligibilityVerdict.refused(EligibilitySkipReason.UNTRUSTED)
        # A request that tricked this worker once is not sent to it again, because that could reveal the trick.
        if self.id in request_inputs.tricked_worker_ids:
            return EligibilityVerdict.refused(EligibilitySkipReason.SECRET)
        if worker_inputs.blacklist_words is None:
            blacklist_words: Collection[str] = [blacklisted.word for blacklisted in self.blacklist]
        else:
            blacklist_words = worker_inputs.blacklist_words
        # The prompt is read only for a worker with a blacklist.
        if blacklist_words and _contains_blacklisted_word(waiting_prompt.prompt, blacklist_words):
            return EligibilityVerdict.refused(EligibilitySkipReason.BLACKLIST)
        if request_inputs.has_targeted_workers:
            is_listed = self.id in request_inputs.targeted_worker_ids
            # The request's worker list is a denylist when ``worker_blacklist`` is set, and an allowlist otherwise.
            excluded_by_worker_list = is_listed if waiting_prompt.worker_blacklist else not is_listed
            if excluded_by_worker_list:
                return EligibilityVerdict.refused(EligibilitySkipReason.WORKER_ID)
        return EligibilityVerdict.accepted()

    def _requester_lacks_upfront_kudos(
        self,
        waiting_prompt: WaitingPromptT,
        *,
        hold_is_active: bool | None = None,
        supporter_ids: frozenset[int] | None = None,
    ) -> bool:
        """Return whether the requesting user lacks the kudos this worker requires upfront.

        The user's balance is compared with the request's ``kudos`` column. A text or chat request stores its quote in
        that column, which is the most the request can be charged. A positive balance is first reduced by the user's
        minimum kudos. Users who pass ``User.is_trustworthy()`` and the worker's prioritized users are exempt. Each
        call loads the requesting user, so callers check ``require_upfront_kudos`` first.

        A request whose upfront kudos hold still has kudos left counts as covered. Each generation of a request with
        ``n`` above 1 is charged against the hold, so the balance can drop below the request's ``kudos`` before the
        last generation is served. The hold is checked only when the balance falls short and the user is not exempt.

        Args:
            waiting_prompt: The request being evaluated.
            hold_is_active: Whether the request's hold is active, as read for a pop's page. When None, the hold is
                looked up with [`holds_upfront_kudos`][horde.classes.base.waiting_prompt.WaitingPrompt.holds_upfront_kudos].
            supporter_ids: The pop's supporter membership snapshot. When None, the supporter caches are read.

        Returns:
            True when the user does not have enough kudos, is not exempt and the request does not hold its kudos.
        """
        if not self.needs_upfront_hold_check(waiting_prompt, supporter_ids=supporter_ids):
            return False
        if hold_is_active is not None:
            return not hold_is_active
        return not waiting_prompt.holds_upfront_kudos()

    def needs_upfront_hold_check(self, waiting_prompt: WaitingPromptT, *, supporter_ids: frozenset[int] | None = None) -> bool:
        """Return whether the request can pass this worker's upfront kudos rule only through its upfront kudos hold.

        That is the case when the requester's spendable kudos do not cover the request and the requester is not
        exempt. A pop reads the holds of these requests for a whole page in one statement.

        Args:
            waiting_prompt: The request being evaluated.
            supporter_ids: The pop's supporter membership snapshot. When None, the supporter caches are read.

        Returns:
            True when the balance falls short and the requester is not exempt.
        """
        requesting_user = waiting_prompt.user
        spendable_kudos = requesting_user.kudos
        if spendable_kudos > 0:
            spendable_kudos -= requesting_user.get_min_kudos()
        if spendable_kudos >= waiting_prompt.kudos:
            return False
        if supporter_ids is None:
            requester_is_trustworthy = requesting_user.is_trustworthy()
        else:
            # The same test as User.is_trustworthy(), with supporter membership taken from the pop's snapshot.
            requester_is_trustworthy = requesting_user.trusted or requesting_user.id in supporter_ids
        if requester_is_trustworthy or requesting_user.get_unique_alias() in self.prioritized_users:
            return False
        return True

    # Should be extended by each specific horde
    @logger.catch(reraise=True)
    def get_details(self, details_privilege=0):
        """We display these in the workers list json"""
        ret_dict = super().get_details(details_privilege)
        ret_dict["nsfw"] = self.nsfw
        # The relationship, not the per-worker redis model cache: details are built in bulk from eager-loaded rows,
        # and set_models() expires the collection after rewriting it, so it is always the committed list.
        ret_dict["models"] = [worker_model.model for worker_model in self.models]
        return ret_dict

    def delete(self):
        for word in self.blacklist:
            db.session.delete(word)
        for model in self.models:
            db.session.delete(model)
        super().delete()

    # To override
    def get_safe_amount(self, amount, wp):
        return amount


def worker_ordered_names_clause(
    *,
    name_column: InstrumentedAttribute[str],
    id_column: InstrumentedAttribute[int],
    worker_id_column: InstrumentedAttribute[Any],
    worker_class: type[Worker[Any]],
) -> ScalarSelect:
    """Return the correlated subquery aggregating one name column of a worker's rows, in the order they were stored.

    Postgres aggregates with an ordered ``array_agg``, which is NULL for a worker without rows. SQLite has no
    ordered aggregate SQLAlchemy can render, so it aggregates with ``json_group_array`` over a subquery ordered
    by row id; the column is typed as JSON so the driver result decodes to a list, empty for a worker without rows.
    JSON is used over ``group_concat`` because no separator character is excluded from the names.

    Args:
        name_column: The column holding the names to aggregate.
        id_column: The row id column that orders the names.
        worker_id_column: The column referencing the owning worker.
        worker_class: The worker class the subquery correlates to.

    Returns:
        The aggregate column expression of the names, ordered by row id.
    """
    if SQLITE_MODE:
        ordered_names = (
            select(name_column.label("name"))
            .where(worker_id_column == worker_class.id)
            .order_by(id_column)
            .correlate(worker_class)
            .subquery()
        )
        return select(type_coerce(func.json_group_array(ordered_names.c.name), JSON)).correlate(worker_class).scalar_subquery()
    return (
        select(array_agg(aggregate_order_by(name_column, id_column)))
        .where(worker_id_column == worker_class.id)
        .correlate(worker_class)
        .scalar_subquery()
    )


def worker_model_names_clause() -> ScalarSelect:
    """Return the correlated subquery aggregating a worker's model names, in the order they were stored.

    Returns:
        The aggregate column expression of the worker's model names, ordered by row id. See
            [`worker_ordered_names_clause`][horde.classes.base.worker.worker_ordered_names_clause] for the value
            of a worker without models.
    """
    return worker_ordered_names_clause(
        name_column=WorkerModel.model,
        id_column=WorkerModel.id,
        worker_id_column=WorkerModel.worker_id,
        worker_class=Worker,
    )


def worker_blacklist_words_clause() -> ScalarSelect:
    """Return the correlated subquery aggregating a worker's blacklisted words, in the order they were stored.

    Returns:
        The aggregate column expression of the worker's blacklisted words, ordered by row id. See
            [`worker_ordered_names_clause`][horde.classes.base.worker.worker_ordered_names_clause] for the value
            of a worker without a blacklist.
    """
    return worker_ordered_names_clause(
        name_column=WorkerBlackList.word,
        id_column=WorkerBlackList.id,
        worker_id_column=WorkerBlackList.worker_id,
        worker_class=Worker,
    )
