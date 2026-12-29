# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import itertools
import json
import os
import time
import urllib.parse
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import cached_property
from typing import Any

import logfire
from horde_sdk.generation_parameters.text.chat_policy import ChatLimitField, ChatServiceGapKind
from sqlalchemy import Boolean, ColumnElement, Text, and_, case, cast, delete, distinct, func, literal, not_, null, or_, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import aliased, contains_eager, joinedload, noload, selectinload, subqueryload, with_expression
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.util import AliasedClass

import horde.classes.base.stats as stats
from horde import vars as hv
from horde.account_links import AccountLinkPolicy, assess_linked_transfer, report_linked_transfer
from horde.bridge_reference import (
    check_bridge_capability,
    get_supported_samplers,
)
from horde.chat_contract import ChatImpossibleReason
from horde.classes.base.detection import Filter
from horde.classes.base.kudos import KudosIdempotencyKey, KudosReservation, kudos_event
from horde.classes.base.processing_generation import ProcessingGeneration
from horde.classes.base.style import Style, StyleCollection, StyleModel, StyleTag
from horde.classes.base.user import KudosTransferLog, User, UserRecords, UserSharedKey
from horde.classes.base.waiting_prompt import (
    UPFRONT_HOLD_ID_PREFIX,
    WaitingPrompt,
    WPAllowedWorkers,
    WPModels,
    WPTrickedWorkers,
    active_upfront_hold_condition,
)
from horde.classes.base.worker import (
    StoredWorkerDeclaration,
    Worker,
    WorkerEligibilityInputs,
    WorkerListEntry,
    WorkerMessage,
    WorkerModel,
    WorkerPerformance,
    WorkerSuspicions,
    WorkerTemplate,
    worker_blacklist_words_clause,
    worker_model_names_clause,
)
from horde.classes.kobold import pricing
from horde.classes.kobold.processing_generation import TextProcessingGeneration
from horde.classes.kobold.waiting_prompt import TextWaitingPrompt
from horde.classes.kobold.worker import (
    TEXT_WORKER_DECLARATION_GENERATION_KEY,
    TextWorker,
    get_effective_text_worker_speed,
    text_worker_softprompt_names_clause,
)
from horde.classes.stable.interrogation import Interrogation, InterrogationForms
from horde.classes.stable.interrogation_worker import InterrogationWorker
from horde.classes.stable.processing_generation import ImageProcessingGeneration
from horde.classes.stable.waiting_prompt import ImageWaitingPrompt
from horde.classes.stable.worker import ImageWorker
from horde.consts import (
    CONTROL_STRENGTH_PARAM,
    EXTENDED_SCHEDULERS,
    FLOW_SHIFT_PARAM,
    LEGACY_IMAGE_CONTROL_TYPES,
    SIGMA_GENERATOR_SCHEDULERS,
    SOLVER_KNOB_PARAMS,
)
from horde.database.classes import FakeWPRow
from horde.database.kudos_reservations import reserve_kudos
from horde.enums import KudosAuditDetail, KudosEntryType, KudosIdempotencyKind, State
from horde.flask import SQLITE_MODE, db
from horde.horde_redis import LOCAL_CACHE_MAX_LIFETIME
from horde.horde_redis import horde_redis as hr
from horde.logger import logger
from horde.metrics import (
    kudos_transfers_completed,
    kudos_transfers_idempotent_replays,
    kudos_transfers_kudos,
    pop_query_duration,
    record_request_assignment_pressure,
    worker_availability_cache_lookups,
    worker_list_snapshot_misses,
)
from horde.model_reference import model_reference
from horde.request_scheduling import (
    ASSIGNMENT_PRESSURE_WINDOW,
    ActiveWorkerDispatch,
    AssignmentPressure,
    EligibleWorkerState,
    PrecedingArrival,
    assignment_pressure_window_is_sufficient,
    build_worker_scheduling_state,
    get_request_assignment_pressure,
)
from horde.utils import datetime_parser, hash_api_key, validate_regex
from horde.worker_pages import WorkerListSort, WorkerPageCursor, WorkerPageFilters
from horde.worker_rows import WorkerListView

ALLOW_ANONYMOUS = True
type KudosTransferResult = list[int | float | str | bool | None]
WORKER_CLASS_MAP = {
    "image": ImageWorker,
    "text": TextWorker,
    "interrogation": InterrogationWorker,
}
WP_CLASS_MAP = {
    "image": ImageWaitingPrompt,
    "text": TextWaitingPrompt,
}


CHAT_DECLARATION_REFUSALS = frozenset(
    {
        "chat_features",
        ChatLimitField.TOOLS_MAX_TEMPERATURE.value,
        "max_context_length",
        "max_length",
    },
)
"""The `TextWorker.can_generate` refusal reasons that come from the worker's chat declaration rather than from its
current state or the request's other options. For a chat request, ``max_context_length`` and ``max_length`` are the
declared chat limits, so they belong here with the declared features."""


def find_chat_declaration_gap(
    waiting_prompt: WaitingPrompt,
    refusals: Sequence[tuple[ImageWorker | TextWorker, str]],
) -> ChatImpossibleReason | None:
    """Return the declaration gap of a chat request no worker is eligible for, or None when the cause is another.

    A gap is reported only when every worker the eligibility query found was refused for its chat declaration. No
    worker at all, or a worker refused for another reason, can change without the request changing, so the client
    keeps waiting for it.

    Args:
        waiting_prompt: The request no worker is eligible for.
        refusals: Each worker the eligibility query found, with the reason ``can_generate`` refused it.

    Returns:
        The names the refused workers lack or the limits they apply, or None.
    """
    if not isinstance(waiting_prompt, TextWaitingPrompt) or not waiting_prompt.is_chat or not refusals:
        return None
    if any(reason not in CHAT_DECLARATION_REFUSALS for _, reason in refusals):
        return None
    missing_declarations: set[str] = set()
    exceeded_limits: set[str] = set()
    for worker, reason in refusals:
        if reason == "chat_features" and isinstance(worker, TextWorker):
            missing_declarations |= worker.missing_chat_declarations(waiting_prompt)
        else:
            exceeded_limits.add(reason)
    return ChatImpossibleReason(
        kind=ChatServiceGapKind.DECLARATION_GAP,
        missing_declarations=tuple(sorted(missing_declarations)),
        exceeded_limits=tuple(sorted(exceeded_limits)),
    )


@dataclass(frozen=True)
class EligibleTextWorkerProfile:
    """Represents the declarations of a worker eligible for a text request that decide which queued requests it takes.

    It holds the part of ``TextWorker.can_generate_with_eligibility_inputs`` that the stored queue entries can be
    judged against: the models, the chat opt-in and the text and chat length limits. The other gates read request
    fields the stored queue does not carry, such as the prompt, the softprompt or the chat features.
    """

    model_names: frozenset[str]
    """The models the worker serves."""
    accepts_prompt_jobs: bool
    """Whether the worker takes plain text requests."""
    max_length: int
    """The most tokens the worker generates for a plain text request."""
    max_context_length: int
    """The largest context the worker takes for a plain text request."""
    chat_model_id: str | None
    """The model the worker serves chat requests with; None when it does not take chat requests."""
    chat_max_length: int | None
    """The most tokens the worker generates for a chat request; None when it declared no chat limit."""
    chat_max_context_length: int | None
    """The largest context the worker takes for a chat request; None when it declared no chat limit."""

    @cached_property
    def serves_only_commodity_models(self) -> bool:
        """Whether every one of the worker's models is a commodity model, so that the worker may take a request
        without a model (ADR 0046).

        Performance:
            The model reference is read on the first access and the result is kept on the profile. A queue scan
            reads this once per queued request without a model, so the reference lookups do not grow with the
            queue. A profile is built for one request, so the kept result is as current as the profile's fields.
        """
        return pricing.serves_only_commodity_models(self.model_names)

    @classmethod
    def from_worker(cls, worker: TextWorker, model_names: Sequence[str]) -> "EligibleTextWorkerProfile":
        """Create the profile of an eligible worker from its row and the models the eligibility query selected."""
        accepts_chat_jobs = bool(worker.accepts_chat_jobs) and worker.chat_model_id is not None
        return cls(
            model_names=frozenset(model_names),
            accepts_prompt_jobs=bool(worker.accepts_prompt_jobs),
            max_length=int(worker.max_length),
            max_context_length=int(worker.max_context_length),
            chat_model_id=worker.chat_model_id if accepts_chat_jobs else None,
            chat_max_length=worker.chat_max_length,
            chat_max_context_length=worker.chat_max_context_length,
        )

    def to_cache_entry(self) -> dict[str, object]:
        """Return the profile as the JSON-serializable mapping the cached availability stores."""
        return {
            "models": sorted(self.model_names),
            "accepts_prompt_jobs": self.accepts_prompt_jobs,
            "max_length": self.max_length,
            "max_context_length": self.max_context_length,
            "chat_model_id": self.chat_model_id,
            "chat_max_length": self.chat_max_length,
            "chat_max_context_length": self.chat_max_context_length,
        }

    @classmethod
    def from_cache_entry(cls, cache_entry: dict[str, Any]) -> "EligibleTextWorkerProfile":
        """Parse a profile from the mapping ``to_cache_entry`` stored.

        Raises:
            KeyError: When the entry lacks a field.
        """
        return cls(
            model_names=frozenset(cache_entry["models"]),
            accepts_prompt_jobs=bool(cache_entry["accepts_prompt_jobs"]),
            max_length=int(cache_entry["max_length"]),
            max_context_length=int(cache_entry["max_context_length"]),
            chat_model_id=cache_entry["chat_model_id"],
            chat_max_length=cache_entry["chat_max_length"],
            chat_max_context_length=cache_entry["chat_max_context_length"],
        )


@dataclass(frozen=True)
class RequestWorkerAvailability:
    """Represents current worker capacity that passes the dispatch gates.

    Attributes:
        worker_count: Number of distinct eligible workers.
        thread_count: Advertised threads across those workers.
        might_stall: Cached assignment-pressure advisory for the request.
        impossible_reason: Why no worker is eligible when the cause is the workers' chat declarations; None
            otherwise.
        worker_profiles: The declarations of each eligible worker, for a text request; empty for other request
            types, whose status does not read them.
        tokens_per_second: The combined measured throughput of the eligible workers' threads, for a text request;
            0 for other request types.
    """

    worker_count: int
    thread_count: int
    might_stall: bool = False
    impossible_reason: ChatImpossibleReason | None = None
    worker_profiles: tuple[EligibleTextWorkerProfile, ...] = ()
    tokens_per_second: float = 0.0

    @property
    def is_possible(self) -> bool:
        """Return whether current compatible worker capacity exists."""

        return self.worker_count > 0


def get_anon():
    # The anonymous account is identified by User.ANONYMOUS_OAUTH_ID (id 0). Looking it
    # up by api_key("anon") never matched - anon is seeded with the api_key
    # hash of "0000000000" - so this silently returned None, disabling guards
    # such as the kudos-transfer-to-anon block. Query the canonical identifier.
    return db.session.query(User).filter_by(oauth_id=User.ANONYMOUS_OAUTH_ID).first()


# TODO: Switch this to take this node out of operation instead?
# Or maybe just delete this
def shutdown(seconds):
    if seconds > 0:
        logger.critical(f"Initiating shutdown in {seconds} seconds")
        time.sleep(seconds)


def get_top_contributor():
    top_contributor = None
    top_contributor = (
        db.session.query(User)
        .join(UserRecords)
        .filter(
            UserRecords.record_type == "CONTRIBUTION",
            UserRecords.record == "image",
        )
        .order_by(UserRecords.value.desc())
        .first()
    )
    return top_contributor


def get_active_workers(worker_type=None):
    active_workers = []
    if worker_type is None or worker_type == "image":
        active_workers += db.session.query(ImageWorker).filter(ImageWorker.last_check_in > datetime.utcnow() - timedelta(seconds=300)).all()
    if worker_type is None or worker_type == "text":
        active_workers += db.session.query(TextWorker).filter(TextWorker.last_check_in > datetime.utcnow() - timedelta(seconds=300)).all()
    if worker_type is None or worker_type == "interrogation":
        active_workers += (
            db.session.query(InterrogationWorker)
            .filter(InterrogationWorker.last_check_in > datetime.utcnow() - timedelta(seconds=300))
            .all()
        )
    return active_workers


@dataclass(frozen=True)
class TextWorkerLimits:
    """Represents the count and largest advertised limits of the online text workers serving a request's models."""

    worker_count: int
    """How many online workers serve the models. 0 when the models are not served by any online worker."""
    max_context_length: int | None
    """The largest advertised context, or None when the serving workers do not advertise one."""
    max_length: int | None
    """The largest advertised completion length, or None when the serving workers do not advertise one."""


def get_highest_text_worker_limits(
    model_names: list[str] | None = None,
    *,
    accepts_chat_jobs: bool = False,
) -> TextWorkerLimits:
    """Return the count of online text workers serving the models and their largest advertised limits, in one
    statement.

    Online means the window ``get_active_workers()`` uses: a worker that has checked in recently. A
    request grown past the context, or with a completion length above the largest one, could not be served by any
    worker and would wait until it expires.

    Args:
        model_names: The models the request accepts. When empty or omitted, every online text worker
            that accepts text jobs counts.
        accepts_chat_jobs: When true, the chat limits of the workers that serve one of the models with chat jobs
            count. Only those workers can serve a chat request, and chat jobs run under the chat limits.

    Returns:
        The count and the maxima. With two online chat workers serving ``m`` that declare 8192/2048 and 4096/1024
        as ``chat_max_context_length``/``chat_max_length``, ``accepts_chat_jobs=True`` for ``["m"]`` returns
        ``TextWorkerLimits(worker_count=2, max_context_length=8192, max_length=2048)``. Without an online worker
        it returns a count of 0 and both maxima None.
    """
    cutoff = datetime.utcnow() - timedelta(seconds=300)
    if accepts_chat_jobs:
        # MAX skips NULL declarations, so the maxima are None both for a serving worker without declared limits
        # and for models without a serving worker. The count separates the two cases.
        query = db.session.query(
            func.count(TextWorker.id),
            func.max(TextWorker.chat_max_context_length),
            func.max(TextWorker.chat_max_length),
        ).filter(
            TextWorker.last_check_in > cutoff,
            TextWorker.accepts_chat_jobs.is_(True),
        )
        if model_names:
            # A chat worker serves exactly one model, its chat_model_id.
            query = query.filter(TextWorker.chat_model_id.in_(model_names))
    else:
        query = db.session.query(
            func.count(TextWorker.id),
            func.max(TextWorker.max_context_length),
            func.max(TextWorker.max_length),
        ).filter(
            TextWorker.last_check_in > cutoff,
            TextWorker.accepts_prompt_jobs.is_(True),
        )
        if model_names:
            query = query.filter(TextWorker.models.any(WorkerModel.model.in_(model_names)))
    worker_count, max_context_length, max_length = query.one()
    return TextWorkerLimits(
        worker_count=worker_count,
        max_context_length=max_context_length,
        max_length=max_length,
    )


def get_active_workers_for_details() -> list[WorkerTemplate]:
    """Return every active worker, with every relationship read by ``get_details()`` already loaded.

    Use this instead of ``get_active_workers()`` whenever the result is serialized in bulk, as in the worker list
    snapshot and its fallback.
    """
    cutoff = datetime.utcnow() - timedelta(seconds=300)
    return _query_workers_for_details(lambda worker_class: worker_class.last_check_in > cutoff)


_LISTED_WORKER_CLASSES: tuple[type[WorkerTemplate], ...] = (ImageWorker, TextWorker, InterrogationWorker)
"""The worker classes included in the worker lists. Their rows share the ``workers`` table."""


def _query_workers_for_details(criterion: Callable[[type[WorkerTemplate]], Any]) -> list[WorkerTemplate]:
    """Return the workers of every type that match ``criterion``, with their relationships loaded in bulk.

    ``get_details(2)`` reads the owner, the owner's roles, the team, messages, kudos stats and the advertised models,
    or the forms, annotation types and performance records of an interrogation worker. A lazy load would run one
    SELECT for each relationship of each worker. With ``selectinload``, the number of SELECT statements depends only
    on the number of relationships and worker types.

    The moderator view also reports the number of suspicion rows of each worker. The query fills
    ``suspicion_count`` with a correlated count instead of loading the rows, because one worker can hold tens of
    thousands of them and building that many ORM objects costs far more than the count.

    Args:
        criterion: A function that returns the filter expression for one worker class.
    """
    matching_workers: list[WorkerTemplate] = []
    for worker_class in _LISTED_WORKER_CLASSES:
        # The subquery runs once per selected worker and counts its rows through ix_worker_suspicions_worker_id.
        # It correlates to the outer query's workers row, so a worker with three suspicion rows gets
        # suspicion_count 3 and a worker without any gets 0 (count over no rows), never None.
        suspicion_count_subquery = (
            select(func.count(WorkerSuspicions.id)).where(WorkerSuspicions.worker_id == worker_class.id).scalar_subquery()
        )
        shared_loads = [
            selectinload(worker_class.user).selectinload(User.roles),
            selectinload(worker_class.team),
            selectinload(worker_class.messages),
            selectinload(worker_class.stats),
            with_expression(worker_class.suspicion_count, suspicion_count_subquery),
        ]
        if worker_class is InterrogationWorker:
            type_specific_relationship_loads = [
                selectinload(InterrogationWorker.forms),
                selectinload(InterrogationWorker.annotation_types),
                selectinload(InterrogationWorker.performance),
            ]
        else:
            type_specific_relationship_loads = [selectinload(worker_class.models)]
        matching_workers += (
            db.session.query(worker_class)
            .filter(criterion(worker_class))
            .options(*shared_loads, *type_specific_relationship_loads)
            .all()
        )
    return matching_workers


def _worker_id_column_value(worker_id: str) -> uuid.UUID | str:
    """Convert a worker ID string to the value compared with ``workers.id``.

    Postgres stores the ID as a UUID and SQLite as its 36-character text form.

    Raises:
        ValueError: ``worker_id`` is not a UUID.
    """
    worker_uuid = uuid.UUID(worker_id)
    if SQLITE_MODE:
        return str(worker_uuid)
    return worker_uuid


def _worker_id_column_values(worker_ids: Iterable[str]) -> list[uuid.UUID | str]:
    """Return ``worker_ids`` in the form of the ``workers.id`` column, leaving out every ID that is not a UUID."""
    id_values: list[uuid.UUID | str] = []
    for worker_id in worker_ids:
        try:
            id_values.append(_worker_id_column_value(worker_id))
        except ValueError:
            logger.debug(f"Non-UUID worker_id skipped: '{worker_id}'.")
    return id_values


def get_workers_for_details_by_ids(worker_ids: Iterable[str]) -> list[WorkerTemplate]:
    """Return the workers with the given IDs, with every relationship read by ``get_details()`` already loaded.

    An ID that is not a UUID or does not belong to any worker is left out of the result.

    Args:
        worker_ids: Worker IDs in their string form.
    """
    id_values = _worker_id_column_values(worker_ids)
    if not id_values:
        return []
    return _query_workers_for_details(lambda worker_class: worker_class.id.in_(id_values))


def _serialize_snapshot_value(value: object) -> str:
    """Convert a datetime in a worker details row to ISO 8601, as the snapshot job stores it.

    Raises:
        TypeError: The value is neither a datetime nor a date, so it cannot be stored in the snapshot.
    """
    if isinstance(value, datetime | date):
        return value.isoformat()
    raise TypeError(f"Type {type(value)} not serializable")


def read_worker_list_snapshot(view: WorkerListView) -> list[dict[str, Any]]:
    """Return the details rows of every active worker for ``view``, from the cached snapshot.

    The snapshot job on the quorum node rebuilds the public and moderator views every few seconds
    (``store_worker_list``). When the snapshot is missing, the API node that serves the request rebuilds the view
    from the database. The node keeps the rebuilt list in its local Redis for ``LOCAL_CACHE_MAX_LIFETIME``, so a
    burst of reads on that node causes only one rebuild. The recovered snapshot is served within that lifetime after
    the snapshot job restarts.

    Args:
        view: Which snapshot to read. The owner view has no snapshot.

    Returns:
        Every row of the view, unfiltered, in snapshot order. The caller must not change the rows.

    Side Effects:
        Adds 1 to ``horde.workers.list.snapshot_misses`` and logs a warning when the snapshot is missing.
    """
    if not hr.horde_r:
        return [worker.get_details(view.details_privilege) for worker in get_active_workers_for_details()]
    cached_workers = hr.horde_r_get(view.snapshot_key)
    if cached_workers is not None:
        return json.loads(cached_workers, object_hook=datetime_parser)
    logger.warning(f"The {view} worker list snapshot is missing. Check the snapshot job on the quorum node.")
    worker_list_snapshot_misses.add(1, {"horde.workers.list.view": view.value})
    rebuilt_workers = [worker.get_details(view.details_privilege) for worker in get_active_workers_for_details()]
    if hr.horde_local_r:
        # A row holds datetimes when its worker has an active message, and horde_local_setex_to_json does not convert
        # datetimes. The list is therefore serialized here.
        serialized_workers = json.dumps(rebuilt_workers, default=_serialize_snapshot_value)
        hr.horde_local_r.setex(view.snapshot_key, LOCAL_CACHE_MAX_LIFETIME, serialized_workers)
    return rebuilt_workers


def get_worker_ids_after(after_worker_id: str | None, limit: int) -> list[str]:
    """Return up to ``limit`` worker IDs in ascending order, starting after ``after_worker_id``.

    Args:
        after_worker_id: The last ID of the previous chunk, or None to start from the lowest ID.
        limit: The largest number of IDs returned.

    Example:
        With workers ``1a..``, ``5c..``, ``9e..`` and ``d0..``, ``get_worker_ids_after("5c..", 2)`` returns
        ``["9e..", "d0.."]``, and ``get_worker_ids_after("d0..", 2)`` returns ``[]``.
    """
    # Every row of the workers table, whatever its worker type, so one ordered walk covers the image, text and
    # interrogation workers together.
    query = db.session.query(WorkerTemplate.id)
    if after_worker_id is not None:
        # Strictly greater, so the last worker of the previous chunk is not refreshed twice. The primary key index
        # serves both this range and the ordering below.
        query = query.filter(WorkerTemplate.id > _worker_id_column_value(after_worker_id))
    # Ascending ID order is total and stable while workers are added or removed, so a walk that resumes after any
    # ID reaches every worker that exists for the whole walk.
    worker_id_rows = query.order_by(WorkerTemplate.id).limit(limit).all()
    return [str(worker_id) for (worker_id,) in worker_id_rows]


def get_worker_ids_of_user(user_id: int) -> list[str]:
    """Return the IDs of every worker owned by the user, of every worker type."""
    worker_id_rows = db.session.query(WorkerTemplate.id).filter(WorkerTemplate.user_id == user_id).all()
    return [str(worker_id) for (worker_id,) in worker_id_rows]


WORKER_LIST_ENTRIES_WRITE_CHUNK: int = 1000
"""The most entries written or deleted by one statement of ``sync_worker_list_entries``.

An upsert binds eight values per entry, so a chunk binds 8,000, well under the 32,766 bound variables that SQLite
accepts in one statement. On the first refresh after the table is created every entry is new, and the chunk keeps
each statement near a few hundred kilobytes.
"""

_WORKER_LIST_ENTRY_COPIED_COLUMNS: tuple[str, ...] = (
    "worker_type",
    "user_id",
    "team_id",
    "lower_name",
    "uptime",
    "fulfilments",
    "kudos",
)
"""The columns of ``worker_list_entries`` that a refresh copies from ``workers``, in the order of the compared values."""


def sync_worker_list_entries() -> set[str]:
    """Bring ``worker_list_entries`` in line with the registered workers of a listed type and return their IDs.

    Two statements read the narrow columns of every listed worker and every current entry. The comparison runs in
    Python, so an unchanged worker costs no write. New and changed entries are then written with an upsert, and the
    entries whose worker is gone are deleted, in statements of at most ``WORKER_LIST_ENTRIES_WRITE_CHUNK`` entries. A
    run in which nothing changed issues only the two reads and does not commit.

    A worker deleted between the read and the upsert fails the upsert on its foreign key, and the whole run rolls
    back. The next run no longer reads that worker and writes the rest.

    Example:
        With the workers A (uptime 900) and B, and the entries of A (uptime 600) and C, a run upserts the entries of A
        with uptime 900 and of B, deletes the entry of C and returns the IDs of A and B. A second run without a change
        reads both tables, writes nothing and returns the same IDs.
    """
    listed_identities = [worker_class.__mapper__.polymorphic_identity for worker_class in _LISTED_WORKER_CLASSES]
    worker_rows = (
        db.session.query(
            WorkerTemplate.id,
            WorkerTemplate.worker_type,
            WorkerTemplate.user_id,
            WorkerTemplate.team_id,
            WorkerTemplate.name,
            WorkerTemplate.uptime,
            WorkerTemplate.fulfilments,
            WorkerTemplate.kudos,
        )
        # Only the worker types of the list. Rows of other polymorphic identities share the table but are not listed.
        .filter(WorkerTemplate.worker_type.in_(listed_identities))
        .all()
    )
    entry_rows = db.session.query(
        WorkerListEntry.worker_id,
        *(getattr(WorkerListEntry, column_name) for column_name in _WORKER_LIST_ENTRY_COPIED_COLUMNS),
    ).all()
    # The IDs and team IDs are compared as text, because Postgres returns them as UUIDs and SQLite as text.
    stored_values_by_id = {
        str(worker_id): (worker_type, user_id, _optional_text(team_id), lower_name, uptime, fulfilments, kudos)
        for worker_id, worker_type, user_id, team_id, lower_name, uptime, fulfilments, kudos in entry_rows
    }
    upserted_entries: list[dict[str, object]] = []
    for worker_id, worker_type, user_id, team_id, name, uptime, fulfilments, kudos in worker_rows:
        current_values = (worker_type, user_id, _optional_text(team_id), name.lower(), uptime, fulfilments, kudos)
        if stored_values_by_id.get(str(worker_id)) == current_values:
            continue
        upserted_entries.append(
            {
                **dict(zip(_WORKER_LIST_ENTRY_COPIED_COLUMNS, current_values, strict=True)),
                # The IDs are written as read, in the form each dialect stores, not as the compared text.
                "worker_id": worker_id,
                "team_id": team_id,
            },
        )
    registered_worker_ids = {str(worker_id) for worker_id, *_ in worker_rows}
    departed_worker_ids = [worker_id for worker_id, *_ in entry_rows if str(worker_id) not in registered_worker_ids]
    entry_table = WorkerListEntry.__table__
    insert = sqlite_insert(entry_table) if SQLITE_MODE else postgresql_insert(entry_table)
    for upserted_chunk in itertools.batched(upserted_entries, WORKER_LIST_ENTRIES_WRITE_CHUNK):
        upsert = insert.values(list(upserted_chunk))
        # An existing entry takes every copied value of its worker. A new entry is inserted as it is.
        upsert = upsert.on_conflict_do_update(
            index_elements=[entry_table.c.worker_id],
            set_={column_name: upsert.excluded[column_name] for column_name in _WORKER_LIST_ENTRY_COPIED_COLUMNS},
        )
        db.session.execute(upsert)
    for departed_chunk in itertools.batched(departed_worker_ids, WORKER_LIST_ENTRIES_WRITE_CHUNK):
        # The foreign key deletes the entry of a deleted worker on Postgres. SQLite enforces foreign keys only when
        # they are switched on, so the entries are deleted here as well.
        db.session.execute(delete(WorkerListEntry).where(WorkerListEntry.worker_id.in_(departed_chunk)))
    if upserted_entries or departed_worker_ids:
        db.session.commit()
    return registered_worker_ids


def _optional_text(column_value: object) -> str | None:
    """Return ``column_value`` as text, or None for NULL."""
    if column_value is None:
        return None
    return str(column_value)


@dataclass(frozen=True)
class RegisteredWorkerPage:
    """Represents the worker IDs of one page of registered workers, read from ``worker_list_entries``."""

    worker_ids: list[str]
    """The page's worker IDs in the requested order."""
    next_cursor: WorkerPageCursor | None
    """The position after the page's last worker, or None on the last page."""
    total: int
    """How many registered workers pass the filters, across all pages."""


def page_registered_workers(
    *,
    filters: WorkerPageFilters,
    sort: WorkerListSort,
    limit: int,
    after: WorkerPageCursor | None,
    view: WorkerListView,
    account_id: int | None = None,
    active_worker_ids: Collection[str] | None = None,
) -> RegisteredWorkerPage:
    """Return the worker IDs of one page of registered workers, active or not, with a keyset query.

    One statement reads at most ``limit + 1`` entries after ``after``, ordered by the sort column and then by worker
    ID, and counts every entry that passes the filters in a scalar subquery. The extra entry shows whether another
    page follows. The caller reads the rows of the returned IDs from the row store.

    The entries are refreshed about once a minute (see ``sync_worker_list_entries``), so a new, renamed, moved or
    deleted worker reaches its place in the list within that time.

    Args:
        filters: The filters in the request.
        sort: The order of the page.
        limit: The most worker IDs to return. The caller has already checked it against the limits.
        after: The cursor of the previous page, or None for the first page.
        view: The caller's view. In the public view, an owner filter matches only the workers of owners who made
            their workers public.
        account_id: Only workers of this account, for the owner's list. With None, the page includes the workers of
            every account.
        active_worker_ids: The IDs of the active workers, as ``read_active_worker_ids`` returns them. Only the online
            filter reads them.

    Raises:
        ValueError: ``filters.online`` is set and ``active_worker_ids`` is None.
    """
    if filters.online is not None and active_worker_ids is None:
        raise ValueError("the online filter needs the IDs of the active workers")
    active_id_values = _worker_id_column_values(active_worker_ids or ())
    if filters.online and not active_id_values:
        # No worker is online, so no entry passes the filter and the database is not asked.
        return RegisteredWorkerPage(worker_ids=[], next_cursor=None, total=0)
    sort_column = _worker_sort_column(sort)
    conditions = _registered_worker_conditions(WorkerListEntry, filters, view, account_id, active_id_values)
    # The count reads its own alias of the table, so it is not correlated with the page rows. Postgres runs it once
    # as an init plan. It does not depend on the cursor, so every page of a walk reports the size of the whole
    # filtered list.
    counted_entry = aliased(WorkerListEntry)
    total_count = (
        select(func.count())
        .select_from(counted_entry)
        .where(*_registered_worker_conditions(counted_entry, filters, view, account_id, active_id_values))
        .scalar_subquery()
    )
    page_query = select(
        WorkerListEntry.worker_id,
        sort_column.label("sort_value"),
        total_count.label("total"),
    ).where(*conditions)
    if after is not None:
        page_query = page_query.where(_after_cursor_condition(sort_column, sort, after))
    ordering = sort_column.desc() if sort.descending else sort_column.asc()
    # The ID breaks ties, so no two workers share a position and a cursor points to exactly one of them. The order
    # matches the sort index of ``worker_list_entries``, so the database reads the index from the cursor and stops
    # after the limit instead of sorting every filtered entry. The row past the limit shows whether another page
    # follows.
    page_query = page_query.order_by(ordering, WorkerListEntry.worker_id.asc()).limit(limit + 1)
    # Worked example: the entries A (uptime 900), B (uptime 300) and C (uptime 300) pass the filters, B's ID sorts
    # before C's, and the limit is 1. The first page reads the rows (A, 900, 3) and (B, 300, 3), returns the IDs [A]
    # with total 3, and the cursor holds (900, A) because B shows that another page follows. The page after (900, A)
    # reads (B, 300, 3) and (C, 300, 3), returns [B], and the cursor holds (300, B). The page after (300, B) reads
    # only (C, 300, 3), returns [C] and has no cursor. If C is deleted before that read, the page reads no rows, and
    # the separate count below returns the total 2.
    page_rows = db.session.execute(page_query).all()
    if page_rows:
        total = page_rows[0].total
    elif after is None:
        # Without a cursor, a page with no rows means that no worker passes the filters.
        total = 0
    else:
        # A cursor past the end reads no rows and therefore no count. An issued cursor points past the end only when
        # every worker after it was deleted or left the filters since the previous page, so the second statement is
        # rare.
        total = db.session.execute(select(func.count()).select_from(WorkerListEntry).where(*conditions)).scalar_one()
    returned_rows = page_rows[:limit]
    next_cursor = None
    if len(page_rows) > limit:
        last_row = returned_rows[-1]
        next_cursor = WorkerPageCursor(
            sort=sort,
            sort_value=last_row.sort_value,
            worker_id=str(last_row.worker_id),
            walk_key=filters.walk_key(view.value, account_id),
        )
    return RegisteredWorkerPage(
        worker_ids=[str(row.worker_id) for row in returned_rows],
        next_cursor=next_cursor,
        total=total,
    )


def _worker_sort_column(sort: WorkerListSort) -> ColumnElement[Any]:
    """Return the column of ``worker_list_entries`` that ``sort`` orders by."""
    if sort is WorkerListSort.NAME:
        return WorkerListEntry.lower_name
    if sort is WorkerListSort.REQUESTS_FULFILLED:
        return WorkerListEntry.fulfilments
    if sort is WorkerListSort.KUDOS_REWARDS:
        return WorkerListEntry.kudos
    return WorkerListEntry.uptime


def _after_cursor_condition(
    sort_column: ColumnElement[Any],
    sort: WorkerListSort,
    after: WorkerPageCursor,
) -> ColumnElement[bool]:
    """Return the condition that keeps only the entries strictly after ``after`` in ``sort`` order.

    Ties break by ascending ID in every order. A descending order therefore mixes directions, and a row-value
    comparison such as ``(column, id) > (value, id)`` would not express it. The condition is written as
    ``column <= value AND (column < value OR id > after_id)`` for a descending order, and mirrored for the ascending
    one. The first part is a plain range on the sort column, which the database uses as the start of the index scan.
    The OR alone does not bound the scan, so the database would read the index from its first entry and discard every
    entry before the cursor.

    Args:
        sort_column: The column that ``sort`` orders by.
        sort: The order of the page.
        after: The cursor of the previous page.
    """
    after_id = _worker_id_column_value(after.worker_id)
    if sort.descending:
        return and_(
            sort_column <= after.sort_value,
            or_(sort_column < after.sort_value, WorkerListEntry.worker_id > after_id),
        )
    return and_(
        sort_column >= after.sort_value,
        or_(sort_column > after.sort_value, WorkerListEntry.worker_id > after_id),
    )


def _registered_worker_conditions(
    entry: type[WorkerListEntry] | AliasedClass[WorkerListEntry],
    filters: WorkerPageFilters,
    view: WorkerListView,
    account_id: int | None,
    active_id_values: Sequence[uuid.UUID | str],
) -> list[ColumnElement[bool]]:
    """Return the conditions on ``entry`` for ``filters`` in ``view``.

    Args:
        entry: ``WorkerListEntry`` or an alias of it, which the conditions and their subqueries refer to.
        filters: The filters in the request.
        view: The caller's view.
        account_id: Only workers of this account, or None for every account.
        active_id_values: The IDs of the active workers in the form of the ID column.
    """
    identities_by_type = {worker_class.wtype: worker_class.__mapper__.polymorphic_identity for worker_class in _LISTED_WORKER_CLASSES}
    conditions: list[ColumnElement[bool]] = []
    if account_id is not None:
        conditions.append(entry.user_id == account_id)
    if filters.worker_type is not None:
        conditions.append(entry.worker_type == identities_by_type[filters.worker_type])
    if filters.team_id is not None:
        team_id: uuid.UUID | str = uuid.UUID(filters.team_id)
        conditions.append(entry.team_id == (str(team_id) if SQLITE_MODE else team_id))
    if filters.owner_id is not None:
        conditions.append(entry.user_id == filters.owner_id)
        if view is WorkerListView.PUBLIC:
            # The public view shows a worker's owner only when the owner made their workers public. Matching the
            # workers of a private owner would reveal which workers are theirs, and the total alone how many, so the
            # filter matches no worker of a private owner. The flag is read from users, so a change applies at once.
            public_owner = select(User.id).where(User.id == entry.user_id, User.public_workers.is_(True))
            conditions.append(public_owner.exists())
    if filters.model is not None:
        # The models stay on worker_models, which the worker's pop keeps current, so the filter needs no refresh.
        advertised_model = select(WorkerModel.id).where(
            WorkerModel.worker_id == entry.worker_id,
            WorkerModel.model == filters.model,
        )
        conditions.append(advertised_model.exists())
    if filters.name_contains is not None:
        # Both sides are lower-cased with str.lower(). autoescape matches "%" and "_" in the text as plain
        # characters, where a LIKE pattern would read them as wildcards.
        conditions.append(entry.lower_name.contains(filters.name_contains.lower(), autoescape=True))
    if filters.online is True:
        conditions.append(entry.worker_id.in_(active_id_values))
    elif filters.online is False and active_id_values:
        # Without any active worker every worker is offline, and the condition is left out.
        conditions.append(entry.worker_id.not_in(active_id_values))
    return conditions


ACTIVE_WORKER_COUNT_LIFETIME = timedelta(seconds=300)
"""How long a count of active workers is served from the cache.

The count covers the workers that checked in within the same span, and it changes slowly compared with how often it
is read.
"""


@dataclass(frozen=True)
class ActiveWorkerCount:
    """Represents how many workers of one type checked in recently, and when they were counted."""

    workers: int
    """The number of workers."""
    threads: int
    """The number of threads declared by those workers."""
    observed_at: datetime
    """The UTC time of the count. A count served from the cache keeps the time at which it was made."""


def count_active_workers(worker_class="image"):
    active_worker_count = get_active_worker_count(worker_class)
    return active_worker_count.workers, active_worker_count.threads


def get_active_worker_count(worker_class: str = "image") -> ActiveWorkerCount:
    """Return the number of active workers of one type, with the time of the count.

    Args:
        worker_class: The worker type: ``image``, ``text`` or ``interrogation``.

    Returns:
        The cached count while one exists, otherwise a new count. A count without any worker or thread is not cached.
    """
    # The name has a version because a reader of the unversioned name requires an entry of two elements, and this
    # entry has three.
    cache_name = f"count_active_workers_v2_{worker_class}"
    worker_cache = hr.horde_r_get_json(cache_name)
    if worker_cache:
        cached_workers, cached_threads, cached_observed_at = worker_cache
        return ActiveWorkerCount(
            workers=cached_workers,
            threads=cached_threads,
            observed_at=datetime.fromisoformat(cached_observed_at),
        )
    observed_at = datetime.now(UTC)
    WorkerClass = ImageWorker
    if worker_class == "interrogation":
        WorkerClass = InterrogationWorker
    if worker_class == "text":
        WorkerClass = TextWorker
    active_workers = db.session.query(WorkerClass).filter(WorkerClass.last_check_in > datetime.utcnow() - timedelta(seconds=300)).count()
    active_workers_threads = (
        db.session.query(func.sum(WorkerClass.threads).label("threads"))
        .filter(WorkerClass.last_check_in > datetime.utcnow() - timedelta(seconds=300))
        .first()
    )
    # logger.debug([worker_class,active_workers,active_workers_threads.threads])
    if active_workers and active_workers_threads.threads:
        hr.horde_r_setex_json(
            cache_name,
            ACTIVE_WORKER_COUNT_LIFETIME,
            [
                active_workers,
                active_workers_threads.threads,
                observed_at.isoformat(),
            ],
        )
        return ActiveWorkerCount(
            workers=active_workers,
            threads=active_workers_threads.threads,
            observed_at=observed_at,
        )
    return ActiveWorkerCount(
        workers=0,
        threads=0,
        observed_at=observed_at,
    )


def count_workers_on_ip(ip_addr):
    return db.session.query(ImageWorker).filter_by(ipaddr=ip_addr).count()


def count_workers_in_ipaddr(ipaddr):
    return count_workers_on_ip(ipaddr)


def get_total_usage():
    totals = {
        hv.thing_names["image"]: 0,
        hv.thing_names["text"]: 0,
        "image_fulfilments": 0,
        "text_fulfilments": 0,
    }
    result = db.session.query(
        func.sum(ImageWorker.contributions).label("contributions"),
        func.sum(ImageWorker.fulfilments).label("fulfilments"),
    ).first()
    if result:
        totals[hv.thing_names["image"]] = result.contributions if result.contributions else 0
        totals["image_fulfilments"] = result.fulfilments if result.fulfilments else 0
    result = db.session.query(
        func.sum(TextWorker.contributions).label("contributions"),
        func.sum(TextWorker.fulfilments).label("fulfilments"),
    ).first()
    if result:
        totals[hv.thing_names["text"]] = result.contributions if result.contributions else 0
        totals["text_fulfilments"] = result.fulfilments if result.fulfilments else 0
    form_result = result = db.session.query(func.sum(InterrogationWorker.fulfilments).label("forms")).first()
    if form_result:
        totals["forms"] = result.forms if result.forms else 0
    return totals


# PostgreSQL ``integer`` (int4) upper bound. A user id larger than this reaches
# the driver and raises NumericValueOutOfRange (a 500 that also aborts the
# transaction), so out-of-range ids from path params are treated as "not found".
_PG_INT4_MAX = 2147483647


def _coerce_user_id(value):
    """Return ``value`` as an int4-representable user id, or None if it cannot be
    (unparseable, negative, or out of range). Guards id-based user lookups
    against hostile path params before they reach an integer column."""
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        return None
    if not (0 <= coerced <= _PG_INT4_MAX):
        return None
    return coerced


def find_user_by_oauth_id(oauth_id):
    if oauth_id == User.ANONYMOUS_OAUTH_ID and not ALLOW_ANONYMOUS:
        return None
    return db.session.query(User).filter_by(oauth_id=oauth_id).first()


def find_user_by_username(username):
    ulist = username.split("#")
    user_id = _coerce_user_id(ulist[-1])
    if user_id is None:
        return None
    if user_id == 0 and not ALLOW_ANONYMOUS:
        return None
    # This approach handles someone cheekily putting # in their username
    return db.session.query(User).filter_by(id=user_id).filter(~User.is_wiped).first()


def find_user_by_id(user_id):
    user_id = _coerce_user_id(user_id)
    if user_id is None:
        return None
    if user_id == 0 and not ALLOW_ANONYMOUS:
        return None
    return db.session.query(User).filter_by(id=user_id).filter(~User.is_wiped).first()


def find_user_by_contact(contact):
    # Counting the same query separately doubles the work for a lookup that only
    # needs to know whether more than one row matched, so fetch two rows instead.
    matched_users = db.session.query(User).filter_by(contact=contact).filter(~User.is_wiped).limit(2).all()
    if len(matched_users) == 0:
        return None
    selected_user = matched_users[0]
    if len(matched_users) > 1:
        logger.warning(f"Multiple users found with the same contact {contact}! Returning first found {selected_user.id}")
    return selected_user


def find_user_by_api_key(api_key):
    if api_key == 0000000000 and not ALLOW_ANONYMOUS:
        return None
    user = db.session.query(User).filter_by(api_key=hash_api_key(api_key)).filter(~User.is_wiped).first()
    return user


def find_sharedkey(shared_key):
    try:
        sharedkey_uuid = uuid.UUID(shared_key)
    except ValueError:
        return None
    if SQLITE_MODE:
        sharedkey_uuid = str(sharedkey_uuid)
    sharedkey = db.session.query(UserSharedKey).filter(UserSharedKey.id == shared_key).first()
    return sharedkey


def find_worker_by_name(worker_name, worker_class=ImageWorker):
    worker = db.session.query(worker_class).filter_by(name=worker_name).first()
    return worker


def find_image_worker_by_name(worker_name: str) -> tuple[ImageWorker, StoredWorkerDeclaration] | None:
    """Return the image worker with this name and its stored declaration, selected in one statement.

    The names are selected as an aggregate with the worker row, as in the availability query, so a pop
    compares its declaration and judges candidates without reading the Redis model cache. On a host where the local
    Redis does not hold the cache, that read is a round trip to the shared Redis.

    Args:
        worker_name: The worker's name.

    Returns:
        The worker and its stored declaration, or None when no image worker has the name.
    """
    worker_row = (
        db.session.query(ImageWorker, worker_model_names_clause().label("model_names")).filter(ImageWorker.name == worker_name).first()
    )
    if worker_row is None:
        return None
    worker, model_names = worker_row
    # The Postgres aggregate over no rows is NULL.
    return worker, StoredWorkerDeclaration(models=tuple(model_names or ()), softprompts=())


def find_text_worker_by_name(worker_name: str) -> tuple[TextWorker, StoredWorkerDeclaration] | None:
    """Return the text worker with this name and its stored declaration, selected in one statement.

    See [`find_image_worker_by_name`][horde.database.functions.find_image_worker_by_name].

    Args:
        worker_name: The worker's name.

    Returns:
        The worker and its stored declaration, or None when no text worker has the name.
    """
    worker_row = (
        db.session.query(
            TextWorker,
            worker_model_names_clause().label("model_names"),
            text_worker_softprompt_names_clause().label("softprompt_names"),
        )
        .filter(TextWorker.name == worker_name)
        .first()
    )
    if worker_row is None:
        return None
    worker, model_names, softprompt_names = worker_row
    # The Postgres aggregate over no rows is NULL.
    return worker, StoredWorkerDeclaration(models=tuple(model_names or ()), softprompts=tuple(softprompt_names or ()))


def find_worker_id_by_name(worker_name):
    for worker_class in [ImageWorker, TextWorker, InterrogationWorker]:
        worker_id = db.session.query(worker_class.id).filter_by(name=worker_name).first()
        if worker_id:
            return worker_id


def worker_name_exists(worker_name):
    for worker_class in [ImageWorker, TextWorker, InterrogationWorker]:
        worker = db.session.query(worker_class).filter_by(name=worker_name).count()
        if worker:
            return True
    return False


WORKER_REGISTRATION_LOCK_NAMESPACE = 0x574B5247  # "WKRG"


def acquire_worker_registration_lock(user_id: int) -> None:
    """Serialize new-worker registration for one user until the current transaction ends.

    The worker limits count the user's workers before the insert, so two concurrent pops that each register a new
    name would both pass them without this lock.
    """
    if SQLITE_MODE:
        return
    db.session.execute(select(func.pg_advisory_xact_lock(WORKER_REGISTRATION_LOCK_NAMESPACE, user_id))).scalar_one()


def find_worker_by_id(worker_id):
    try:
        worker_uuid = uuid.UUID(worker_id)
    except ValueError:
        logger.debug(f"Non-UUID worker_id sent: '{worker_id}'.")
        return None
    if SQLITE_MODE:
        worker_uuid = str(worker_uuid)
    worker = db.session.query(ImageWorker).filter_by(id=worker_uuid).first()
    if not worker:
        worker = db.session.query(TextWorker).filter_by(id=worker_uuid).first()
    if not worker:
        worker = db.session.query(InterrogationWorker).filter_by(id=worker_uuid).first()
    return worker


def find_worker_owner_id(worker_id: str) -> int | None:
    """Return the ID of the account that owns a worker, reading only that column.

    Every worker type shares the ``workers`` table, so one SELECT covers them all without loading the worker.

    Args:
        worker_id: The worker's UUID as a string.

    Returns:
        The owning account's ID, or None when the ID is not a UUID or no worker has it.
    """
    try:
        worker_uuid = uuid.UUID(worker_id)
    except ValueError:
        logger.debug(f"Non-UUID worker_id sent: '{worker_id}'.")
        return None
    if SQLITE_MODE:
        worker_uuid = str(worker_uuid)
    return db.session.query(WorkerTemplate.user_id).filter(WorkerTemplate.id == worker_uuid).scalar()


def worker_exists(worker_id):
    try:
        worker_uuid = uuid.UUID(worker_id)
    except ValueError:
        logger.debug(f"Non-UUID worker_id sent: '{worker_id}'.")
        return None
    if SQLITE_MODE:
        worker_uuid = str(worker_uuid)
    wc = db.session.query(ImageWorker).filter_by(id=worker_uuid).count()
    if not wc:
        wc = db.session.query(TextWorker).filter_by(id=worker_uuid).count()
    if not wc:
        wc = db.session.query(InterrogationWorker).filter_by(id=worker_uuid).count()
    return wc


def workers_exist(worker_ids):
    """Given a list of worker_id strings, return the set of IDs that do NOT exist."""
    valid_uuids = {}
    invalid_ids = set()
    for wid in worker_ids:
        try:
            valid_uuids[wid] = uuid.UUID(wid)
        except ValueError:
            invalid_ids.add(wid)
    if not valid_uuids:
        return invalid_ids
    uuid_values = list(valid_uuids.values())
    if SQLITE_MODE:
        uuid_values = [str(u) for u in uuid_values]
    # Single query across all worker types using the polymorphic base
    from horde.classes.base.worker import Worker

    found_ids = {row[0] for row in db.session.query(Worker.id).filter(Worker.id.in_(uuid_values)).all()}
    if SQLITE_MODE:
        found_id_strs = {str(fid) for fid in found_ids}
        missing = {wid for wid, uid in valid_uuids.items() if str(uid) not in found_id_strs}
    else:
        missing = {wid for wid, uid in valid_uuids.items() if uid not in found_ids}
    return missing | invalid_ids


MODEL_ETA_NO_CAPACITY = 10000
"""The eta reported when a model's queue has no way to clear: no workers, or no known speed at all."""


def compute_model_eta(
    things_queued: float,
    jobs_queued: int,
    worker_count: int,
    model_avg_perf: float,
    global_avg_perf: float,
) -> int:
    """Return the estimated seconds for one model's queue to clear.

    Pure arithmetic on values the caller already holds, so it does no DB or Redis work.

    A model's threads only parallelize across the jobs actually queued for it, so the
    thread count is clamped to the queued job count. Without that clamp a model with far
    more idle threads than demand reports an eta far below the time a single job takes.
    This mirrors the request-level clamp in ``WaitingPrompt.get_status``.

    A model that has served too little to have its own recorded average would otherwise
    report the no-capacity sentinel while workers are sitting ready for it, so the
    horde-wide average for that model's type stands in. Both rates are raw things per
    second per thread, so they are directly interchangeable here.
    """
    if model_queue_cannot_clear(
        things_queued=things_queued,
        jobs_queued=jobs_queued,
        worker_count=worker_count,
        model_avg_perf=model_avg_perf,
        global_avg_perf=global_avg_perf,
    ):
        return MODEL_ETA_NO_CAPACITY
    if things_queued <= 0 or jobs_queued <= 0:
        return 0
    perf = model_avg_perf if model_avg_perf > 0 else global_avg_perf
    return int(things_queued / (min(worker_count, jobs_queued) * perf))


def model_queue_cannot_clear(
    *,
    things_queued: float,
    jobs_queued: int,
    worker_count: int,
    model_avg_perf: float,
    global_avg_perf: float,
) -> bool:
    """Return whether one model's queue cannot be cleared.

    The eta reports this case as ``MODEL_ETA_NO_CAPACITY``, a number that a long queue can also reach, so the models
    list reports it as a separate flag as well.

    Args:
        things_queued: The work queued for the model.
        jobs_queued: The jobs queued for the model.
        worker_count: The threads that serve the model.
        model_avg_perf: The model's recorded average speed, or 0 without one.
        global_avg_perf: The average speed of the model's type, or 0 without one.

    Returns:
        True when the model is not served by any thread, or when work is queued and a speed is not known for it.
    """
    if worker_count <= 0:
        return True
    has_queued_work = things_queued > 0 and jobs_queued > 0
    has_known_speed = model_avg_perf > 0 or global_avg_perf > 0
    return has_queued_work and not has_known_speed


def get_available_models(filter_model_name: str = None):
    models_dict = {}
    available_worker_models = None

    if filter_model_name is not None:
        # Decode the filter_model_name from URL encoding
        # e.g., `aphrodite%2FNeverSleep%2FNoromaid-13b-v0.3` will become `aphrodite/NeverSleep/Noromaid-13b-v0.3`.
        filter_model_name = urllib.parse.unquote(filter_model_name)

    # Fetched once for every model rather than per model: each per-model lookup is two queries.
    model_avg_performances = stats.get_model_avgs()

    for model_type, worker_class, wp_class, procgen_class in [
        ("image", ImageWorker, ImageWaitingPrompt, ImageProcessingGeneration),
        ("text", TextWorker, TextWaitingPrompt, TextProcessingGeneration),
    ]:
        # To avoid abuse, when looking for filtered model names, we are searching only in known models and specials
        if (
            filter_model_name
            and filter_model_name not in model_reference.stable_diffusion_names
            and filter_model_name not in model_reference.testing_models
            and filter_model_name not in model_reference.text_model_names
            and "horde_special" not in filter_model_name
        ):
            continue
        # If we're doing a filter, and we've already found the model type, we don't want to look in other worker versions.
        # The row exists once a worker serves the model or a request of the earlier type queues it, and a later type
        # would overwrite that row's queue with an empty one.
        if filter_model_name and filter_model_name in models_dict:
            continue
        counted_threads = worker_class.threads
        counted_worker_id = worker_class.id
        if worker_class is TextWorker:
            # A chat-only worker cannot serve a text request, so its threads are left out of the text count. Its model
            # still gets a row, with count 0 when no other worker serves it, because the chat listing is filtered
            # from these rows and reports the chat workers itself.
            counted_threads = case((TextWorker.accepts_prompt_jobs.is_(True), TextWorker.threads), else_=0)
            # count() skips the NULL of a chat-only worker, so the worker count leaves those workers out as well.
            counted_worker_id = case((TextWorker.accepts_prompt_jobs.is_(True), TextWorker.id), else_=None)
        available_worker_models = (
            db.session.query(
                WorkerModel.model,
                func.sum(counted_threads).label("total_threads"),
                func.count(distinct(counted_worker_id)).label("total_workers"),
                # worker_class.id.label('worker_id') # TODO: make the query return a list or workers serving this model?
            )
            .join(
                worker_class,
            )
            .filter(
                worker_class.last_check_in > datetime.utcnow() - timedelta(seconds=300),
                worker_class.maintenance.is_(False),
            )
        )
        if filter_model_name:
            available_worker_models = available_worker_models.filter(WorkerModel.model == filter_model_name)
        available_worker_models = available_worker_models.group_by(WorkerModel.model).all()
        # logger.debug(available_worker_models)
        for model_row in available_worker_models:
            model_name = model_row.model
            # We don't want to publicly display special models
            if not filter_model_name and "horde_special" in model_name:
                continue
            models_dict[model_name] = {}
            models_dict[model_name]["name"] = model_name
            models_dict[model_name]["count"] = model_row.total_threads
            models_dict[model_name]["worker_count"] = model_row.total_workers
            models_dict[model_name]["type"] = model_type

            models_dict[model_name]["queued"] = 0
            models_dict[model_name]["queued_exclusive"] = 0
            models_dict[model_name]["jobs"] = 0
            models_dict[model_name]["eta"] = 0
            models_dict[model_name]["no_capacity"] = model_row.total_threads <= 0
            models_dict[model_name]["performance"] = model_avg_performances.get(model_name, 0)
            models_dict[model_name]["workers"] = []

        # A queued model without a worker gets a row only when it is listed in the reference of its type, so a
        # request for an invented model name cannot add a row.
        known_model_names_by_type = {
            "image": model_reference.stable_diffusion_names,
            "text": model_reference.text_model_names,
        }
        known_models = {filter_model_name} if filter_model_name else known_model_names_by_type[model_type]
        queued_models_query = db.session.query(WPModels.model).join(wp_class).filter(wp_class.n > 0)
        if filter_model_name:
            queued_models_query = queued_models_query.filter(WPModels.model == filter_model_name)
        # The reference and the served models can each hold thousands of names, and the queue lists few distinct
        # models. The names are therefore matched here and not in SQL.
        ophan_model_names = [
            queued_model_row.model
            for queued_model_row in queued_models_query.group_by(WPModels.model).all()
            if queued_model_row.model not in models_dict and queued_model_row.model in known_models
        ]
        for model_name in ophan_model_names:
            models_dict[model_name] = {}
            models_dict[model_name]["name"] = model_name
            models_dict[model_name]["count"] = 0
            models_dict[model_name]["worker_count"] = 0
            models_dict[model_name]["queued"] = 0
            models_dict[model_name]["queued_exclusive"] = 0
            models_dict[model_name]["jobs"] = 0
            models_dict[model_name]["type"] = model_type
            models_dict[model_name]["eta"] = 0
            models_dict[model_name]["no_capacity"] = True
            models_dict[model_name]["performance"] = model_avg_performances.get(model_name, 0)
            models_dict[model_name]["workers"] = []
        if filter_model_name:
            things_per_model, jobs_per_model, exclusive_things_per_model = count_things_for_specific_model(
                wp_class,
                procgen_class,
                filter_model_name,
            )
        else:
            things_per_model, jobs_per_model, exclusive_things_per_model = count_things_per_model(wp_class)
        # Fetched once per model type rather than per model: it is the same value for every
        # model of that type and each call can reach Redis.
        global_avg_perf = get_request_avg(model_type)
        # If we request a lite_dict, we only want worker count per model and a dict format
        for model_name in things_per_model:
            # This shouldn't happen, but I'm checking anyway
            if model_name not in models_dict:
                # logger.debug(f"Tried to match non-existent wp model {model_name} to worker models. Skipping.")
                continue
            models_dict[model_name]["queued"] = things_per_model[model_name]
            models_dict[model_name]["queued_exclusive"] = exclusive_things_per_model.get(model_name, 0)
            models_dict[model_name]["jobs"] = jobs_per_model[model_name]
            models_dict[model_name]["eta"] = compute_model_eta(
                things_queued=things_per_model[model_name],
                jobs_queued=jobs_per_model[model_name],
                worker_count=models_dict[model_name]["count"],
                model_avg_perf=models_dict[model_name]["performance"],
                global_avg_perf=global_avg_perf,
            )
            models_dict[model_name]["no_capacity"] = model_queue_cannot_clear(
                things_queued=things_per_model[model_name],
                jobs_queued=jobs_per_model[model_name],
                worker_count=models_dict[model_name]["count"],
                model_avg_perf=models_dict[model_name]["performance"],
                global_avg_perf=global_avg_perf,
            )
    return list(models_dict.values())


def retrieve_available_models(model_type=None, min_count=None, max_count=None, model_state="known"):
    """Retrieves model details from Redis cache, or from DB if cache is unavailable"""
    if hr.horde_r is None:
        return get_available_models()
    model_cache = hr.horde_r_get("models_cache")
    try:
        models_ret = json.loads(model_cache)
    except TypeError:
        logger.error(f"Model cache could not be loaded: {model_cache}")
        return []
    if models_ret is None:
        models_ret = get_available_models()
    if model_type is not None:
        models_ret = [md for md in models_ret if md.get("type", "image") == model_type]
    if min_count is not None:
        models_ret = [md for md in models_ret if md["count"] >= min_count]
    if max_count is not None:
        models_ret = [md for md in models_ret if md["count"] <= max_count]

    def check_model_state(model_name):
        if model_type is None:
            return True
        model_check = model_reference.is_known_image_model
        if model_type == "text":
            model_check = model_reference.is_known_text_model
        if model_state == "known" and model_check(model_name):
            return True
        if model_state == "custom" and not model_check(model_name):
            return True
        if model_state == "all":
            return True
        return False

    models_ret = [md for md in models_ret if check_model_state(md["name"])]

    return models_ret


def _transfer_key_amount(amount: float) -> Decimal:
    """Return the transfer amount as ``kudos_idempotency_keys.amount`` stores it, rounded to cents as PostgreSQL rounds."""
    return Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _is_same_transfer(prior_key: KudosIdempotencyKey, *, source_user: User, dest_user: User, amount: float) -> bool:
    """Return whether a retry repeats the parties and amount the key recorded."""
    return (
        prior_key.source_user_id == source_user.id
        and prior_key.dest_user_id == dest_user.id
        and prior_key.amount == _transfer_key_amount(amount)
    )


def transfer_kudos(
    source_user: User,
    dest_user: User,
    amount: float,
    idempotency_key: str | None = None,
) -> KudosTransferResult:
    """Move kudos from one account to another, and record the transfer metrics.

    A transfer between linked accounts is not refused. It is reported for review by
    ``account_links.report_linked_transfer``. An idempotent replay is not counted or reported again.

    Args:
        source_user: The sender.
        dest_user: The receiver.
        amount: The kudos to move.
        idempotency_key: A client key that makes a retried transfer return the first result.

    Returns:
        The kudos moved, a message, the return code of a refusal or None, and on success whether the call replayed an
        earlier transfer.
    """
    reverse_transfer = hr.horde_r_get(f"kudos_transfer_{dest_user.id}-{source_user.id}")
    if reverse_transfer:
        return [
            0,
            "This user transferred kudos to you very recently. Please wait at least 1 minute.",
            "TooFastKudosTransfers",
        ]
    if source_user.is_suspicious():
        return [
            0,
            "Something went wrong when sending kudos. Please contact the mods.",
            "FaultWhenKudosSending",
        ]
    if source_user.flagged:
        return [
            0,
            "The target account has been flagged for suspicious activity and tranferring kudos to them is blocked.",
            "SourceAccountFlagged",
        ]
    if source_user.education:
        return [
            0,
            "Education accounts cannot transfer kudos away",
            "EducationCannotSendKudos",
        ]
    if dest_user.is_suspicious():
        return [
            0,
            "Something went wrong when receiving kudos. Please contact the mods.",
            "FaultWhenKudosReceiving",
        ]
    if dest_user.flagged:
        return [0, "Your account has been flagged for suspicious activity. Please contact the mods.", "TargetAccountFlagged"]
    if dest_user.deleted:
        return [0, "This destination account has been scheduled for deletion and is disabled", "DeletedUser"]
    if source_user.deleted:
        return [0, "This source account has been scheduled for deletion and is disabled", "DeletedUser"]
    if amount < 0:
        return [0, "Nice try...", "NegativeKudosTransfer"]
    if amount == 0:
        return [0, "Transfer amount must be positive.", "InvalidKudosTransferAmount"]
    transfer_type = "gifted"
    if dest_user.education:
        transfer_type = "donated"
    # The payer hold, audit row, debit, and credit are one transaction.  The
    # reservation serializes only this payer; it is consumed inline when the
    # projection owns writes and at fold time when the applier does.
    scoped_retry_key = None if idempotency_key is None else f"transfer:{source_user.id}:{idempotency_key}"
    with kudos_event(idempotency_key=scoped_retry_key) as event:
        # Keys expire with the online window, so a retry after expiry is a new transfer.
        prior_key = db.session.get(KudosIdempotencyKey, event.event_id)
        if prior_key is not None:
            if not _is_same_transfer(prior_key, source_user=source_user, dest_user=dest_user, amount=amount):
                return [0, "Idempotency key was already used with different transfer parameters.", "IdempotencyKeyConflict"]
            kudos_transfers_idempotent_replays.add(1)
            return [amount, "OK", None, True]
        reservation = reserve_kudos(
            source_user,
            amount,
            business_id=f"transfer:{source_user.id}:{event.event_id}",
            event_id=event.event_id,
        )
        if reservation is None:
            db.session.rollback()
            return [0, "Not enough kudos.", "KudosTransferNotEnough"]
        # The payer lock acquired by reserve_kudos closes the concurrent retry
        # race between the optimistic check above and the first commit.
        prior_key = db.session.get(KudosIdempotencyKey, event.event_id, populate_existing=True)
        if prior_key is not None:
            same_request = _is_same_transfer(prior_key, source_user=source_user, dest_user=dest_user, amount=amount)
            db.session.rollback()
            if not same_request:
                return [0, "Idempotency key was already used with different transfer parameters.", "IdempotencyKeyConflict"]
            kudos_transfers_idempotent_replays.add(1)
            return [amount, "OK", None, True]
        transfer_log = KudosTransferLog(
            source_id=source_user.id,
            dest_id=dest_user.id,
            kudos=amount,
        )
        db.session.add(transfer_log)
        source_user.modify_kudos(
            -amount,
            transfer_type,
            commit=False,
            entry_type=KudosEntryType.TRANSFER,
            detail={KudosAuditDetail.RESERVATION_ID: reservation.business_id},
        )
        dest_user.modify_kudos(amount, "received", commit=False, entry_type=KudosEntryType.TRANSFER)
        # Only a client-supplied key can be retried, so only those transfers record an outcome.
        if scoped_retry_key is not None:
            db.session.add(
                KudosIdempotencyKey(
                    event_id=event.event_id,
                    kind=KudosIdempotencyKind.TRANSFER,
                    source_user_id=source_user.id,
                    dest_user_id=dest_user.id,
                    amount=_transfer_key_amount(amount),
                    outcome="OK",
                ),
            )
        db.session.commit()
    hr.horde_r_setex(f"kudos_transfer_{source_user.id}-{dest_user.id}", timedelta(seconds=60), 1)
    logger.info(f"{source_user.get_unique_alias()} transfered {amount} kudos to {dest_user.get_unique_alias()}")
    # Assessed after the commit, so a refused transfer or an idempotent replay does not query the account links.
    link_assessment = assess_linked_transfer(source_user, dest_user)
    transfer_attributes = {"horde.transfer_type": transfer_type, "horde.link_status": link_assessment.status.value}
    kudos_transfers_completed.add(1, transfer_attributes)
    kudos_transfers_kudos.add(amount, transfer_attributes)
    report_linked_transfer(link_assessment, source_user, dest_user, policy=AccountLinkPolicy.KUDOS_TRANSFER, amount=amount)
    return [amount, "OK", None, False]


def transfer_kudos_to_username(
    source_user: User,
    dest_username: str,
    amount: float,
    idempotency_key: str | None = None,
) -> KudosTransferResult:
    dest_user = find_user_by_username(dest_username)
    shared_key = None
    if not dest_user:
        shared_key = find_sharedkey(dest_username)
        if not shared_key:
            return [0, "Invalid target username.", "InvalidTargetUsername"]
        if shared_key.is_expired():
            return [0, "This shared key has expired", "SharedKeyExpired"]
        dest_user = shared_key.user
    if dest_user == get_anon():
        return [0, "Tried to burn kudos via sending to Anonymous. Assuming PEBKAC and aborting.", "KudosTransferToAnon"]
    if dest_user == source_user:
        return [0, "Cannot send kudos to yourself, ya monkey!", "KudosTransferToSelf"]
    kudos = transfer_kudos(source_user, dest_user, amount, idempotency_key=idempotency_key)
    replayed = len(kudos) > 3 and kudos[3]
    if kudos[0] > 0 and not replayed and shared_key is not None and shared_key.kudos != -1:
        shared_key.kudos += kudos[0]
        db.session.commit()
    return kudos


def transfer_kudos_from_apikey_to_username(
    source_api_key: str,
    dest_username: str,
    amount: float,
    idempotency_key: str | None = None,
) -> KudosTransferResult:
    source_user = find_user_by_api_key(source_api_key)
    if not source_user:
        return [0, "Invalid API Key.", "InvalidAPIKey"]
    if source_user == get_anon():
        return [0, "You cannot transfer Kudos from Anonymous, smart-ass.", "KudosTransferFromAnon"]
    kudos = transfer_kudos_to_username(source_user, dest_username, amount, idempotency_key=idempotency_key)
    return kudos


# Should be overriden
def convert_things_to_kudos(things, **kwargs):
    # The baseline for a standard generation of 512x512, 50 steps is 10 kudos
    kudos = round(things, 2)
    return kudos


def count_waiting_requests(user, models=None, request_type="image", proxied_account=None):
    with logfire.span("horde.db.count_waiting_requests", request_type=request_type, model_count=len(models) if models else 0):
        return _count_waiting_requests(user, models, request_type, proxied_account)


def _count_waiting_requests(user, models=None, request_type="image", proxied_account=None):
    """Return how many of the user's jobs count toward the user's concurrency limit.

    A request counts while it is in the live queue: activated, not faulted, and with jobs left to assign. A request
    that is still being admitted does not count, so a failed or abandoned admission does not use one of the user's
    slots. Admissions that run at the same moment are not in each other's counts, so together they can exceed the
    limit by the number of them that overlap. The rate limits on the generate routes bound that number.

    Args:
        user: The user whose requests are counted.
        models: When given, only requests that list one of these models count.
        request_type: "image" or "text".
        proxied_account: When given, only the user's requests with this ``proxied_account`` count.

    Returns:
        The sum of the jobs left to assign over the counted requests.
    """
    wp_class = ImageWaitingPrompt
    if request_type == "text":
        wp_class = TextWaitingPrompt

    subject_conditions = [wp_class.user_id == user.id]
    if proxied_account is not None:
        # Another service's request can have the same ID when this user's style paid for it.
        subject_conditions += [wp_class.proxied_account == proxied_account, wp_class.service_user_id.is_(None)]

    if not models:
        models = []
    if len(models):
        known_model_query = (
            db.session.query(func.sum(wp_class.n))
            .select_from(
                WPModels,
            )
            .join(wp_class, WPModels.wp_id == wp_class.id)
            .filter(
                WPModels.model.in_(models),
                *subject_conditions,
                wp_class.live_queue_condition(),
            )
            .scalar()
        )
        if known_model_query is None:
            return 0
        logger.debug(known_model_query)
        return known_model_query
    else:
        unknown_model_query = (
            db.session.query(func.sum(wp_class.n))
            .filter(
                *subject_conditions,
                wp_class.live_queue_condition(),
            )
            .scalar()
        )
        if unknown_model_query is None:
            return 0
        return unknown_model_query


def count_waiting_interrogations(user):
    found_i_forms = (
        db.session.query(InterrogationForms.state, Interrogation.user_id)
        .join(Interrogation)
        .filter(
            Interrogation.user_id == user.id,
            or_(
                InterrogationForms.state == State.WAITING,
                InterrogationForms.state == State.PROCESSING,
            ),
        )
    )
    return found_i_forms.count()

    # for wp in db.session.query(ImageWaitingPrompt).all():  # TODO this can likely be improved
    #     model_names = wp.get_model_names()
    #     #logger.warning(datetime.utcnow())
    #     if wp.user == user and not wp.is_completed():
    #         #logger.warning(datetime.utcnow())
    #         # If we pass a list of models, we want to count only the WP for these particular models.
    #         if len(models) > 0:
    #             matching_model = False
    #             for model in models:
    #                 if model in model_names:
    #                     #logger.warning(datetime.utcnow())
    #                     matching_model = True
    #                     break
    #             if not matching_model:
    #                 continue
    #         count += wp.n
    # #logger.warning(datetime.utcnow())
    # return(count)


TOTALS_CACHE_NAME = "totals_cache"
"""The Redis key that holds the queue totals as JSON."""

TOTALS_OBSERVED_AT_KEY = "observed_at"
"""The key under which the queue totals hold the UTC time of the count, in ISO 8601 format."""


def count_totals():
    """Count the queued requests, queued work and queued forms, and record when they were counted."""
    queued_images = f"queued_{hv.thing_names['image']}"
    queued_text = f"queued_{hv.thing_names['text']}"
    queued_forms = "queued_forms"
    ret_dict = {
        "queued_requests": 0,
        "queued_text_requests": 0,
        queued_images: 0,
        queued_text: 0,
    }
    all_image_wp_counts = (
        db.session.query(
            ImageWaitingPrompt.id,
            (func.sum(ImageWaitingPrompt.n) + func.count(ImageProcessingGeneration.wp_id)).label("total_count"),
            func.sum(ImageWaitingPrompt.things).label("total_things"),
        )
        .outerjoin(
            ImageProcessingGeneration,
            and_(
                ImageWaitingPrompt.id == ImageProcessingGeneration.wp_id,
                ImageProcessingGeneration.generation.is_(None),
            ),
        )
        .filter(
            ImageWaitingPrompt.live_queue_condition(),
        )
        .group_by(ImageWaitingPrompt.id)
        .subquery("all_image_wp_counts")
    )
    total_image_sum = (
        db.session.query(
            func.sum(all_image_wp_counts.c.total_count).label("total_count_sum"),
            func.sum(all_image_wp_counts.c.total_things).label("total_things_sum"),
        )
        .select_from(all_image_wp_counts)
        .one()
    )
    ret_dict["queued_requests"] = int(total_image_sum.total_count_sum) if total_image_sum.total_count_sum is not None else 0
    ret_dict[queued_images] = (
        round(int(total_image_sum.total_things_sum) / hv.thing_divisors["image"], 2) if total_image_sum.total_things_sum is not None else 0
    )
    all_text_wp_counts = (
        db.session.query(
            TextWaitingPrompt.id,
            (func.sum(TextWaitingPrompt.n) + func.count(TextProcessingGeneration.wp_id)).label("total_count"),
            func.sum(TextWaitingPrompt.things).label("total_things"),
        )
        .outerjoin(
            TextProcessingGeneration,
            and_(
                TextWaitingPrompt.id == TextProcessingGeneration.wp_id,
                TextProcessingGeneration.generation.is_(None),
            ),
        )
        .filter(
            TextWaitingPrompt.live_queue_condition(),
        )
        .group_by(TextWaitingPrompt.id)
        .subquery("all_text_wp_counts")
    )
    total_text_sum = (
        db.session.query(
            func.sum(all_text_wp_counts.c.total_count).label("total_count_sum"),
            func.sum(all_text_wp_counts.c.total_things).label("total_things_sum"),
        )
        .select_from(all_text_wp_counts)
        .one()
    )
    ret_dict["queued_text_requests"] = int(total_text_sum.total_count_sum) if total_text_sum.total_count_sum is not None else 0
    ret_dict[queued_text] = (
        int(total_text_sum.total_things_sum) / hv.thing_divisors["text"] if total_text_sum.total_things_sum is not None else 0
    )
    ret_dict[queued_forms] = (
        db.session.query(
            InterrogationForms.state,
        )
        .filter(
            or_(
                InterrogationForms.state == State.WAITING,
                InterrogationForms.state == State.PROCESSING,
            ),
        )
        .count()
    )
    ret_dict[TOTALS_OBSERVED_AT_KEY] = datetime.now(UTC).isoformat()
    # logger.debug(ret_dict)
    return ret_dict


def retrieve_totals(ignore_cache=False):
    """Return the queue totals from the Redis cache.

    The totals are counted and stored when the cache does not hold them, or holds totals without the time of their
    count. An empty queue would otherwise be reported, and admission uses the totals to set how much a
    request may use without kudos up front.
    """
    if ignore_cache or hr.horde_r is None:
        return count_totals()
    cached_totals = _read_cached_totals()
    if cached_totals is not None:
        return cached_totals
    return _count_and_cache_totals()


def _read_cached_totals() -> dict[str, Any] | None:
    """Return the cached queue totals, or None when the cache does not hold totals with the time of their count."""
    totals_ret = hr.horde_r_get(TOTALS_CACHE_NAME)
    if totals_ret is None:
        return None
    cached_totals = json.loads(totals_ret)
    if TOTALS_OBSERVED_AT_KEY not in cached_totals:
        return None
    return cached_totals


def _count_and_cache_totals() -> dict[str, Any]:
    """Count the queue totals for a cache that does not hold them, and store them.

    Requests that arrive before the first count is stored each run the count. That lasts only as long as one
    count takes, and a request does not wait on another, so a slow count cannot hold up the server's request threads.
    """
    counted_totals = count_totals()
    hr.horde_r_set(TOTALS_CACHE_NAME, json.dumps(counted_totals))
    return counted_totals


def get_totals_observation_time(totals: dict[str, Any]) -> datetime:
    """Return the UTC time at which queue totals were counted.

    Args:
        totals: The totals returned by ``retrieve_totals``.
    """
    return datetime.fromisoformat(totals[TOTALS_OBSERVED_AT_KEY])


def get_organized_wps_by_model(wp_class):
    org = {}
    # TODO: Offload the sorting to the DB through join() + SELECT statements
    # ``models`` and ``processing_gens`` are read for every returned prompt (get_model_names / count_processing_gens);
    # loaded lazily that is two SELECTs per queued prompt.
    all_wps = (
        db.session.query(wp_class)
        .filter(
            wp_class.live_queue_condition(),
        )
        .options(selectinload(wp_class.models), selectinload(wp_class.processing_gens))
        .all()
    )  # TODO this can likely be improved
    for wp in all_wps:
        # Each wp we have will be placed on the list for each of it allowed models (in case it's selected multiple)
        # This will inflate the overall expected times, but it shouldn't be by much.
        # I don't see a way to do this calculation more accurately though
        for model in wp.get_model_names():
            if "horde_special" in model:
                continue
            if model not in org:
                org[model] = []
            org[model].append(wp)
    return org


def count_things_per_model(wp_class):
    """Return the queued work and jobs of every requested model.

    A request that lists several models counts in full toward each of them, so the per-model figures add up to more
    than the queue. The exclusive figures count only the requests that list a single model. Workers of other
    models cannot take those requests.

    Args:
        wp_class: The request class of the type to count.

    Returns:
        The queued work per model, the queued jobs per model, and the queued work per model from the requests that
        list only that model.
    """
    things_per_model = {}
    jobs_per_model = {}
    exclusive_things_per_model = {}
    org = get_organized_wps_by_model(wp_class)
    for model in org:
        for wp in org[model]:
            current_wp_queue = wp.n + wp.count_processing_gens()["processing"]
            if current_wp_queue > 0:
                things_per_model[model] = things_per_model.get(model, 0) + wp.things
                jobs_per_model[model] = jobs_per_model.get(model, 0) + current_wp_queue
                if len(wp.models) == 1:
                    exclusive_things_per_model[model] = exclusive_things_per_model.get(model, 0) + wp.things
        things_per_model[model] = round(things_per_model.get(model, 0), 2)
        exclusive_things_per_model[model] = round(exclusive_things_per_model.get(model, 0), 2)
    return things_per_model, jobs_per_model, exclusive_things_per_model


def count_things_for_specific_model(wp_class, procgen_class, model_name):
    """Return the queued work and jobs of one model, in the shape of ``count_things_per_model``."""
    things = {model_name: 0}
    jobs = {model_name: 0}
    exclusive_things = {model_name: 0}
    # Every model row of the request, counted apart from the join that selects the requests listing this model.
    listed_model = aliased(WPModels)
    listed_model_count = select(func.count(listed_model.id)).where(listed_model.wp_id == wp_class.id).correlate(wp_class).scalar_subquery()
    all_wps_query = (
        db.session.query(
            wp_class.id.label("wp_id"),
            wp_class.n,
            wp_class.things,
            procgen_class.id.label("procgen_id"),
            listed_model_count.label("listed_model_count"),
        )
        .join(
            WPModels,
        )
        .outerjoin(
            procgen_class,
        )
        .filter(
            wp_class.active.is_(True),
            wp_class.faulted.is_(False),
            wp_class.n >= 0,
            WPModels.model == model_name,
            or_(
                procgen_class.id.is_(None),
                and_(
                    procgen_class.generation.is_(None),
                    procgen_class.cancelled.is_(False),
                    procgen_class.faulted.is_(False),
                ),
            ),
        )
    )
    all_wps = all_wps_query.all()
    seen_wps = set()
    for wp in all_wps:
        current_wp_queue = 0
        if wp.wp_id not in seen_wps:
            current_wp_queue = wp.n
            seen_wps.add(wp.wp_id)
        if wp.procgen_id:
            current_wp_queue += 1
        things[model_name] += wp.things * current_wp_queue
        jobs[model_name] += current_wp_queue
        if wp.listed_model_count == 1:
            exclusive_things[model_name] += wp.things * current_wp_queue
    things[model_name] = round(things[model_name], 2)
    exclusive_things[model_name] = round(exclusive_things[model_name], 2)
    return things, jobs, exclusive_things


@logger.catch(reraise=True)
def _wp_requests_post_processing():
    """SQL condition: the image request lists at least one post-processor.

    Clients may send an empty ``post_processing`` list, which needs no post-processor, so key
    presence alone over-matches. The CASE guards ``jsonb_array_length``, which raises on a
    non-array value, and maps a missing key to false instead of NULL.
    """
    post_processing = ImageWaitingPrompt.params["post_processing"]
    return (
        case(
            (func.jsonb_typeof(post_processing) == "array", func.jsonb_array_length(post_processing)),
            else_=0,
        )
        > 0
    )


POP_SCAN_PAGE_SIZES: tuple[int, ...] = (10, 50, 200)
"""How many image requests each page of a pop's queue scan reads, in page order. The last size repeats.

The first page is small, so a pop that matches near the head of the queue reads few rows. Later pages grow, so a pop
without a match reaches the end of a deep queue in a few round trips. The scan's depth is not limited, because a
request that only one worker can serve has to stay reachable wherever it sits in the queue.
"""

TEXT_POP_SCAN_PAGE_SIZES: tuple[int, ...] = (3, 10, 50, 200)
"""How many text requests each page of a pop's queue scan reads, in page order. The last size repeats.

The sizes grow for the reasons given for [`POP_SCAN_PAGE_SIZES`][horde.database.functions.POP_SCAN_PAGE_SIZES]. The
first page is smaller than the image one because a text request's row holds its whole prompt, which can be far longer
than an image prompt. Concurrent text pops evaluate the same requests at the queue head, so a pop that loses those requests to
other pops reads the second page. The second page is small for that reason, because every row of a page is loaded
with its prompt.
"""


def pop_scan_page_size(page_sizes: Sequence[int], page: int) -> int:
    """Return how many requests page ``page`` of a pop's queue scan reads.

    Args:
        page_sizes: The scan's page sizes in page order. The last size repeats for every later page.
        page: The zero-based page index.

    Returns:
        The page's row limit.
    """
    return page_sizes[min(page, len(page_sizes) - 1)]


def queued_request_condition(waiting_prompt_class: type[WaitingPrompt]) -> ColumnElement[bool]:
    """Return the condition that limits a pop's queue scan and its claim to requests still waiting for a worker.

    Args:
        waiting_prompt_class: The request class being scanned or claimed.

    Returns:
        One boolean expression: jobs left to assign, active, not faulted and not expired.
    """
    return and_(
        waiting_prompt_class.live_queue_condition(),
        waiting_prompt_class.expiry > datetime.utcnow(),
    )


def _priority_user_ids_from_aliases(aliases: Iterable[str]) -> set[int]:
    """Return the user ids in ``username#id`` aliases, skipping any alias without a numeric id."""
    user_ids: set[int] = set()
    for alias in aliases:
        _, separator, id_text = alias.rpartition("#")
        if separator and id_text.isdigit():
            user_ids.add(int(id_text))
    return user_ids


@dataclass(frozen=True)
class SupporterMembership:
    """The supporter membership read once for a pop's upfront kudos rule.

    The pop's SQL prefilter and the eligibility rule read the same snapshot, so both use the same membership even
    when the supporter caches are refreshed during the pop. The refresh applies from the next pop.
    """

    user_ids: frozenset[int] | None
    """The ids of the users in any supporter cache, or None when the caches could not be read."""


def read_supporter_membership() -> SupporterMembership:
    """Return a snapshot of the supporter membership for one pop's upfront kudos rule.

    Returns:
        The snapshot. Its ``user_ids`` is None when the supporter caches cannot be read, and the pop then does not
        apply the upfront kudos prefilter.
    """
    try:
        return SupporterMembership(user_ids=frozenset(User.get_supporter_ids()))
    except Exception as error:
        # A request excluded by the prefilter cannot be recovered by the eligibility rule, so a failed read must not
        # stand in for an empty membership. Without the prefilter, every supporter's request still reaches the
        # eligibility rule.
        logger.warning(f"Upfront kudos prefilter skipped, supporter caches unreadable: {error}")
        return SupporterMembership(user_ids=None)


def upfront_kudos_candidate_condition(
    worker: Worker[Any],
    waiting_prompt_class: type[WaitingPrompt],
    *,
    supporter_ids: Collection[int],
) -> ColumnElement[bool]:
    """Return the condition that keeps the requests that an upfront-kudos worker may accept.

    A worker that pops with ``require_upfront_kudos`` refuses a request when the requester's spendable kudos do not
    cover it, unless the requester is trusted, a financial supporter or one of the worker's priority users, or the
    request's upfront kudos hold is active (see
    [`Worker._requester_lacks_upfront_kudos`][horde.classes.base.worker.Worker._requester_lacks_upfront_kudos]).
    Without this condition, a queue of requests that such a worker cannot take is read and refused in full on every pop.

    The condition keeps every request that the eligibility rule could accept, and may keep some that it refuses. The
    eligibility rule stays the final decision. The minimum kudos is subtracted only from a positive balance, as in the
    eligibility rule. It is `User.ANONYMOUS_MIN_KUDOS` for the anonymous user and `User.LOWEST_NON_ANONYMOUS_MIN_KUDOS`
    for every other user, because the pseudonymous test parses the OAuth id as a UUID in Python. A priority alias keeps a
    request when its id matches the requester, even when its username does not. The eligibility rule compares whole aliases.

    The hold test is the same as in
    [`holds_upfront_kudos`][horde.classes.base.waiting_prompt.WaitingPrompt.holds_upfront_kudos], for every kind of
    user. It compares the hold's business id with the request id cast to text, so the unique index on
    ``business_id`` stays usable.

    Args:
        worker: The popping worker, after the pop's check-in has applied its declaration.
        waiting_prompt_class: The request class read by the pop's scan.
        supporter_ids: The pop's supporter membership snapshot.

    Returns:
        The condition, correlated to ``waiting_prompt_class``.
    """
    exempt_user_ids = set(supporter_ids) | _priority_user_ids_from_aliases(worker.prioritized_users or [])
    minimum_kudos = case(
        (User.oauth_id == User.ANONYMOUS_OAUTH_ID, User.ANONYMOUS_MIN_KUDOS),
        else_=User.LOWEST_NON_ANONYMOUS_MIN_KUDOS,
    )
    highest_spendable_kudos = case((User.kudos > 0, User.kudos - minimum_kudos), else_=User.kudos)
    # The hold subquery is nested in the user subquery. Explicit correlation makes both refer to the scanned request,
    # so neither adds its own FROM of the request table, which would let one held request keep every other request.
    request_hold_id = literal(UPFRONT_HOLD_ID_PREFIX, type_=Text) + cast(waiting_prompt_class.id, Text)
    request_holds_kudos = (
        select(KudosReservation.id)
        .where(KudosReservation.business_id == request_hold_id, active_upfront_hold_condition())
        .correlate(waiting_prompt_class)
        .exists()
    )
    return (
        select(User.id)
        .where(
            User.id == waiting_prompt_class.user_id,
            or_(
                highest_spendable_kudos >= waiting_prompt_class.kudos,
                User.trusted,
                User.id.in_(exempt_user_ids),
                request_holds_kudos,
            ),
        )
        .correlate(waiting_prompt_class)
        .exists()
    )


def upfront_kudos_scan_condition(
    worker: Worker[Any],
    waiting_prompt_class: type[WaitingPrompt],
    supporter_membership: SupporterMembership | None,
) -> ColumnElement[bool] | None:
    """Return the upfront kudos prefilter of a worker's scan, or None when the scan does not apply it.

    Args:
        worker: The popping worker, after the pop's check-in has applied its declaration.
        waiting_prompt_class: The request class read by the scan.
        supporter_membership: The pop's supporter membership snapshot, or None to read one for this scan.

    Returns:
        The condition from
        [`upfront_kudos_candidate_condition`][horde.database.functions.upfront_kudos_candidate_condition]. None
        when the worker does not require upfront kudos, or when the supporter caches could not be read.
    """
    if not worker.require_upfront_kudos:
        return None
    if supporter_membership is None:
        supporter_membership = read_supporter_membership()
    if supporter_membership.user_ids is None:
        return None
    return upfront_kudos_candidate_condition(worker, waiting_prompt_class, supporter_ids=supporter_membership.user_ids)


def read_pop_scan_page[WaitingPromptT: WaitingPrompt](
    candidate_query: Any,
    waiting_prompt_class: type[WaitingPromptT],
    *,
    excluded_ids: Collection[Any],
    page_size: int,
) -> list[WaitingPromptT]:
    """Return the next page of a pop's queue scan, in queue order, without locking the rows read.

    A pop claims a request with
    [`claim_first_waiting_prompt`][horde.database.functions.claim_first_waiting_prompt] only after the request passes
    the eligibility rules, so the scan does not lock rows. Other workers' scans read the same rows, and queue writers
    do not wait on them.

    Args:
        candidate_query: The worker's filtered candidate query, without ordering or limit.
        waiting_prompt_class: The request class read by the query.
        excluded_ids: The ids of the requests already read by this pop.
        page_size: The most requests to return.

    Returns:
        The requests, highest ``extra_priority`` first, then oldest first. Fewer than ``page_size`` means the scan
        reached the end of the worker's queue.
    """
    # Each page leaves out the requests already read. The priority thread can raise extra_priority for queued
    # requests between two pages, in several commits, so an offset or a cursor on extra_priority could skip a
    # request or return it twice. Excluding by id reads every matching request exactly once whatever happens to
    # the sort columns.
    if excluded_ids:
        candidate_query = candidate_query.filter(waiting_prompt_class.id.not_in(list(excluded_ids)))
    page_rows: list[Any] = (
        candidate_query.order_by(waiting_prompt_class.extra_priority.desc(), waiting_prompt_class.created.asc())
        .limit(page_size)
        .populate_existing()
        .all()
    )
    return page_rows


POP_CLAIM_BATCH_SIZE: int = 8
"""The largest number of eligible requests that one claim statement of a pop chooses from.

Concurrent pops read the same queue head without locks, so the same requests pass eligibility in each of them. The
priority thread also holds chunks of the queue while it raises ``extra_priority``. A claim of one request at a time therefore costs a
statement for every request that another transaction took or holds. Claiming the first free request of a batch costs
one statement for all of them. The size covers a text pop's priority page and its first general page in at most two
statements, and limits how many requests of a long page the pop evaluates before it claims.
"""


def claim_first_waiting_prompt(waiting_prompts: Sequence[WaitingPrompt], *, worker_id: uuid.UUID) -> WaitingPrompt | None:
    """Lock the first of a pop's eligible requests that still waits for a worker, and return it.

    The pop's scan read the requests without a lock, so each may since have been served, cancelled, faulted or expired,
    or be locked by another transaction. The claim skips rows locked by another transaction, rechecks the liveness
    conditions and the tricked-worker rule against each row as committed now, and locks the first row left in queue
    order. The lock is held until the pop's next commit.

    The claim reads only the columns that assignment needs as committed now: ``n``, which assignment decrements,
    ``expiry``, which assignment can extend, and ``extra_priority``, which the dispatch observation records. The
    other columns read by assignment, the models and the allowed workers are all written before the request is
    activated, so the values loaded by the scan are current.

    Args:
        waiting_prompts: Requests of one class as loaded by the pop's scan, in queue order.
        worker_id: The id of the popping worker.

    Returns:
        The locked request, which is the member of ``waiting_prompts`` with the claimed id. None when every request
        is locked by another transaction or no longer waits for this worker.

    Side Effects:
        Sets ``n``, ``expiry`` and ``extra_priority`` on the returned request to the locked row's values, as committed
        state, so assignment writes its changes on top of them.
    """
    if not waiting_prompts:
        return None
    waiting_prompt_class = type(waiting_prompts[0])
    candidates_by_id = {waiting_prompt.id: waiting_prompt for waiting_prompt in waiting_prompts}
    # Tricked-worker rows are written only by fake_generation, together with the fake generation and while it holds
    # the request's lock. A row added by a concurrent pop of the same worker is therefore committed before this
    # claim can lock the request. A claim statement that started before that commit and reaches the row after it
    # still reads the row without the tricked worker, so the eligibility rules also check the tricked workers.
    worker_was_tricked = (
        db.session.query(WPTrickedWorkers.id)
        .filter(WPTrickedWorkers.wp_id == waiting_prompt_class.id, WPTrickedWorkers.worker_id == worker_id)
        .exists()
    )
    # PostgreSQL sorts the candidates, skips rows locked by another transaction, and rechecks the conditions on each
    # row that it locks, so LIMIT 1 returns the first candidate in queue order that is free and still waiting.
    # For candidates served to n = 0, cancelled or faulted since the scan: those rows are left out.
    # For candidates locked by another pop's claim or by the priority thread: those rows are skipped.
    # For a free candidate still waiting: its id and the columns read by assignment, with the row locked.
    claimed_row = (
        db.session.query(
            waiting_prompt_class.id,
            waiting_prompt_class.n,
            waiting_prompt_class.expiry,
            waiting_prompt_class.extra_priority,
        )
        .filter(
            waiting_prompt_class.id.in_(list(candidates_by_id)),
            queued_request_condition(waiting_prompt_class),
            ~worker_was_tricked,
        )
        .order_by(waiting_prompt_class.extra_priority.desc(), waiting_prompt_class.created.asc())
        .limit(1)
        .with_for_update(skip_locked=True, of=waiting_prompt_class)
        .first()
    )
    if claimed_row is None:
        return None
    claimed_waiting_prompt = candidates_by_id[claimed_row.id]
    set_committed_value(claimed_waiting_prompt, "n", claimed_row.n)
    set_committed_value(claimed_waiting_prompt, "expiry", claimed_row.expiry)
    set_committed_value(claimed_waiting_prompt, "extra_priority", claimed_row.extra_priority)
    return claimed_waiting_prompt


def get_sorted_wp_filtered_to_worker(
    worker: ImageWorker,
    models_list: Any = None,
    blacklist: list[str] | None = None,
    priority_user_ids: Collection[int] | None = None,
    page: int = 0,
    *,
    excluded_ids: Collection[Any] = (),
    page_size: int | None = None,
    supporter_membership: SupporterMembership | None = None,
) -> list[ImageWaitingPrompt]:
    """Return one page of image requests for a worker's pop to evaluate, in queue order, without locking them.

    Args:
        worker: The popping worker.
        models_list: The models declared in the worker's pop.
        blacklist: Unused. The eligibility rules apply the worker's blacklist.
        priority_user_ids: When set, only these users' requests are returned.
        page: The zero-based page index, recorded on the query duration metric.
        excluded_ids: The ids of the requests already read by this pop.
        page_size: The most requests to return. By default, the entry for ``page`` in
            [`POP_SCAN_PAGE_SIZES`][horde.database.functions.POP_SCAN_PAGE_SIZES].
        supporter_membership: The pop's supporter membership snapshot, for the upfront kudos prefilter of a worker
            that requires upfront kudos. When None, the snapshot is read for this page.

    Returns:
        The requests. Fewer than ``page_size`` means the worker's queue does not have more.
    """
    import time as _time

    t0 = _time.monotonic()
    # TODO: Filter by ImageWorker not in WP.tricked_worker
    # TODO: If any word in the prompt is in the WP.blacklist rows, then exclude it (L293 in base.worker.ImageWorker.gan_generate())
    if page_size is None:
        page_size = pop_scan_page_size(POP_SCAN_PAGE_SIZES, page)
    # The model constraint is a semi-join: joining wp_models returns one row per
    # matching model, and the page LIMIT below counts joined rows, so a WP
    # naming several of the worker's models would consume several page slots as
    # duplicates of itself.
    wp_serves_model = (
        db.session.query(WPModels.id).filter(WPModels.wp_id == ImageWaitingPrompt.id, WPModels.model.in_(models_list)).exists()
    )
    wp_names_any_model = db.session.query(WPModels.id).filter(WPModels.wp_id == ImageWaitingPrompt.id).exists()
    # Worker targeting is evaluated per WP, never per targeting row: joining
    # wp_allowed_workers admits a blacklisted worker whenever the blacklist
    # names anyone else, because the other rows satisfy a row-level
    # ``worker_id != x`` predicate.
    wp_targets_this_worker = (
        db.session.query(WPAllowedWorkers.id)
        .filter(WPAllowedWorkers.wp_id == ImageWaitingPrompt.id, WPAllowedWorkers.worker_id == worker.id)
        .exists()
    )
    wp_has_worker_targets = db.session.query(WPAllowedWorkers.id).filter(WPAllowedWorkers.wp_id == ImageWaitingPrompt.id).exists()
    final_wp_list = (
        db.session.query(ImageWaitingPrompt)
        .options(
            noload(ImageWaitingPrompt.processing_gens),
            # can_generate() reads these for every candidate; loaded lazily that is three SELECTs per candidate per pop.
            selectinload(ImageWaitingPrompt.models),
            selectinload(ImageWaitingPrompt.tricked_workers),
            selectinload(ImageWaitingPrompt.workers),
        )
        .filter(
            queued_request_condition(ImageWaitingPrompt),
            ImageWaitingPrompt.width * ImageWaitingPrompt.height <= worker.max_pixels,
            or_(
                wp_serves_model,
                and_(
                    ~wp_names_any_model,
                    not any("horde_special" in mname for mname in models_list),
                ),
            ),
            or_(
                ImageWaitingPrompt.source_image.is_(None),
                worker.allow_img2img is True,
            ),
            or_(
                ImageWaitingPrompt.source_processing.not_in(["inpainting", "outpainting"]),
                worker.allow_painting is True,
            ),
            or_(
                ImageWaitingPrompt.extra_source_images.is_(None),
                check_bridge_capability("extra_source_images", worker.bridge_agent),
            ),
            or_(
                ImageWaitingPrompt.safe_ip.is_(True),
                worker.allow_unsafe_ipaddr is True,
            ),
            or_(
                ImageWaitingPrompt.nsfw.is_(False),
                worker.nsfw is True,
            ),
            # A trusted-only request is refused to an untrusted owner's worker by can_generate as well. Filtering
            # here keeps such a request from taking a slot in the page of a worker that cannot serve it.
            or_(
                ImageWaitingPrompt.trusted_workers.is_(False),
                worker.user.trusted is True,
            ),
            or_(
                not_(ImageWaitingPrompt.params.has_key("loras")),
                and_(
                    worker.allow_lora is True,
                    check_bridge_capability("lora", worker.bridge_agent),
                ),
            ),
            or_(
                not_(ImageWaitingPrompt.params.has_key("tis")),
                check_bridge_capability("textual_inversion", worker.bridge_agent),
            ),
            or_(
                not_(_wp_requests_post_processing()),
                and_(
                    worker.allow_post_processing is True,
                    check_bridge_capability("post-processing", worker.bridge_agent),
                ),
            ),
            or_(
                not_(ImageWaitingPrompt.params.has_key("control_type")),
                and_(
                    worker.allow_controlnet is True,
                    check_bridge_capability("controlnet", worker.bridge_agent),
                    or_(
                        ImageWaitingPrompt.params["control_type"].astext.in_(LEGACY_IMAGE_CONTROL_TYPES),
                        and_(
                            check_bridge_capability("extended_controlnet", worker.bridge_agent),
                            worker.allow_extended_controlnet is True,
                        ),
                    ),
                ),
            ),
            # A schedule the legacy karras flag cannot express only reaches a bridge that reads the field;
            # anything older would silently sample on a different schedule than the one requested.
            or_(
                ImageWaitingPrompt.params["scheduler"].astext.notin_(EXTENDED_SCHEDULERS),
                ImageWaitingPrompt.params["scheduler"].is_(None),
                check_bridge_capability("scheduler", worker.bridge_agent),
            ),
            or_(
                ImageWaitingPrompt.params["scheduler"].astext.notin_(SIGMA_GENERATOR_SCHEDULERS),
                ImageWaitingPrompt.params["scheduler"].is_(None),
                check_bridge_capability("sigma_generators", worker.bridge_agent),
            ),
            or_(
                and_(*[ImageWaitingPrompt.params[field].astext.is_(None) for field in SOLVER_KNOB_PARAMS]),
                check_bridge_capability("solver_options", worker.bridge_agent),
            ),
            or_(
                ImageWaitingPrompt.params[FLOW_SHIFT_PARAM].astext.is_(None),
                check_bridge_capability("flow_shift", worker.bridge_agent),
            ),
            or_(
                ImageWaitingPrompt.params[CONTROL_STRENGTH_PARAM].astext.is_(None),
                check_bridge_capability("control_strength", worker.bridge_agent),
            ),
            or_(
                worker.speed >= 500000,  # 0.5 MPS/s
                ImageWaitingPrompt.slow_workers.is_(True),
            ),
            or_(
                worker.extra_slow_worker is False,
                and_(
                    worker.extra_slow_worker is True,
                    ImageWaitingPrompt.extra_slow_workers.is_(True),
                ),
            ),
            or_(
                not_(ImageWaitingPrompt.params.has_key("transparent")),
                ImageWaitingPrompt.params["transparent"].astext.cast(Boolean).is_(False),
                and_(
                    check_bridge_capability("layer_diffuse", worker.bridge_agent),
                    worker.allow_sdxl_controlnet is True,
                ),
            ),
        )
    )
    requester_may_cover = upfront_kudos_scan_condition(worker, ImageWaitingPrompt, supporter_membership)
    if requester_may_cover is not None:
        final_wp_list = final_wp_list.filter(requester_may_cover)
    # logger.debug(final_wp_list)
    if priority_user_ids:
        final_wp_list = final_wp_list.filter(ImageWaitingPrompt.user_id.in_(priority_user_ids))
        final_wp_list = final_wp_list.filter(
            # Workers in maintenance can still pick up their owner or their friends
            or_(
                worker.maintenance is False,
                ImageWaitingPrompt.user_id.in_(priority_user_ids),
            ),
            or_(
                ~wp_has_worker_targets,
                and_(
                    ImageWaitingPrompt.worker_blacklist.is_(False),
                    wp_targets_this_worker,
                ),
                and_(
                    ImageWaitingPrompt.worker_blacklist.is_(True),
                    ~wp_targets_this_worker,
                ),
            ),
        )
    else:
        final_wp_list = final_wp_list.filter(
            or_(
                worker.maintenance is False,
                ImageWaitingPrompt.user_id == worker.user_id,
            ),
        )
        # If HORDE_REQUIRE_MATCHED_TARGETING is set to 1, we disable using WPAllowedWorkers
        # Targeted requests will only be picked up in the condition above as it will include the
        # filter to ensure the worker also has that user as a priority
        if os.getenv("HORDE_REQUIRE_MATCHED_TARGETING", "0") == "1":
            final_wp_list = final_wp_list.filter(
                or_(
                    ~wp_has_worker_targets,
                    and_(
                        ImageWaitingPrompt.worker_blacklist.is_(True),
                        ~wp_targets_this_worker,
                    ),
                ),
            )
        else:
            final_wp_list = final_wp_list.filter(
                or_(
                    ~wp_has_worker_targets,
                    and_(
                        ImageWaitingPrompt.worker_blacklist.is_(False),
                        wp_targets_this_worker,
                    ),
                    and_(
                        ImageWaitingPrompt.worker_blacklist.is_(True),
                        ~wp_targets_this_worker,
                    ),
                ),
            )

    with logfire.span(
        "horde.db.get_sorted_wp",
        worker_id=str(worker.id),
        page=page,
        has_priority=priority_user_ids is not None,
    ):
        results = read_pop_scan_page(final_wp_list, ImageWaitingPrompt, excluded_ids=excluded_ids, page_size=page_size)
    pop_query_duration.record(_time.monotonic() - t0, {"horde.page": page})
    return results


def count_skipped_image_wp(worker, models_list=None, blacklist=None, priority_user_ids=None):
    ## Consolidated into a single query with conditional aggregation (replaces 15+ separate count queries).
    if models_list is None:
        models_list = []

    bridge_agent = worker.bridge_agent
    can_img2img = check_bridge_capability("img2img", bridge_agent)
    can_inpainting = check_bridge_capability("inpainting", bridge_agent)
    can_lora = check_bridge_capability("lora", bridge_agent)
    can_ti = check_bridge_capability("textual_inversion", bridge_agent)
    can_pp = check_bridge_capability("post-processing", bridge_agent)
    can_controlnet = check_bridge_capability("controlnet", bridge_agent)
    can_extended_controlnet = check_bridge_capability("extended_controlnet", bridge_agent)
    can_hires = check_bridge_capability("hires_fix", bridge_agent)
    can_return_ctrl = check_bridge_capability("return_control_map", bridge_agent)
    can_tiling = check_bridge_capability("tiling", bridge_agent)
    can_layer_diffuse = check_bridge_capability("layer_diffuse", bridge_agent)
    can_scheduler_field = check_bridge_capability("scheduler", bridge_agent)
    can_sigma_generators = check_bridge_capability("sigma_generators", bridge_agent)
    can_solver_options = check_bridge_capability("solver_options", bridge_agent)
    can_flow_shift = check_bridge_capability("flow_shift", bridge_agent)
    can_control_strength = check_bridge_capability("control_strength", bridge_agent)

    available_samplers = get_supported_samplers(bridge_agent, karras=False)
    available_karras_samplers = get_supported_samplers(bridge_agent, karras=True)

    # Base filters (shared across all counts)
    base_filters = [
        ImageWaitingPrompt.live_queue_condition(),
        ImageWaitingPrompt.expiry > datetime.utcnow(),
    ]

    # Build all conditional count expressions
    count_exprs = {}

    def count_distinct_wp(condition):
        # Distinct-by-WP avoids overcounting from WPModels join fan-out.
        return func.count(func.distinct(case((condition, ImageWaitingPrompt.id), else_=None)))

    # Worker targeting is evaluated per WP through EXISTS rather than through a
    # wp_allowed_workers join, matching the pop candidate selection semantics.
    wp_targets_this_worker = (
        db.session.query(WPAllowedWorkers.id)
        .filter(WPAllowedWorkers.wp_id == ImageWaitingPrompt.id, WPAllowedWorkers.worker_id == worker.id)
        .exists()
    )
    wp_has_worker_targets = db.session.query(WPAllowedWorkers.id).filter(WPAllowedWorkers.wp_id == ImageWaitingPrompt.id).exists()

    # models: WP specifies models that worker doesn't serve
    count_exprs["models"] = count_distinct_wp(and_(WPModels.model.not_in(models_list), WPModels.id.is_not(None)))

    # worker_id: WP targets specific workers (allowlist/blocklist) in a way that
    # excludes this worker. Under HORDE_REQUIRE_MATCHED_TARGETING the general
    # pass serves no allowlist WP at all (they are only picked up through
    # priority matching), so every allowlist WP counts as skipped there.
    if priority_user_ids or os.getenv("HORDE_REQUIRE_MATCHED_TARGETING", "0") != "1":
        excluded_by_targeting = or_(
            and_(
                ImageWaitingPrompt.worker_blacklist.is_(False),
                ~wp_targets_this_worker,
            ),
            and_(
                ImageWaitingPrompt.worker_blacklist.is_(True),
                wp_targets_this_worker,
            ),
        )
    else:
        excluded_by_targeting = or_(
            ImageWaitingPrompt.worker_blacklist.is_(False),
            and_(
                ImageWaitingPrompt.worker_blacklist.is_(True),
                wp_targets_this_worker,
            ),
        )
    count_exprs["worker_id"] = count_distinct_wp(and_(wp_has_worker_targets, excluded_by_targeting))

    # max_pixels
    count_exprs["max_pixels"] = count_distinct_wp(ImageWaitingPrompt.width * ImageWaitingPrompt.height >= worker.max_pixels)

    # img2img (only counted if worker can't do it)
    if worker.allow_img2img is False or not can_img2img:
        count_exprs["_img2img_raw"] = count_distinct_wp(ImageWaitingPrompt.source_image.is_not(None))

    # painting (only counted if worker can't do it)
    if worker.allow_painting is False or not can_inpainting:
        count_exprs["_painting_raw"] = count_distinct_wp(ImageWaitingPrompt.source_processing.in_(["inpainting", "outpainting"]))

    # unsafe_ip
    if worker.allow_unsafe_ipaddr is False:
        count_exprs["unsafe_ip"] = count_distinct_wp(ImageWaitingPrompt.safe_ip.is_(False))

    # nsfw
    if worker.nsfw is False:
        count_exprs["nsfw"] = count_distinct_wp(ImageWaitingPrompt.nsfw.is_(True))

    # lora
    if worker.allow_lora is False or not can_lora:
        count_exprs["_lora_raw"] = count_distinct_wp(ImageWaitingPrompt.params.has_key("loras"))

    # TI
    if not can_ti:
        count_exprs["_ti_raw"] = count_distinct_wp(ImageWaitingPrompt.params.has_key("tis"))

    # post-processing
    if worker.allow_post_processing is False or not can_pp:
        count_exprs["_pp_raw"] = count_distinct_wp(_wp_requests_post_processing())

    # controlnet
    if worker.allow_controlnet is False or not can_controlnet:
        count_exprs["_controlnet_raw"] = count_distinct_wp(ImageWaitingPrompt.params.has_key("control_type"))
    elif not can_extended_controlnet:
        # A controlnet-capable but pre-extended worker cannot render control types outside the classic set.
        count_exprs["_controlnet_extended_bridge_raw"] = count_distinct_wp(
            and_(
                ImageWaitingPrompt.params.has_key("control_type"),
                ImageWaitingPrompt.params["control_type"].astext.notin_(LEGACY_IMAGE_CONTROL_TYPES),
            ),
        )
    elif worker.allow_extended_controlnet is False:
        # An extended-capable worker that opted out of extended types skips them by worker choice.
        count_exprs["_controlnet_extended_choice_raw"] = count_distinct_wp(
            and_(
                ImageWaitingPrompt.params.has_key("control_type"),
                ImageWaitingPrompt.params["control_type"].astext.notin_(LEGACY_IMAGE_CONTROL_TYPES),
            ),
        )

    # performance (slow workers)
    if worker.speed <= 500000:
        count_exprs["_perf_slow"] = count_distinct_wp(ImageWaitingPrompt.slow_workers.is_(False))

    # performance (extra slow workers)
    if worker.extra_slow_worker is True:
        count_exprs["_perf_extra_slow"] = count_distinct_wp(ImageWaitingPrompt.extra_slow_workers.is_(False))

    # untrusted
    if worker.user.trusted is False:
        count_exprs["untrusted"] = count_distinct_wp(ImageWaitingPrompt.trusted_workers.is_(True))

    # bridge_version (sampler + capability checks)
    bv_conditions = []
    bv_conditions.append(
        and_(
            ImageWaitingPrompt.params["sampler_name"].astext.not_in(available_samplers),
            ImageWaitingPrompt.params["karras"].astext.cast(Boolean).is_(False),
        ),
    )
    bv_conditions.append(
        and_(
            ImageWaitingPrompt.params["sampler_name"].astext.not_in(available_karras_samplers),
            ImageWaitingPrompt.params["karras"].astext.cast(Boolean).is_(True),
        ),
    )
    if not can_hires:
        bv_conditions.append(ImageWaitingPrompt.params["hires_fix"].astext.cast(Boolean).is_(True))
    if not can_return_ctrl:
        bv_conditions.append(ImageWaitingPrompt.params["return_control_map"].astext.cast(Boolean).is_(True))
    if not can_tiling:
        bv_conditions.append(ImageWaitingPrompt.params["tiling"].astext.cast(Boolean).is_(True))
    if not can_layer_diffuse:
        bv_conditions.append(ImageWaitingPrompt.params["transparent"].astext.cast(Boolean).is_(True))
    if not can_scheduler_field:
        # Attributed to bridge_version rather than a worker choice: there is no operator flag for this,
        # the bridge simply predates the field.
        bv_conditions.append(ImageWaitingPrompt.params["scheduler"].astext.in_(EXTENDED_SCHEDULERS))
    if not can_sigma_generators:
        bv_conditions.append(ImageWaitingPrompt.params["scheduler"].astext.in_(SIGMA_GENERATOR_SCHEDULERS))
    if not can_solver_options:
        bv_conditions.extend(ImageWaitingPrompt.params[field].astext.is_not(None) for field in SOLVER_KNOB_PARAMS)
    if not can_flow_shift:
        bv_conditions.append(ImageWaitingPrompt.params[FLOW_SHIFT_PARAM].astext.is_not(None))
    if not can_control_strength:
        bv_conditions.append(ImageWaitingPrompt.params[CONTROL_STRENGTH_PARAM].astext.is_not(None))

    count_exprs["_bv_sampler"] = count_distinct_wp(or_(*bv_conditions))

    # Execute single query
    query = (
        db.session.query(*count_exprs.values())
        .select_from(ImageWaitingPrompt)
        .outerjoin(WPModels, ImageWaitingPrompt.id == WPModels.wp_id)
        .filter(*base_filters)
    )

    # Keep skipped-count filtering behavior aligned with pop candidate selection.
    if priority_user_ids:
        query = query.filter(ImageWaitingPrompt.user_id.in_(priority_user_ids))
        query = query.filter(
            or_(
                worker.maintenance is False,
                ImageWaitingPrompt.user_id.in_(priority_user_ids),
            ),
        )
    else:
        query = query.filter(
            or_(
                worker.maintenance is False,
                ImageWaitingPrompt.user_id == worker.user_id,
            ),
        )

    row = query.one()
    raw = dict(zip(count_exprs.keys(), row))

    # Now map raw results to the return dictionary with the bridge_version aggregation logic
    ret_dict = {}
    bridge_version_count = 0

    if raw.get("models", 0) > 0:
        ret_dict["models"] = raw["models"]
    if raw.get("worker_id", 0) > 0:
        ret_dict["worker_id"] = raw["worker_id"]
    if raw.get("max_pixels", 0) > 0:
        ret_dict["max_pixels"] = raw["max_pixels"]

    # img2img: attribute to setting or bridge depending on which is the cause
    img2img_count = raw.get("_img2img_raw", 0) or 0
    if img2img_count > 0:
        if worker.allow_img2img is False:
            ret_dict["img2img"] = img2img_count
        else:
            bridge_version_count += img2img_count

    # painting
    painting_count = raw.get("_painting_raw", 0) or 0
    if painting_count > 0:
        if worker.allow_painting is False:
            ret_dict["painting"] = painting_count
        else:
            bridge_version_count += painting_count

    if raw.get("unsafe_ip", 0) > 0:
        ret_dict["unsafe_ip"] = raw["unsafe_ip"]
    if raw.get("nsfw", 0) > 0:
        ret_dict["nsfw"] = raw["nsfw"]

    # lora
    lora_count = raw.get("_lora_raw", 0) or 0
    if lora_count > 0:
        if worker.allow_lora is False:
            ret_dict["lora"] = lora_count
        else:
            bridge_version_count += lora_count

    # TI
    ti_count = raw.get("_ti_raw", 0) or 0
    if ti_count > 0:
        bridge_version_count += ti_count

    # post-processing
    pp_count = raw.get("_pp_raw", 0) or 0
    if pp_count > 0:
        if worker.allow_post_processing is False:
            ret_dict["post-processing"] = pp_count
        else:
            bridge_version_count += pp_count

    # controlnet
    controlnet_count = raw.get("_controlnet_raw", 0) or 0
    if controlnet_count > 0:
        if worker.allow_controlnet is False:
            ret_dict["controlnet"] = controlnet_count
        else:
            bridge_version_count += controlnet_count
    extended_controlnet_bridge_count = raw.get("_controlnet_extended_bridge_raw", 0) or 0
    if extended_controlnet_bridge_count > 0:
        bridge_version_count += extended_controlnet_bridge_count
    extended_controlnet_choice_count = raw.get("_controlnet_extended_choice_raw", 0) or 0
    if extended_controlnet_choice_count > 0:
        ret_dict["controlnet"] = ret_dict.get("controlnet", 0) + extended_controlnet_choice_count

    # performance
    perf_count = (raw.get("_perf_slow", 0) or 0) + (raw.get("_perf_extra_slow", 0) or 0)
    if perf_count > 0:
        ret_dict["performance"] = perf_count

    if raw.get("untrusted", 0) > 0:
        ret_dict["untrusted"] = raw["untrusted"]

    # bridge_version sampler/capability
    bv_sampler = raw.get("_bv_sampler", 0) or 0
    bridge_version_count += bv_sampler
    if bridge_version_count > 0:
        ret_dict["bridge_version"] = bridge_version_count

    for key in [
        "bridge_version",
        "untrusted",
        "performance",
        "controlnet",
        "post-processing",
        "lora",
        "nsfw",
        "unsafe_ip",
        "painting",
        "img2img",
        "worker_id",
        "models",
    ]:
        if key not in ret_dict:
            ret_dict[key] = 0
    return ret_dict


def get_sorted_forms_filtered_to_worker(
    worker: InterrogationWorker,
    forms_list: Collection[str] | None = None,
    priority_user_ids: Collection[int] | None = None,
    excluded_forms: Sequence[InterrogationForms] | None = None,
    annotation_types: Collection[str] | None = None,
) -> list[InterrogationForms]:
    if forms_list is None:
        forms_list = []
    if annotation_types is None:
        annotation_types = []
    final_interrogation_query = (
        db.session.query(InterrogationForms)
        .join(Interrogation)
        .filter(
            InterrogationForms.state == State.WAITING,
            InterrogationForms.name.in_(forms_list),
            or_(
                InterrogationForms.name != "annotation",
                InterrogationForms.payload["control_type"].astext.in_(annotation_types),
            ),
            InterrogationForms.expiry.is_(None),
            Interrogation.source_image.is_not(None),
            Interrogation.image_tiles <= worker.max_power,
            or_(
                Interrogation.safe_ip.is_(True),
                worker.allow_unsafe_ipaddr is True,
            ),
            or_(
                worker.maintenance is False,
                Interrogation.user_id == worker.user_id,
            ),
            or_(
                worker.speed < 10,  # 10 seconds per form
                Interrogation.slow_workers.is_(True),
            ),
        )
        .order_by(Interrogation.extra_priority.desc(), Interrogation.created.asc())
    )
    if priority_user_ids is not None:
        final_interrogation_query = final_interrogation_query.filter(Interrogation.user_id.in_(priority_user_ids))
    # We use this to not retrieve already retrieved with priority_users
    retrieve_limit = 100
    if excluded_forms is not None:
        excluded_form_ids = [f.id for f in excluded_forms]
        # We only want to retrieve 100 requests, so we reduce the amount to retrieve from non-prioritized
        # requests by the prioritized requests.
        retrieve_limit -= len(excluded_form_ids)
        if retrieve_limit <= 0:
            return []
        final_interrogation_query = final_interrogation_query.filter(InterrogationForms.id.not_in(excluded_form_ids))
    return final_interrogation_query.limit(retrieve_limit).all()


# Returns the queue position of the provided WP based on kudos
# Also returns the amount of things until the wp is generated
# Also returns the amount of different gens queued
# In-process cache for pre-computed queue positions (refreshed at most once per second)
_wp_queue_positions_cache = {"image": {}, "text": {}}
_wp_queue_positions_time = {"image": 0.0, "text": 0.0}


@dataclass(frozen=True)
class QueuedRequest:
    """Represents one waiting request in the cached prioritized queue."""

    queued_things: float
    """The request's outstanding work, ``things * n`` over the type's thing divisor, rounded as the stored positions
    round it."""
    n: int
    """The request's outstanding generations."""
    model_names: frozenset[str]
    """The models the request accepts; empty when it accepts any, or when the cached entry does not carry them."""
    is_chat: bool = False
    """Whether the request is a chat request; False when the cached entry does not carry it."""
    max_length: int = 0
    """The tokens the request asks for; 0, which every worker satisfies, when the cached entry does not carry it."""
    max_context_length: int = 0
    """The context the request needs; 0, which every worker satisfies, when the cached entry does not carry it."""

    def can_be_taken_by(self, worker_profile: EligibleTextWorkerProfile) -> bool:
        """Return whether a worker with ``worker_profile`` could take this request.

        This applies the model, chat opt-in and length gates of ``TextWorker.can_generate_with_eligibility_inputs``,
        whose request side the stored queue carries. A chat request is bounded by the worker's chat limits and a
        plain text request by its text limits, as the full predicate bounds them.

        Args:
            worker_profile: The declarations of a worker eligible for another request.
        """
        if self.model_names and self.model_names.isdisjoint(worker_profile.model_names):
            return False
        # A request without a model accepts only workers whose models are all commodity models (ADR 0046).
        if not self.model_names and not worker_profile.serves_only_commodity_models:
            return False
        if not self.is_chat:
            return (
                worker_profile.accepts_prompt_jobs
                and worker_profile.max_length >= self.max_length
                and worker_profile.max_context_length >= self.max_context_length
            )
        serves_requested_chat_model = worker_profile.chat_model_id is not None and (
            not self.model_names or worker_profile.chat_model_id in self.model_names
        )
        return (
            serves_requested_chat_model
            and worker_profile.chat_max_length is not None
            and worker_profile.chat_max_length >= self.max_length
            and worker_profile.chat_max_context_length is not None
            and worker_profile.chat_max_context_length >= self.max_context_length
        )


@dataclass(frozen=True)
class CachedWPQueue:
    """Represents the prioritized queue of one request type as last read from the cache."""

    requests: tuple[QueuedRequest, ...]
    """The waiting requests, highest priority first."""
    index_by_id: dict[str, int]
    """The index in ``requests`` of each request id."""


_wp_queue_cache: dict[str, CachedWPQueue | None] = {"image": None, "text": None}
"""The prioritized queue each process last parsed, per request type; None until it reads one, and always None for
image, whose status reads only the positions. It is refreshed together with ``_wp_queue_positions_cache``, so the two
copies describe the same stored queue."""


def _parse_cached_wp_queue(wp_type: str) -> CachedWPQueue | None:
    """Return the prioritized queue of ``wp_type`` the primary stored, or None when it is not stored or cannot be parsed.

    Args:
        wp_type: The request type whose queue is wanted.
    """
    cached_queue = hr.horde_r_get(f"{wp_type}_wp_cache")
    if cached_queue is None:
        return None
    try:
        queue_rows = json.loads(cached_queue)
        thing_divisor = hv.thing_divisors[wp_type]
        requests = tuple(
            QueuedRequest(
                queued_things=round(row["things"] * row["n"] / thing_divisor, 2),
                n=row["n"],
                model_names=frozenset(row.get("models", ())),
                is_chat=bool(row.get("is_chat", False)),
                max_length=int(row.get("max_length", 0)),
                max_context_length=int(row.get("max_context_length", 0)),
            )
            for row in queue_rows
        )
        return CachedWPQueue(
            requests=requests,
            index_by_id={row["id"]: index for index, row in enumerate(queue_rows)},
        )
    except (TypeError, ValueError, KeyError):
        return None


def _refresh_wp_queue_caches(wp_type: str) -> None:
    """Mutate the in-process copies of the stored queue positions, and of the stored text queue, at most once per second.

    The primary rewrites both every second, so a process reads them at most once per second per type rather than on
    every status read.

    Args:
        wp_type: The request type whose copies are refreshed.
    """
    now = time.time()
    if now - _wp_queue_positions_time.get(wp_type, 0) <= 1:
        return
    cached_positions = hr.horde_r_get(f"{wp_type}_wp_queue_positions")
    if cached_positions is None:
        return
    try:
        parsed = json.loads(cached_positions)
    except (TypeError, ValueError):
        return
    if wp_type == "text":
        _wp_queue_cache[wp_type] = _parse_cached_wp_queue(wp_type)
    _wp_queue_positions_cache[wp_type] = parsed
    _wp_queue_positions_time[wp_type] = now


def _get_competing_wp_queue_stats(
    wp: WaitingPrompt,
    worker_profiles: Sequence[EligibleTextWorkerProfile],
) -> tuple[int, float, int] | None:
    """Return the queue statistics of ``wp`` counting only the requests ahead its eligible workers could take.

    A request ahead competes when at least one of the eligible workers could take it. This approximates the workers'
    candidate queues: a worker serving several models can still prefer work this request cannot use.

    Args:
        wp: The request.
        worker_profiles: The declarations of the workers eligible for ``wp``.

    Returns:
        The position among competing requests, the work and the generations of those requests including ``wp``, as
        ``get_wp_queue_stats`` reports them; ``(-1, 0, 0)`` when the queue does not hold ``wp``; None when no queue is
        stored.
    """
    _refresh_wp_queue_caches(wp.wp_type)
    cached_queue = _wp_queue_cache.get(wp.wp_type)
    if cached_queue is None:
        return None
    own_index = cached_queue.index_by_id.get(str(wp.id))
    if own_index is None:
        return (-1, 0, 0)
    competing_ahead = 0
    things_ahead_in_queue = 0.0
    n_ahead_in_queue = 0
    for queued_request in cached_queue.requests[:own_index]:
        if not _queued_request_competes(queued_request, worker_profiles):
            continue
        competing_ahead += 1
        things_ahead_in_queue += queued_request.queued_things
        n_ahead_in_queue += queued_request.n
    own_request = cached_queue.requests[own_index]
    things_ahead_in_queue += own_request.queued_things
    n_ahead_in_queue += own_request.n
    return (competing_ahead, round(things_ahead_in_queue, 2), n_ahead_in_queue)


def _queued_request_competes(queued_request: QueuedRequest, worker_profiles: Sequence[EligibleTextWorkerProfile]) -> bool:
    """Return whether at least one worker with one of ``worker_profiles`` could take a queued request."""
    return any(queued_request.can_be_taken_by(worker_profile) for worker_profile in worker_profiles)


@dataclass(frozen=True)
class CompetingQueuedWork:
    """Represents the queued work that the workers eligible for a request being created could take instead."""

    queued_things: float
    """The competing requests' outstanding work, in the request type's things."""
    queued_jobs: int
    """The competing requests' outstanding generations."""


def measure_competing_queued_work(
    wp_type: str,
    worker_profiles: Sequence[EligibleTextWorkerProfile],
) -> CompetingQueuedWork | None:
    """Return the work of every queued request that at least one of the workers with ``worker_profiles`` could take.

    A request being created is not yet in the stored queue, so every competing request counts as ahead of it. Like
    ``_get_competing_wp_queue_stats``, this reads only the in-process copy of the stored queue.

    Args:
        wp_type: The request type whose queue is read.
        worker_profiles: The declarations of the workers eligible for the new request.

    Returns:
        The summed work and generations of the competing queued requests; None when no queue is stored.
    """
    _refresh_wp_queue_caches(wp_type)
    cached_queue = _wp_queue_cache.get(wp_type)
    if cached_queue is None:
        return None
    competing_requests = [
        queued_request for queued_request in cached_queue.requests if _queued_request_competes(queued_request, worker_profiles)
    ]
    return CompetingQueuedWork(
        queued_things=round(sum(queued_request.queued_things for queued_request in competing_requests), 2),
        queued_jobs=sum(queued_request.n for queued_request in competing_requests),
    )


def get_wp_queue_stats(wp, *, eligible_worker_profiles: Sequence[EligibleTextWorkerProfile] | None = None):
    """Return the queue position of ``wp``, the work queued up to and including it, and the generations in that work.

    Args:
        wp: The request.
        eligible_worker_profiles: When given, only the requests ahead that at least one of these workers could take
            count. The text status passes the declarations of its eligible workers. When no queue is stored, the
            horde-wide statistics are returned instead.

    Returns:
        The zero-based position, the work, and the generation count; ``(-1, 0, 0)`` when ``wp`` is not queued.
    """
    if not wp.needs_gen():
        return (-1, 0, 0)
    if eligible_worker_profiles is not None:
        competing_stats = _get_competing_wp_queue_stats(wp, eligible_worker_profiles)
        if competing_stats is not None:
            return competing_stats
    wp_type = wp.wp_type
    _refresh_wp_queue_caches(wp_type)
    positions = _wp_queue_positions_cache.get(wp_type, {})
    wp_stats = positions.get(str(wp.id))
    if wp_stats is not None:
        return tuple(wp_stats)
    # Check if we have positions data at all; if so, WP is not in the queue
    if positions:
        return (-1, 0, 0)
    # Fall back to legacy computation if pre-computed positions unavailable
    with logfire.span("horde.db.get_wp_queue_stats", wp_id=str(wp.id), wp_type=wp.wp_type):
        things_ahead_in_queue = 0
        n_ahead_in_queue = 0
        priority_sorted_list = retrieve_prioritized_wp_queue(wp.wp_type)
        if priority_sorted_list is None:
            logger.warning(
                "Cached WP priority query does not exist. Falling back to direct DB query. Please check thread on primary!",
            )
            priority_sorted_list = query_prioritized_wps(wp.wp_type)
        thing_divisor = hv.thing_divisors[wp.wp_type]
        for riter in range(len(priority_sorted_list)):
            iter_wp = priority_sorted_list[riter]
            queued_things = round(iter_wp.things * iter_wp.n / thing_divisor, 2)
            things_ahead_in_queue += queued_things
            n_ahead_in_queue += iter_wp.n
            if iter_wp.id == wp.id:
                things_ahead_in_queue = round(things_ahead_in_queue, 2)
                return (riter, things_ahead_in_queue, n_ahead_in_queue)
        return (-1, 0, 0)


def get_wp_by_id(wp_id, lite=False):
    try:
        wp_uuid = uuid.UUID(wp_id)
    except ValueError:
        logger.debug(f"Non-UUID wp_id sent: '{wp_id}'.")
        return None
    if SQLITE_MODE:
        wp_uuid = str(wp_uuid)
    # lite version does not pull ProcGens
    if lite:
        query = db.session.query(ImageWaitingPrompt).options(noload(ImageWaitingPrompt.processing_gens))
    else:
        query = db.session.query(ImageWaitingPrompt)
    return query.filter_by(id=wp_uuid).first()


def get_progen_by_id(procgen_id):
    try:
        procgen_uuid = uuid.UUID(procgen_id)
    except ValueError:
        logger.debug(f"Non-UUID procgen_id sent: '{procgen_id}'.")
        return None
    if SQLITE_MODE:
        procgen_uuid = str(procgen_uuid)
    # The submit settlement always walks procgen -> wp -> requesting user and
    # procgen -> worker -> owning user, so loading them here folds four lazy
    # SELECT round trips into the lookup itself.
    return (
        db.session.query(ImageProcessingGeneration)
        .options(
            joinedload(ImageProcessingGeneration.wp).joinedload(ImageWaitingPrompt.user),
            joinedload(ImageProcessingGeneration.worker).joinedload(ImageWorker.user),
        )
        .filter_by(id=procgen_uuid)
        .first()
    )


def get_interrogation_by_id(i_id):
    try:
        i_uuid = uuid.UUID(i_id)
    except ValueError:
        logger.debug(f"Non-UUID i_id sent: '{i_id}'.")
        return None
    if SQLITE_MODE:
        i_uuid = str(i_uuid)
    return db.session.query(Interrogation).filter_by(id=i_uuid).first()


def get_form_by_id(form_id):
    try:
        form_uuid = uuid.UUID(form_id)
    except ValueError:
        logger.debug(f"Non-UUID form_id sent: '{form_id}'.")
        return None
    if SQLITE_MODE:
        form_uuid = str(form_uuid)
    return db.session.query(InterrogationForms).filter_by(id=form_uuid).first()


def get_all_wps():
    return (
        db.session.query(ImageWaitingPrompt)
        .filter(
            ImageWaitingPrompt.active.is_(True),
            ImageWaitingPrompt.faulted.is_(False),
            ImageWaitingPrompt.expiry > datetime.utcnow(),
        )
        .all()
    )


def get_all_active_wps():
    return (
        db.session.query(ImageWaitingPrompt)
        .filter(
            ImageWaitingPrompt.live_queue_condition(),
            ImageWaitingPrompt.expiry > datetime.utcnow(),
        )
        .all()
    )


# TODO: Convert below three functions into a general "cached db request" (or something) class
# Which I can reuse to cache the results of other requests
def retrieve_worker_performances(worker_type=ImageWorker):
    avg_perf = db.session.query(func.avg(WorkerPerformance.performance)).join(worker_type).scalar()
    avg_perf = 0 if avg_perf is None else round(avg_perf, 2)
    return avg_perf  # noqa RET504


def refresh_worker_performances_cache(request_type="image"):
    ret_dict = {
        "image": retrieve_worker_performances(ImageWorker),
        "text": retrieve_worker_performances(TextWorker),
    }
    try:
        hr.horde_r_setex("worker_performances_avg_cache", timedelta(seconds=30), ret_dict["image"])
        hr.horde_r_setex(
            "text_worker_performances_avg_cache",
            timedelta(seconds=30),
            ret_dict["text"],
        )
    except Exception as err:
        logger.debug(f"Error when trying to set worker performances cache: {err}. Retrieving from DB.")
    return ret_dict[request_type]


def get_request_avg(request_type="image"):
    if hr.horde_r is None:
        return retrieve_worker_performances(WORKER_CLASS_MAP[request_type])
    if request_type == "image":
        perf_cache = hr.horde_r_get("worker_performances_avg_cache")
    else:
        perf_cache = hr.horde_r_get("text_worker_performances_avg_cache")
    if not perf_cache:
        return refresh_worker_performances_cache(request_type)
    return float(perf_cache)


def _waiting_prompt_has_inflight_generation(waiting_prompt: WaitingPrompt) -> bool:
    """Return whether a real generation is currently serving the request."""

    if waiting_prompt.wp_type not in {"image", "text"}:
        return False
    return (
        db.session.query(ProcessingGeneration.id)
        .filter(
            ProcessingGeneration.wp_id == waiting_prompt.id,
            ProcessingGeneration.generation.is_(None),
            ProcessingGeneration.faulted.is_(False),
            ProcessingGeneration.fake.is_(False),
        )
        .first()
        is not None
    )


@dataclass(frozen=True)
class EligibleWorker:
    """Represents a worker that passed a request's eligibility rules, with the inputs it was judged on.

    Consumers that evaluate the worker again, against other requests, read ``eligibility_inputs`` instead of the
    worker's collections, which the eligibility query does not load.
    """

    worker: ImageWorker | TextWorker
    """The worker row."""
    eligibility_inputs: WorkerEligibilityInputs
    """The worker-side inputs the eligibility query selected alongside the row."""


def _iter_eligible_workers_for_request(
    waiting_prompt: WaitingPrompt,
    refusals: list[tuple[ImageWorker | TextWorker, str]] | None = None,
) -> Iterator[EligibleWorker]:
    """Yield recently active workers that pass every known request gate.

    The worker's models, blacklist and softprompts are selected as aggregates and owner trust as an EXISTS, in the
    worker query, so a call issues one statement for the workers however many are found and does not hydrate their collections.

    Args:
        waiting_prompt: The request.
        refusals: When given, receives each worker the query found that ``can_generate`` refused, with the reason.
            The query then keeps chat workers below the request's chat limits, so the refusals include them.
    """

    with logfire.span(
        "horde.db.get_worker_availability_for_request",
        wp_id=str(waiting_prompt.id),
        wp_type=waiting_prompt.wp_type,
    ):
        if waiting_prompt.faulted:
            return
        if waiting_prompt.expiry < datetime.utcnow():
            return
        worker_class: type[ImageWorker] | type[TextWorker]
        if isinstance(waiting_prompt, ImageWaitingPrompt):
            worker_class = ImageWorker
        elif isinstance(waiting_prompt, TextWaitingPrompt):
            worker_class = TextWorker
        else:
            return
        request_inputs = waiting_prompt.get_eligibility_inputs()
        models_list = list(request_inputs.model_names)
        worker_ids = list(request_inputs.targeted_worker_ids)
        # The model constraint is a semi-join rather than an outer join: joining
        # worker_models returns one full worker+user row per matching model, so
        # a request allowing N models multiplies every candidate row N-fold
        # before the DISTINCT-free scan below iterates them.
        serves_requested_model = (
            db.session.query(WorkerModel.id)
            .filter(
                WorkerModel.worker_id == Worker.id,
                WorkerModel.model.in_(models_list),
            )
            .exists()
        )
        # The collections can_generate reads are selected as aggregates and owner trust as an EXISTS, since
        # hydrating every model, blacklist and role row of every candidate costs far more than the statement itself.
        softprompt_names = text_worker_softprompt_names_clause() if isinstance(waiting_prompt, TextWaitingPrompt) else null()
        final_worker_list = (
            db.session.query(
                worker_class,
                worker_model_names_clause().label("model_names"),
                worker_blacklist_words_clause().label("blacklist_words"),
                User.trusted.label("owner_trusted"),
                softprompt_names.label("softprompt_names"),
            )
            .options(
                noload(Worker.performance),
                noload(Worker.suspicions),
                noload(Worker.stats),
                contains_eager(Worker.user),
            )
            .join(
                User,
            )
            .filter(
                Worker.last_check_in > datetime.utcnow() - timedelta(seconds=300),
                or_(
                    Worker.maintenance.is_(False),
                    and_(
                        Worker.maintenance.is_(True),
                        waiting_prompt.user_id == Worker.user_id,
                    ),
                ),
                or_(
                    Worker.paused.is_(False),
                    and_(
                        Worker.paused.is_(True),
                        waiting_prompt.user_id == Worker.user_id,
                    ),
                ),
            )
        )
        if waiting_prompt.trusted_workers:
            final_worker_list = final_worker_list.filter(User.trusted.is_(True))
        if not waiting_prompt.safe_ip:
            final_worker_list = final_worker_list.filter(Worker.allow_unsafe_ipaddr.is_(True))
        if waiting_prompt.nsfw:
            final_worker_list = final_worker_list.filter(Worker.nsfw.is_(True))
        if worker_ids:
            if waiting_prompt.worker_blacklist:
                final_worker_list = final_worker_list.filter(Worker.id.not_in(worker_ids))
            else:
                final_worker_list = final_worker_list.filter(Worker.id.in_(worker_ids))
        if models_list:
            final_worker_list = final_worker_list.filter(serves_requested_model)
        if isinstance(waiting_prompt, ImageWaitingPrompt):
            final_worker_list = final_worker_list.filter(
                waiting_prompt.width * waiting_prompt.height <= ImageWorker.max_pixels,
                # or_(
                #     'tis' not in waiting_prompt.params,
                #     and_(
                #         #TODO: Create an sql function I can call to check the worker bridge capabilities
                #         'tis' in waiting_prompt.params,
                #     ),
                # ),
            )
            if waiting_prompt.source_image is not None:
                final_worker_list = final_worker_list.filter(ImageWorker.allow_img2img.is_(True))
            if not waiting_prompt.slow_workers:
                final_worker_list = final_worker_list.filter(ImageWorker.speed >= 500000)
            if "loras" in waiting_prompt.params:
                final_worker_list = final_worker_list.filter(ImageWorker.allow_lora.is_(True))
        elif isinstance(waiting_prompt, TextWaitingPrompt) and waiting_prompt.is_chat:
            final_worker_list = final_worker_list.filter(
                TextWorker.accepts_chat_jobs.is_(True),
                TextWorker.chat_model_id.in_(models_list),
            )
            # A worker below the request's chat limits is a declaration gap only if it reaches can_generate, which
            # refuses it with the limit; a caller not collecting refusals lets SQL drop it instead.
            if refusals is None:
                final_worker_list = final_worker_list.filter(
                    waiting_prompt.max_length <= TextWorker.chat_max_length,
                    waiting_prompt.max_context_length <= TextWorker.chat_max_context_length,
                )
            if not waiting_prompt.slow_workers:
                final_worker_list = final_worker_list.filter(TextWorker.speed >= 2)
        elif isinstance(waiting_prompt, TextWaitingPrompt):
            final_worker_list = final_worker_list.filter(
                TextWorker.accepts_prompt_jobs.is_(True),
                waiting_prompt.max_length <= TextWorker.max_length,
                waiting_prompt.max_context_length <= TextWorker.max_context_length,
            )
            if not waiting_prompt.slow_workers:
                final_worker_list = final_worker_list.filter(TextWorker.speed >= 2)
        for worker, model_names, blacklist_words, owner_trusted, worker_softprompt_names in final_worker_list.all():
            # The Postgres aggregate over no rows is NULL.
            worker_inputs = WorkerEligibilityInputs(
                model_names=tuple(model_names or ()),
                softprompt_names=tuple(worker_softprompt_names or ()),
                blacklist_words=tuple(blacklist_words or ()),
                owner_trusted=bool(owner_trusted),
            )
            can_generate = worker.can_generate_with_eligibility_inputs(waiting_prompt, request_inputs, worker_inputs)
            if can_generate[0]:
                yield EligibleWorker(worker=worker, eligibility_inputs=worker_inputs)
            elif refusals is not None:
                refusals.append((worker, str(can_generate[1])))


def _get_preceding_arrivals(
    waiting_prompt: WaitingPrompt,
    eligible_workers: list[EligibleWorker],
    observed_at: datetime,
) -> tuple[PrecedingArrival, ...]:
    """Return recent compatible demand that entered ahead of a request.

    The existing runtime ``can_generate`` checks remain authoritative. A
    candidate is counted once when at least one worker already proven eligible
    for the target can also generate it and would order it first. Normal queue
    priority and persistent worker-owner priority are observable here;
    transient bridge priority is supplemented later from actual pop records.

    Args:
        waiting_prompt: Queued request whose incoming pressure is measured.
        eligible_workers: Workers that passed the target's dispatch gates.
        observed_at: End of the bounded arrival window.

    Returns:
        Deduplicated compatible arrivals, expressed in normalized work units.

    Performance:
        Candidate relationships are loaded in a fixed number of eager ORM
        queries so the five-minute window is evaluated without truncating
        arrival evidence or issuing per-candidate SQL.
    """

    if waiting_prompt.wp_type not in WP_CLASS_MAP or not eligible_workers:
        return ()
    if isinstance(waiting_prompt, ImageWaitingPrompt):
        candidate_class = ImageWaitingPrompt
    elif isinstance(waiting_prompt, TextWaitingPrompt):
        candidate_class = TextWaitingPrompt
    else:
        return ()
    window_start = max(waiting_prompt.created, observed_at - ASSIGNMENT_PRESSURE_WINDOW)
    owner_ids = {eligible_worker.worker.user_id for eligible_worker in eligible_workers}
    candidate_query = (
        db.session.query(candidate_class)
        .options(
            subqueryload(WaitingPrompt.models),
            subqueryload(WaitingPrompt.workers),
            subqueryload(WaitingPrompt.tricked_workers),
            joinedload(WaitingPrompt.user).subqueryload(User.roles),
        )
        .filter(
            WaitingPrompt.id != waiting_prompt.id,
            WaitingPrompt.wp_type == waiting_prompt.wp_type,
            WaitingPrompt.created >= window_start,
            WaitingPrompt.created <= observed_at,
            WaitingPrompt.live_queue_condition(),
            or_(
                WaitingPrompt.extra_priority > waiting_prompt.extra_priority,
                WaitingPrompt.user_id.in_(owner_ids),
            ),
        )
    )
    arrivals: list[PrecedingArrival] = []
    thing_divisor = hv.thing_divisors[waiting_prompt.wp_type]
    candidates = candidate_query.order_by(WaitingPrompt.created.asc()).all()
    for candidate in candidates:
        candidate_inputs = candidate.get_eligibility_inputs()
        for eligible_worker in eligible_workers:
            worker = eligible_worker.worker
            normal_precedence = candidate.extra_priority > waiting_prompt.extra_priority
            owner_precedence = candidate.user_id == worker.user_id and waiting_prompt.user_id != worker.user_id
            if not normal_precedence and not owner_precedence:
                continue
            can_generate = worker.can_generate_with_eligibility_inputs(
                candidate,
                candidate_inputs,
                eligible_worker.eligibility_inputs,
            )
            if can_generate[0]:
                arrivals.append(
                    PrecedingArrival(
                        request_id=str(candidate.id),
                        arrived_at=candidate.created,
                        work_amount=max(float(candidate.things * candidate.n / thing_divisor), 0),
                    ),
                )
                break
    return tuple(arrivals)


def _parse_cached_impossible_reason(cached_reason: object) -> ChatImpossibleReason | None:
    """Return the impossible reason a cached availability entry holds, or None for none.

    Raises:
        ValueError: When the entry is not a valid reason.
    """
    if cached_reason is None:
        return None
    return ChatImpossibleReason.model_validate(cached_reason)


def get_worker_availability_for_request(waiting_prompt: WaitingPrompt) -> RequestWorkerAvailability:
    """Return the recently active worker capacity eligible for a request.

    Args:
        waiting_prompt: Request whose worker capacity should be measured.

    Returns:
        Exact worker and advertised-thread counts after the same SQL and
        Python capability gates used by the existing possibility check.

    Performance:
        Results are cached per request for 60 seconds. A text request's cached
        result is discarded once a text worker's declaration changes, which
        costs reading the cache entry and the declaration generation from the
        primary Redis in one MGET. A cache miss evaluates every SQL candidate
        because an exact count cannot stop at the first valid worker. Pressure
        history is loaded for the complete eligible pool in one Redis pipeline,
        and only once the request is old enough for pressure to fire.
    """

    cached_availability, declaration_generation = _get_cached_availability_and_declaration_generation(waiting_prompt)
    if cached_availability is None:
        _record_worker_availability_cache_lookup(waiting_prompt, "absent")
    else:
        try:
            parsed_availability = json.loads(cached_availability)
            if parsed_availability.get("declaration_generation") == declaration_generation:
                might_stall = parsed_availability["might_stall"]
                if not isinstance(might_stall, bool):
                    raise TypeError("might_stall must be a boolean")
                cached_result = RequestWorkerAvailability(
                    worker_count=int(parsed_availability["workers"]),
                    thread_count=int(parsed_availability["threads"]),
                    might_stall=might_stall,
                    impossible_reason=_parse_cached_impossible_reason(parsed_availability.get("impossible_reason")),
                    worker_profiles=tuple(
                        EligibleTextWorkerProfile.from_cache_entry(cache_entry) for cache_entry in parsed_availability["worker_profiles"]
                    ),
                    tokens_per_second=float(parsed_availability["tokens_per_second"]),
                )
                _record_worker_availability_cache_lookup(waiting_prompt, "hit")
                return cached_result
            _record_worker_availability_cache_lookup(waiting_prompt, "generation_mismatch")
        except (KeyError, TypeError, ValueError):
            logger.debug(f"Ignoring malformed worker availability cache for request {waiting_prompt.id}")
            _record_worker_availability_cache_lookup(waiting_prompt, "malformed")

    with logfire.span("horde.db.eligible_workers", wp_id=str(waiting_prompt.id)):
        refusals: list[tuple[ImageWorker | TextWorker, str]] = []
        eligible_workers = list(_iter_eligible_workers_for_request(waiting_prompt, refusals))
    # Only a request no worker can take pays for naming the cause, from the refusals the same pass collected.
    impossible_reason = None if eligible_workers else find_chat_declaration_gap(waiting_prompt, refusals)
    thread_count = sum(max(eligible_worker.worker.threads, 1) for eligible_worker in eligible_workers)
    availability = RequestWorkerAvailability(
        worker_count=len(eligible_workers),
        thread_count=thread_count,
        might_stall=_assess_request_might_stall(waiting_prompt, eligible_workers, thread_count),
        impossible_reason=impossible_reason,
        worker_profiles=_collect_text_worker_profiles(waiting_prompt, eligible_workers),
        tokens_per_second=_measure_text_tokens_per_second(waiting_prompt, eligible_workers),
    )
    _cache_worker_availability(waiting_prompt, availability, declaration_generation)
    return availability


def _record_worker_availability_cache_lookup(waiting_prompt: WaitingPrompt, outcome: str) -> None:
    """Count one availability cache read by outcome, gentype and chat flag.

    Args:
        waiting_prompt: Request whose cached availability was read.
        outcome: One of ``hit``, ``absent``, ``generation_mismatch`` or ``malformed``.
    """
    is_chat = isinstance(waiting_prompt, TextWaitingPrompt) and bool(waiting_prompt.is_chat)
    worker_availability_cache_lookups.add(
        1,
        {
            "horde.outcome": outcome,
            "horde.gentype": waiting_prompt.wp_type,
            "horde.chat": is_chat,
        },
    )


def _get_cached_availability_and_declaration_generation(waiting_prompt: WaitingPrompt) -> tuple[bytes | str | None, int]:
    """Return a request's cached availability and the declaration generation a usable entry must carry.

    Only text eligibility depends on the text worker declaration, so image requests skip the counter and keep the
    local-first read. A text request reads both keys from the primary in one MGET: the counter must not come from the
    local cache, whose copy would hide a declaration change for up to its TTL.

    Args:
        waiting_prompt: Request whose cached availability is wanted.

    Returns:
        The raw cache entry or None, and the current generation (0 for image requests and a missing counter).
    """
    availability_key = f"wp_availability_{waiting_prompt.id}"
    if waiting_prompt.wp_type != "text" or hr.horde_r is None:
        return hr.horde_r_get(availability_key), 0
    cached_availability, raw_generation = hr.horde_r.mget(availability_key, TEXT_WORKER_DECLARATION_GENERATION_KEY)
    return cached_availability, _parse_declaration_generation(raw_generation)


def _get_declaration_generation(waiting_prompt: WaitingPrompt) -> int:
    """Return the declaration generation an availability computed now for this request must be cached under.

    Read before the eligible-worker query: a worker bumping the counter after committing a new declaration then
    leaves this entry outdated, whichever row the query saw.

    Args:
        waiting_prompt: Request whose availability is about to be computed.

    Returns:
        The primary's text worker declaration generation for a text request, and 0 otherwise.
    """
    if waiting_prompt.wp_type != "text" or hr.horde_r is None:
        return 0
    return _parse_declaration_generation(hr.horde_r.get(TEXT_WORKER_DECLARATION_GENERATION_KEY))


def _parse_declaration_generation(raw_generation: bytes | str | None) -> int:
    """Return a stored declaration generation, reading a counter that was never incremented as 0."""
    if raw_generation is None:
        return 0
    return int(raw_generation)


def check_new_request_has_valid_workers(
    waiting_prompt: WaitingPrompt,
    *,
    creation_availability: RequestWorkerAvailability | None = None,
) -> bool:
    """Return whether a just-created request has an eligible worker, seeding its availability when it does.

    A feasible verdict is cached as the full availability, so the first status poll does not repeat the
    eligible-worker query. An infeasible verdict caches only the validity flag: the status route reports the
    cause from the workers' declarations, and a worker commonly checks in with new declarations between
    creation and the first poll, so that poll computes availability afresh.

    Args:
        waiting_prompt: Request created by the current API call, with no generation started.
        creation_availability: The availability
            [`get_worker_availability_for_request`][horde.database.functions.get_worker_availability_for_request]
            measured for the request in the same API call, which already cached it. When given, the verdict is read
            from it instead of repeating the eligible-worker query. Pass None when the request changed since, for
            example by a downgrade, since its eligible workers change with it.

    Returns:
        True when at least one recently active worker passes all known dispatch gates.
    """

    if creation_availability is not None:
        if creation_availability.is_possible:
            return True
        # The creation-time measurement cached the full infeasible availability. Only its validity flag stays cached,
        # the same as for an infeasible verdict computed here.
        hr.horde_r_delete(f"wp_availability_{waiting_prompt.id}")
        return False
    declaration_generation = _get_declaration_generation(waiting_prompt)
    with logfire.span("horde.db.eligible_workers", wp_id=str(waiting_prompt.id)):
        eligible_workers = list(_iter_eligible_workers_for_request(waiting_prompt))
    if not eligible_workers:
        hr.horde_r_setex(f"wp_validity_{waiting_prompt.id}", timedelta(seconds=60), 0)
        return False
    thread_count = sum(max(eligible_worker.worker.threads, 1) for eligible_worker in eligible_workers)
    availability = RequestWorkerAvailability(
        worker_count=len(eligible_workers),
        thread_count=thread_count,
        might_stall=_assess_request_might_stall(waiting_prompt, eligible_workers, thread_count),
        worker_profiles=_collect_text_worker_profiles(waiting_prompt, eligible_workers),
        tokens_per_second=_measure_text_tokens_per_second(waiting_prompt, eligible_workers),
    )
    _cache_worker_availability(waiting_prompt, availability, declaration_generation)
    return True


def _collect_text_worker_profiles(
    waiting_prompt: WaitingPrompt,
    eligible_workers: list[EligibleWorker],
) -> tuple[EligibleTextWorkerProfile, ...]:
    """Return the declarations of a text request's eligible workers; empty for other request types.

    Only the text status narrows its queue to the requests these workers could take. An image worker serves many
    models, so collecting them for every image request would enlarge each cached availability entry for a value
    nothing reads.

    Args:
        waiting_prompt: Request the workers are eligible for.
        eligible_workers: Workers that passed the request's dispatch gates.
    """
    if waiting_prompt.wp_type != "text":
        return ()
    return tuple(
        EligibleTextWorkerProfile.from_worker(eligible_worker.worker, eligible_worker.eligibility_inputs.model_names)
        for eligible_worker in eligible_workers
        if isinstance(eligible_worker.worker, TextWorker)
    )


def _measure_text_tokens_per_second(waiting_prompt: WaitingPrompt, eligible_workers: list[EligibleWorker]) -> float:
    """Return the combined throughput, in tokens per second, of a text request's eligible worker threads.

    ``speed`` is the average of a worker's recent jobs, each run on one thread, so a worker contributes its speed
    once per advertised thread. A worker that has not recorded a speed counts at the assumed speed of an unmeasured
    worker, as the pop gate counts it.

    Args:
        waiting_prompt: Request the workers are eligible for.
        eligible_workers: Workers that passed the request's dispatch gates.

    Returns:
        The summed throughput; 0 for other request types.
    """
    if waiting_prompt.wp_type != "text":
        return 0.0
    return float(
        sum(
            get_effective_text_worker_speed(eligible_worker.worker.speed)
            * max(eligible_worker.worker.threads, 1)
            for eligible_worker in eligible_workers
        ),
    )


def _assess_request_might_stall(
    waiting_prompt: WaitingPrompt,
    eligible_workers: list[EligibleWorker],
    thread_count: int,
) -> bool:
    """Return the stall advisory for a request, recording the assignment-pressure evidence behind it.

    Args:
        waiting_prompt: Request whose incoming pressure is measured.
        eligible_workers: Workers that passed the request's dispatch gates.
        thread_count: Advertised threads across ``eligible_workers``.

    Returns:
        Whether preceding arrivals persistently outpace clearance; False when nothing is waiting.
    """

    if waiting_prompt.n <= 0:
        return False
    assignment_pressure = _measure_request_assignment_pressure(waiting_prompt, eligible_workers, thread_count)
    try:
        record_request_assignment_pressure(
            gentype=waiting_prompt.wp_type,
            evidence=assignment_pressure.evidence,
            might_stall=assignment_pressure.might_stall,
            dispatch_opportunities=assignment_pressure.dispatch_opportunities,
            lost_opportunities=assignment_pressure.lost_opportunities,
            returned_capacity=assignment_pressure.returned_capacity,
            active_preceding_dispatches=assignment_pressure.active_preceding_dispatches,
            arriving_preceding_work=assignment_pressure.arriving_preceding_work,
            returned_work=assignment_pressure.returned_work,
        )
    except Exception as err:
        logger.warning(f"Unable to record assignment-pressure metrics for request {waiting_prompt.id}: {err}")
    return assignment_pressure.might_stall


def _measure_request_assignment_pressure(
    waiting_prompt: WaitingPrompt,
    eligible_workers: list[EligibleWorker],
    thread_count: int,
) -> AssignmentPressure:
    """Return the assignment-pressure evidence for a request with generations still waiting.

    A request younger than the minimum observation window cannot reach any verdict other than
    ``insufficient_window``, so its dispatch history and preceding arrivals are not loaded. That
    verdict carries zero counts instead of the partial-window counts a full evaluation would report;
    the recorded counts therefore describe only requests old enough to be judged.

    Args:
        waiting_prompt: Request whose incoming pressure is measured.
        eligible_workers: Workers that passed the request's dispatch gates.
        thread_count: Advertised threads across ``eligible_workers``.

    Returns:
        The evidence and the resulting stall advisory.
    """

    if not eligible_workers:
        return AssignmentPressure("none_eligible", 0, 0, 0, False)
    observed_at = datetime.utcnow()
    if not assignment_pressure_window_is_sufficient(target_created_at=waiting_prompt.created, observed_at=observed_at):
        return AssignmentPressure("insufficient_window", 0, 0, 0, False)
    eligible_worker_states = tuple(
        EligibleWorkerState(
            worker_id=str(eligible_worker.worker.id),
            scheduling_state=build_worker_scheduling_state(
                gentype=waiting_prompt.wp_type,
                model_names=eligible_worker.eligibility_inputs.model_names,
                bridge_agent=eligible_worker.worker.bridge_agent,
                softprompt_names=eligible_worker.eligibility_inputs.softprompt_names,
            ),
        )
        for eligible_worker in eligible_workers
    )
    with logfire.span("horde.scheduling.assignment_pressure", eligible_workers=len(eligible_worker_states)):
        active_dispatches = _get_active_worker_dispatches(
            waiting_prompt,
            [worker_state.worker_id for worker_state in eligible_worker_states],
        )
        return get_request_assignment_pressure(
            observed_at=observed_at,
            target_request_id=str(waiting_prompt.id),
            target_user_id=str(waiting_prompt.user_id),
            target_created_at=waiting_prompt.created,
            target_extra_priority=int(waiting_prompt.extra_priority),
            eligible_worker_states={worker_state.worker_id: worker_state.scheduling_state for worker_state in eligible_worker_states},
            eligible_worker_threads=thread_count,
            active_dispatch_ids=[dispatch.dispatch_id for dispatch in active_dispatches],
            preceding_arrivals=_get_preceding_arrivals(waiting_prompt, eligible_workers, observed_at),
        )


def _cache_worker_availability(
    waiting_prompt: WaitingPrompt,
    availability: RequestWorkerAvailability,
    declaration_generation: int,
) -> None:
    """Memoize a request's availability and the validity verdict derived from it for 60 seconds.

    The availability entry carries the declaration generation read before it was computed, and a read under any
    other generation ignores it.
    """

    hr.horde_r_setex(
        f"wp_validity_{waiting_prompt.id}",
        timedelta(seconds=60),
        int(availability.is_possible),
    )
    impossible_reason = availability.impossible_reason
    hr.horde_r_setex(
        f"wp_availability_{waiting_prompt.id}",
        timedelta(seconds=60),
        json.dumps(
            {
                "workers": availability.worker_count,
                "threads": availability.thread_count,
                "might_stall": availability.might_stall,
                "impossible_reason": impossible_reason.model_dump(mode="json") if impossible_reason is not None else None,
                "declaration_generation": declaration_generation,
                "worker_profiles": [worker_profile.to_cache_entry() for worker_profile in availability.worker_profiles],
                "tokens_per_second": availability.tokens_per_second,
            },
        ),
    )


def discard_cached_worker_availability(waiting_prompt: WaitingPrompt) -> None:
    """Delete a request's cached availability and validity verdict, for a request whose eligibility inputs changed.

    Args:
        waiting_prompt: Request whose cached entries are deleted.
    """
    hr.horde_r_delete(f"wp_availability_{waiting_prompt.id}")
    hr.horde_r_delete(f"wp_validity_{waiting_prompt.id}")


def _get_active_worker_dispatches(
    waiting_prompt: WaitingPrompt,
    eligible_worker_ids: list[str],
) -> tuple[ActiveWorkerDispatch, ...]:
    """Return current pop batches occupying eligible worker threads."""

    if waiting_prompt.wp_type not in {"image", "text"} or not eligible_worker_ids:
        return ()
    active_rows = (
        db.session.query(
            ProcessingGeneration.worker_id,
            ProcessingGeneration.dispatch_batch_id,
        )
        .filter(
            ProcessingGeneration.worker_id.in_(eligible_worker_ids),
            ProcessingGeneration.dispatch_batch_id.is_not(None),
            ProcessingGeneration.generation.is_(None),
            # NOT rather than IS false, the form of the ix_processing_gens_active_worker_dispatch predicate. The planner
            # does not match faulted IS false to it.
            not_(ProcessingGeneration.faulted),
            not_(ProcessingGeneration.fake),
        )
        .distinct()
        .all()
    )
    return tuple(
        ActiveWorkerDispatch(worker_id=str(row.worker_id), dispatch_id=str(row.dispatch_batch_id))
        for row in active_rows
    )


def wp_has_valid_workers(wp: WaitingPrompt) -> bool:
    """Return whether a request has an in-flight generation or an eligible worker.

    Args:
        wp: Request whose current feasibility should be checked.

    Returns:
        True when the request is already processing or at least one recently
        active worker passes all known dispatch gates.
    """

    cached_validity = hr.horde_r_get(f"wp_validity_{wp.id}")
    if cached_validity is not None and bool(int(cached_validity)):
        return True
    request_has_started = wp.jobs > 0 and wp.n < wp.jobs
    if request_has_started and _waiting_prompt_has_inflight_generation(wp):
        return True
    if cached_validity is not None:
        return bool(int(cached_validity))
    worker_found = next(_iter_eligible_workers_for_request(wp), None) is not None
    hr.horde_r_setex(
        f"wp_validity_{wp.id}",
        timedelta(seconds=60),
        int(worker_found),
    )
    return worker_found


@logger.catch(reraise=True)
def retrieve_prioritized_wp_queue(wp_type):
    cached_queue = hr.horde_r_get(f"{wp_type}_wp_cache")
    if cached_queue is None:
        return None
    try:
        retrieved_json_list = json.loads(cached_queue)
    except (TypeError, OverflowError) as e:
        logger.error(f"Failed deserializing with error: {e}")
        return None
    deserialized_wp_list = []
    for json_row in retrieved_json_list:
        fake_wp_row = FakeWPRow(json_row)
        deserialized_wp_list.append(fake_wp_row)
    # logger.debug(len(deserialized_wp_list))
    return deserialized_wp_list


def _prioritized_wp_criteria(waiting_prompt_type):
    """Return the criteria a request of ``waiting_prompt_type`` meets to be in the prioritized queue."""
    return (
        waiting_prompt_type.n > 0,
        waiting_prompt_type.faulted.is_(False),
        waiting_prompt_type.active.is_(True),
    )


def query_prioritized_wps(wp_type="image"):
    """Return the waiting requests of ``wp_type`` in the order workers are offered them, highest priority first.

    Examples:
        Two queued text requests, a chat request ``A`` (``extra_priority`` 10, created 12:00, ``max_length`` 512)
        and a plain request ``B`` (``extra_priority`` 50, created 12:05, ``max_length`` 200), yield ``B`` then
        ``A``: ``(B, 200, 1, 50, 12:05, ..., False, 200, 2048)``, ``(A, 512, 1, 10, 12:00, ..., True, 512, 4096)``.
        An image queue yields the same rows without the last three columns.
    """
    waiting_prompt_type = WP_CLASS_MAP[wp_type]
    selected_columns = [
        waiting_prompt_type.id,
        waiting_prompt_type.things,
        waiting_prompt_type.n,
        waiting_prompt_type.extra_priority,
        waiting_prompt_type.created,
        waiting_prompt_type.expiry,
    ]
    # The stored text queue carries the request fields that a worker's chat opt-in and length limits are checked
    # against, so a text status counts only the requests ahead that its eligible workers could take.
    if wp_type == "text":
        selected_columns += [
            TextWaitingPrompt.is_chat,
            TextWaitingPrompt.max_length,
            TextWaitingPrompt.max_context_length,
        ]
    return (
        db.session.query(*selected_columns)
        # Only requests with a generation still to hand out, neither faulted nor waiting on activation, are queued.
        .filter(*_prioritized_wp_criteria(waiting_prompt_type))
        # The pop offers higher kudos priority first and, among equals, the older request first; the stored queue
        # positions and wait estimates read this order as the order the requests are served in.
        .order_by(waiting_prompt_type.extra_priority.desc(), waiting_prompt_type.created.asc())
        .all()
    )


def query_prioritized_wp_model_names(wp_type: str) -> dict[str, list[str]]:
    """Return the models each request in the prioritized queue of ``wp_type`` accepts, by request id.

    The rows are read in one statement rather than per request. A request that accepts any model has no rows and is
    absent from the result.

    Args:
        wp_type: The request type whose queue is read.

    Returns:
        The model names of each request id that lists any.
    """
    waiting_prompt_type = WP_CLASS_MAP[wp_type]
    model_rows = (
        db.session.query(WPModels.wp_id, WPModels.model)
        .join(waiting_prompt_type, waiting_prompt_type.id == WPModels.wp_id)
        .filter(*_prioritized_wp_criteria(waiting_prompt_type))
        .all()
    )
    model_names_by_wp_id: dict[str, list[str]] = {}
    for wp_id, model_name in model_rows:
        model_names_by_wp_id.setdefault(str(wp_id), []).append(model_name)
    return model_names_by_wp_id


def prune_expired_stats():
    # clear up old requests (older than 5 mins)
    db.session.query(stats.FulfillmentPerformance).filter(
        stats.FulfillmentPerformance.created < datetime.utcnow() - timedelta(seconds=60),
    ).delete(synchronize_session=False)
    db.session.query(stats.ModelPerformance).filter(
        stats.ModelPerformance.created < datetime.utcnow() - timedelta(hours=1),
    ).delete(synchronize_session=False)
    db.session.commit()
    logger.debug("Pruned Expired Stats")


def compile_regex_filter(filter_type):
    # The joined pattern reports the first alternative that matches at the leftmost position, so the row
    # order decides which row's match is reported. Ordering by id keeps that stable when a row is edited.
    all_filter_regex_query = db.session.query(Filter.regex).filter_by(filter_type=filter_type).order_by(Filter.id)
    all_filter_regex = [rfilter.regex for rfilter in all_filter_regex_query.all()]
    regex_string = "|".join(all_filter_regex)
    if not validate_regex(regex_string):
        logger.error("Error when checking compiled regex!. Avoiding cache store")
        return ""
    return regex_string


def retrieve_regex_replacements(filter_type):
    # The replacements are applied one after another, and a row can rewrite text that a later row would
    # have matched. Ordering by id makes the replaced prompt the same on every refresh.
    all_filter_regex_query = db.session.query(Filter.regex, Filter.replacement).filter_by(filter_type=filter_type).order_by(Filter.id)
    return [
        {
            "regex": rfilter.regex,
            "replacement": rfilter.replacement,
        }
        for rfilter in all_filter_regex_query.all()
        if validate_regex(rfilter.regex)
    ]


def get_all_users(sort="kudos", offset=0):
    user_order_by = User.created.asc() if sort == "age" else User.kudos.desc()
    return db.session.query(User).filter(~User.is_wiped).order_by(user_order_by).offset(offset).limit(25).all()


def get_style_by_uuid(style_uuid: str, is_collection=None):
    try:
        style_uuid = uuid.UUID(style_uuid)
    except ValueError:
        return None
    if SQLITE_MODE:
        style_uuid = str(style_uuid)
    style = None
    if is_collection is not True:
        style = db.session.query(Style).filter_by(id=style_uuid).first()
    if is_collection is True or not style:
        collection = db.session.query(StyleCollection).filter_by(id=style_uuid).first()
        return collection
    else:
        return style


def get_style_by_name(style_name: str, is_collection=None):
    """Goes through the styles and the categories and attempts to find a
    style or category that matches the given name
    The user can pre-specify a filter for category or style and/or username
    by formatting the name like
    category::db0#1::my_stylename
    alternatively this format is also allowed to allow multiple users to use the same name
    style::my_stylename
    db0#1::my_stylename
    """
    style_split = style_name.split("::")
    user = None
    # We don't change the is_collection if it comes preset in kwargs, as we then want it explicitly to return none
    # When searching for styles in collections and vice-versa
    if len(style_split) == 3:
        style_name = style_split[2]
        if is_collection is None:
            if style_split[0] == "collection":
                is_collection = True
            elif style_split[0] == "style":
                is_collection = False
        user = find_user_by_username(style_split[1])
    if len(style_split) == 2:
        style_name = style_split[1]
        if style_split[0] == "collection":
            if is_collection is None:
                is_collection = True
        elif style_split[0] == "style":
            if is_collection is None:
                is_collection = False
        else:
            user = find_user_by_username(style_split[0])
    seek_classes = [Style, StyleCollection]
    if is_collection is True:
        seek_classes = [StyleCollection]
    elif is_collection is False:
        seek_classes = [Style]
    for class_seek in seek_classes:
        style_query = db.session.query(class_seek).filter_by(name=style_name)
        if user is not None:
            style_query = style_query.filter_by(user_id=user.id)
        style = style_query.first()
        if style:
            return style


def retrieve_available_styles(
    style_type=None,
    sort="popular",
    public_only=True,
    page=0,
    tag=None,
    model=None,
):
    """Retrieves all style details from DB."""
    style_query = db.session.query(Style).filter_by(style_type=style_type)
    if tag is not None:
        style_query = style_query.join(StyleTag)
    if model is not None:
        style_query = style_query.join(StyleModel)
    if public_only:
        style_query = style_query.filter(Style.public.is_(True))
    if tag is not None:
        style_query = style_query.filter(StyleTag.tag == tag)
    if model is not None:
        style_query = style_query.filter(StyleModel.model == model)
    style_order_by = Style.created.asc() if sort == "age" else Style.use_count.desc()
    return style_query.order_by(style_order_by).offset(page * 25).limit(25).all()


def retrieve_available_collections(
    collection_type=None,
    sort="popular",
    public_only=True,
    page=0,
):
    """Retrieves all collection details from DB."""
    style_query = db.session.query(StyleCollection)
    if collection_type is not None:
        style_query = style_query.filter_by(style_type=collection_type)
    if public_only:
        style_query = style_query.filter(StyleCollection.public.is_(True))
    style_order_by = StyleCollection.created.asc() if sort == "age" else StyleCollection.use_count.desc()
    return style_query.order_by(style_order_by).offset(page * 25).limit(25).all()


def get_all_active_worker_messages(worker_id):
    return (
        db.session.query(WorkerMessage)
        .filter(
            or_(
                WorkerMessage.worker_id == worker_id,
                WorkerMessage.worker_id.is_(None),
            ),
            WorkerMessage.expiry > datetime.utcnow(),
        )
        .all()
    )


def get_worker_messages(user_id=None, worker_id=None, validity="all", page=0):
    wmquery = db.session.query(WorkerMessage)
    if user_id is not None:
        wmquery = wmquery.filter(or_(WorkerMessage.user_id == user_id, WorkerMessage.worker_id.is_(None)))
    if worker_id is not None:
        wmquery = wmquery.filter(WorkerMessage.worker_id == worker_id)
    if validity == "active":
        wmquery = wmquery.filter(WorkerMessage.expiry > datetime.utcnow())
    if validity == "expired":
        wmquery = wmquery.filter(WorkerMessage.expiry <= datetime.utcnow())
    return wmquery.offset(page * 50).limit(50).all()


def get_all_users_passkeys():
    """Return the accepted proxy passkeys, keyed by the id of the account that owns each one.

    A passkey is accepted only while its account has the service role and is neither flagged nor marked as deleted. A
    passkey lets its holder choose the address used for IP timeouts and moderation records, so it must stop working when
    the account loses the right to create one.

    Returns:
        The accepted passkeys by account id.
    """
    passkey_rows = db.session.query(User.id, User.proxy_passkey).filter(
        User.proxy_passkey.is_not(None),
        # Each role expression is null for an account without the role, so a plain negation would drop that account.
        User.service.is_(True),
        User.flagged.is_not(True),
        User.deleted.is_not(True),
    )
    return {user_id: proxy_passkey for user_id, proxy_passkey in passkey_rows}
