# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import os
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import logfire

try:
    import patreon
except ImportError:
    patreon = None

try:
    import stripe
except ImportError:
    stripe = None

from sqlalchemy import case, func, or_, update
from sqlalchemy.orm import selectinload

from horde import vars as hv
from horde.argparser import args
from horde.chat_signal import ChatEvent, publish_chat_event
from horde.classes.base.user import User
from horde.classes.base.waiting_prompt import FAULTED_GENERATIONS_LIMIT, upfront_hold_id
from horde.classes.base.worker import SPEED_BASELINE_THINGS_PER_SEC, WorkerPerformance, WorkerTemplate
from horde.classes.kobold.chat_request import list_stored_chat_object_keys
from horde.classes.kobold.genstats import CompiledTextGensStatsTotals, CompiledTextGenStatsModels
from horde.classes.kobold.processing_generation import TextProcessingGeneration
from horde.classes.kobold.waiting_prompt import (
    TextWaitingPrompt,
    chat_images_clause,
    delete_stored_chat_images,
    retry_chat_image_deletes,
)
from horde.classes.stable.genstats import CompiledImageGenStatsModels, CompiledImageGenStatsTotals
from horde.classes.stable.interrogation import Interrogation, InterrogationForms
from horde.classes.stable.processing_generation import ImageProcessingGeneration

# FIXME: Renamed for backwards compat. To fix later
from horde.classes.stable.waiting_prompt import ImageWaitingPrompt
from horde.database.functions import (
    TOTALS_CACHE_NAME,
    compile_regex_filter,
    count_totals,
    find_user_by_contact,
    get_active_workers_for_details,
    get_all_users_passkeys,
    get_available_models,
    get_worker_ids_after,
    get_workers_for_details_by_ids,
    prune_expired_stats,
    query_prioritized_wp_model_names,
    query_prioritized_wps,
    refresh_worker_performances_cache,
    retrieve_regex_replacements,
    sync_worker_list_entries,
)
from horde.database.kudos_reservations import release_reservations_for_business_ids
from horde.enums import RequestTerminalOutcome, State
from horde.flask import SQLITE_MODE, db, get_app
from horde.horde_redis import horde_redis as hr
from horde.logger import logger
from horde.metrics import WorkerRowsTier, request_outcomes, request_time_to_expiry
from horde.patreon import PatreonCache
from horde.r2 import delete_source_image
from horde.request_scheduling import record_request_expiry_forecast
from horde.stripe_subs import StripeCache
from horde.supporter_report import (
    UNEXPECTED_RESPONSE_ERROR_CLASS,
    SupporterLink,
    SupporterProblem,
    SupporterReportEntry,
    order_problems,
    record_refresh_failure,
    recording_refresh_failure,
    save_supporter_report,
)
from horde.supporter_tiers import SupporterCredit, SupportService, patreon_benefits, patreon_monthly_amount, stripe_benefits
from horde.vars import horde_instance_id
from horde.worker_rows import (
    WORKER_ROWS_DIRTY_CHUNK_SIZE,
    WORKER_ROWS_ROLLING_CHUNK_SIZE,
    advance_rolling_position,
    mark_departed_active_workers,
    mark_worker_rows_dirty,
    read_rolling_position,
    reconcile_worker_rows,
    remove_worker_rows,
    store_worker_rows,
    take_dirty_worker_ids,
)

if TYPE_CHECKING:
    from horde.kudos_archive import ArchiveTier, KudosArchive

# The quorum owner renews its claim every second (the Quorum thread's interval). The claim must outlive a
# few missed renewals, since each renewal is a fanned-out redis write across the network: too short a TTL
# lets every other node briefly claim the quorum whenever one write is slow.
QUORUM_CLAIM_TTL = timedelta(seconds=5)


@logger.catch(reraise=True)
def get_quorum():
    """Attempts to grab the primary quorum, if it's not set by a different node"""
    # If it's running in SQLITE_MODE, it means it's a test and we never want to grab the quorum
    if SQLITE_MODE:
        return None
    quorum = hr.horde_r.get("horde_quorum")
    if not quorum:
        hr.horde_r_setex("horde_quorum", QUORUM_CLAIM_TTL, horde_instance_id)
        logger.critical(
            f"Quorum changed to port {args.port} with ID {horde_instance_id}",
        )
        # We return None which will make other threads sleep
        # one iteration to ensure no other node raced us to the quorum
        return None
    if quorum == horde_instance_id:
        hr.horde_r_setex("horde_quorum", QUORUM_CLAIM_TTL, horde_instance_id)
        logger.trace(f"Quorum retained in port {args.port} with ID {horde_instance_id}")
    elif args.quorum:
        hr.horde_r_setex("horde_quorum", QUORUM_CLAIM_TTL, horde_instance_id)
        logger.debug(
            f"Forcing Pickingh Quorum n port {args.port} with ID {horde_instance_id}",
        )
    return quorum


@logger.catch(reraise=True)
def assign_monthly_kudos():
    with get_app().app_context():
        supporter_ids = User.get_monthly_kudos_supporter_ids()
        or_conditions = []
        or_conditions.append(User.monthly_kudos > 0)
        or_conditions.append(User.moderator.is_(True))
        if supporter_ids:
            or_conditions.append(User.id.in_(supporter_ids))
        # receive_monthly_kudos() reads role properties per user; load every user's roles in one query.
        users = db.session.query(User).options(selectinload(User.roles)).filter(or_(*or_conditions))
        all_users = users.all()
        logger.info(
            f"Found {len(all_users)} users with Monthly Kudos Assignment: {[u.id for u in all_users]}",
        )
        for user in all_users:
            user.receive_monthly_kudos()


@logger.catch(reraise=True)
def store_prioritized_wp_queue():
    """Store the prioritized queue of each request type and each request's position in it, horde-wide.

    A text entry also lists the models its request accepts, whether it is a chat request and its length limits, so a
    text status can count only the requests ahead that its eligible workers could take. Image entries do not: the
    image status reads only the precomputed positions.
    """
    with get_app().app_context():
        for wp_type in ["image", "text"]:
            wp_queue = query_prioritized_wps(wp_type)
            model_names_by_wp_id = query_prioritized_wp_model_names(wp_type) if wp_type == "text" else None
            thing_divisor = hv.thing_divisors[wp_type]
            serialized_wp_list = []
            queue_positions = {}
            things_ahead_in_queue = 0
            n_ahead_in_queue = 0
            for idx, wp in enumerate(wp_queue):
                wp_json = {
                    "id": str(wp.id),
                    "things": wp.things,
                    "n": wp.n,
                    "extra_priority": wp.extra_priority,
                    "created": wp.created.strftime("%Y-%m-%d %H:%M:%S"),
                }
                if model_names_by_wp_id is not None:
                    wp_json["models"] = model_names_by_wp_id.get(str(wp.id), [])
                    wp_json["is_chat"] = bool(wp.is_chat)
                    wp_json["max_length"] = wp.max_length
                    wp_json["max_context_length"] = wp.max_context_length
                serialized_wp_list.append(wp_json)
                queued_things = round(wp.things * wp.n / thing_divisor, 2)
                things_ahead_in_queue += queued_things
                n_ahead_in_queue += wp.n
                queue_positions[str(wp.id)] = [idx, round(things_ahead_in_queue, 2), n_ahead_in_queue]
            try:
                cached_queue = json.dumps(serialized_wp_list)
                # We set the expiry in redis to 10 seconds, in case the primary thread dies
                # However the primary thread is set to set the cache every 1 second
                hr.horde_r_setex(f"{wp_type}_wp_cache", timedelta(seconds=5), cached_queue)
                hr.horde_r_setex(f"{wp_type}_wp_queue_positions", timedelta(seconds=5), json.dumps(queue_positions))
            except (TypeError, OverflowError) as err:
                logger.error(f"Failed serializing with error: {err}")


@logger.catch(reraise=True)
def store_worker_performances():
    """Store the fleet-wide average worker performance per request type horde-wide.

    Request handlers read this through ``get_request_avg``; the cache lives for 30 seconds and, on a miss, the
    handler computes it itself. Refreshing it here from the quorum node keeps that computation off the request
    path, where every process used to redo it each time its own copy of the cache expired.
    """
    with get_app().app_context():
        refresh_worker_performances_cache()


@logger.catch(reraise=True)
def store_worker_list():
    """Stores the retrieved worker details as json horde-wide.

    Runs every few seconds on the quorum node (see ``horde.database.__init__``); the 300s redis TTL is only a safety
    margin in case the primary thread dies. The workers come from ``get_active_workers_for_details`` so serializing
    them is a handful of set-based queries rather than several lazy loads per worker.

    The same run keeps the worker row store (``horde.worker_rows``) fresh. It writes the rows of the active workers
    it has already loaded, marks dirty the workers that stopped being active since the previous run, and drains up to
    ``WORKER_ROWS_DIRTY_CHUNK_SIZE`` dirty workers.
    """

    def json_serial(obj):
        """JSON serializer for objects not serializable by default json code"""
        if isinstance(obj, (datetime, date)):
            return obj.isoformat()
        raise TypeError(f"Type {type(obj)} not serializable")

    with get_app().app_context():
        serialized_workers = []
        serialized_workers_privileged = []
        active_workers = get_active_workers_for_details()
        for worker in active_workers:
            serialized_workers.append(worker.get_details())
            serialized_workers_privileged.append(worker.get_details(2))
        json_workers = json.dumps(serialized_workers, default=json_serial)
        json_workers_privileged = json.dumps(serialized_workers_privileged, default=json_serial)
        try:
            hr.horde_r_setex("worker_cache", timedelta(seconds=300), json_workers)
            hr.horde_r_setex(
                "worker_cache_privileged",
                timedelta(seconds=300),
                json_workers_privileged,
            )
        except (TypeError, OverflowError) as err:
            logger.error(f"Failed serializing workers with error: {err}")
        store_worker_rows(active_workers, WorkerRowsTier.ACTIVE)
        active_worker_ids = {str(worker.id) for worker in active_workers}
        mark_departed_active_workers(active_worker_ids)
        _refresh_dirty_worker_rows(active_worker_ids)


def _refresh_dirty_worker_rows(fresh_worker_ids: set[str]) -> None:
    """Rewrite the rows of up to ``WORKER_ROWS_DIRTY_CHUNK_SIZE`` dirty workers and delete the rows of deleted ones.

    Must run inside an app context. An empty dirty set runs no database statement.

    Args:
        fresh_worker_ids: Workers whose rows this run has already written, which are not loaded again.
    """
    dirty_worker_ids = take_dirty_worker_ids(WORKER_ROWS_DIRTY_CHUNK_SIZE)
    stale_worker_ids = [worker_id for worker_id in dirty_worker_ids if worker_id not in fresh_worker_ids]
    if not stale_worker_ids:
        return
    dirty_workers = get_workers_for_details_by_ids(stale_worker_ids)
    store_worker_rows(dirty_workers, WorkerRowsTier.DIRTY)
    loaded_worker_ids = {str(worker.id) for worker in dirty_workers}
    remove_worker_rows([worker_id for worker_id in stale_worker_ids if worker_id not in loaded_worker_ids])


@logger.catch(reraise=True)
def refresh_worker_rows_rolling(*, chunk_size: int = WORKER_ROWS_ROLLING_CHUNK_SIZE) -> None:
    """Rewrite the rows of the next ``chunk_size`` registered workers in ascending ID order.

    The position is kept in Redis, and the pass wraps to the lowest ID after the last worker, so every registered
    worker is rewritten once per pass on whichever node holds the quorum. This bounds the staleness of a row whose
    worker changed without being marked dirty.

    Args:
        chunk_size: The number of workers rewritten by this run.
    """
    with get_app().app_context():
        chunk_worker_ids = get_worker_ids_after(read_rolling_position(), chunk_size)
        chunk_workers = get_workers_for_details_by_ids(chunk_worker_ids)
        store_worker_rows(chunk_workers, WorkerRowsTier.ROLLING)
        # A row of the workers table outside the listed worker types is not loaded, so it has no row to keep.
        loaded_worker_ids = {str(worker.id) for worker in chunk_workers}
        remove_worker_rows([worker_id for worker_id in chunk_worker_ids if worker_id not in loaded_worker_ids])
        advance_rolling_position(chunk_worker_ids, chunk_size)


WORKER_LIST_ENTRIES_REFRESH_INTERVAL_SECONDS: int = 60
"""The seconds between two refreshes of ``worker_list_entries``.

A refresh reads the narrow columns of every registered worker, so the interval bounds how long a new, renamed, moved or
deleted worker takes to reach its place in the paged list. Counts change at every check-in and a list ordered by them
is never exact, so a minute is enough.
"""


@logger.catch(reraise=True)
def refresh_worker_list_entries() -> None:
    """Bring ``worker_list_entries`` in line with the registered workers, then reconcile the row store.

    Unchanged workers cost no write, so the statements of a run grow only with the workers that changed (see
    ``sync_worker_list_entries``). The same list of registered workers then corrects the row store
    (``reconcile_worker_rows``).
    """
    with get_app().app_context():
        registered_worker_ids = sync_worker_list_entries()
    reconcile_worker_rows(registered_worker_ids)


# @logger.catch(reraise=True)
# def store_user_list():
#     '''Stores the retrieved worker details as json for 30 seconds horde-wide'''
#     with get_app().app_context():
#         serialized_workers = []
#         # I could do this with a comprehension, but this is clearer to understand
#         for worker in get_active_workers():
#             serialized_workers.append(worker.get_details())
#         json_workers = json.dumps(serialized_workers)
#         try:
#             hr.horde_r_setex('worker_cache', timedelta(seconds=30), json_workers)
#         except (TypeError, OverflowError) as err:
#             logger.error(f"Failed serializing workers with error: {err}")


def collect_chat_faults(request_ids: list[object]) -> list[tuple[str, int, str | None, str | None]]:
    """Return the chat requests among ``request_ids`` with the number of generations each has stored and why the
    last refused reply to each was refused.

    Read before the rows are deleted, so a fault can be published once the deletion has committed.

    Args:
        request_ids: Text request ids that just faulted or expired. The rows must still exist.

    Returns:
        One ``(request id, stored generation count, fault reason, fault return code)`` tuple per chat request, the
        last two None when no reply was refused; text requests are left out.
    """
    if not request_ids:
        return []
    chat_request_rows = (
        db.session.query(
            TextWaitingPrompt.id,
            func.count(TextProcessingGeneration.id),
            TextWaitingPrompt.chat_fault_reason,
            TextWaitingPrompt.chat_fault_rc,
        )
        .outerjoin(
            TextProcessingGeneration,
            (TextProcessingGeneration.wp_id == TextWaitingPrompt.id)
            & TextProcessingGeneration.fake.is_(False)
            & TextProcessingGeneration.generation.is_not(None),
        )
        .filter(
            TextWaitingPrompt.id.in_(request_ids),
            TextWaitingPrompt.is_chat.is_(True),
        )
        # Grouped by the selected columns as well as the key, so the query does not rely on the dialect
        # inferring them from the primary key.
        .group_by(
            TextWaitingPrompt.id,
            TextWaitingPrompt.chat_fault_reason,
            TextWaitingPrompt.chat_fault_rc,
        )
        .all()
    )
    return [
        (str(chat_request_id), generation_count, fault_reason, fault_rc)
        for chat_request_id, generation_count, fault_reason, fault_rc in chat_request_rows
    ]


def publish_chat_faults(chat_faults: list[tuple[str, int, str | None, str | None]]) -> None:
    """Signal the waiting client of each chat request that it faulted or expired, and why when a reply was refused.

    Args:
        chat_faults: The tuples [`collect_chat_faults`][horde.database.threads.collect_chat_faults] returned.
    """
    for chat_request_id, generation_count, fault_reason, fault_rc in chat_faults:
        publish_chat_event(chat_request_id, ChatEvent.FAULTED, generation_count, fault_reason=fault_reason, fault_rc=fault_rc)


def collect_expired_chat_image_keys(cutoff_time: datetime) -> list[str]:
    """Return the keys of the objects the expired chat requests stored at submit, before the rows are deleted.

    Only expired chat rows whose messages hold an image part or were offloaded are read, so the deferred messages of
    other rows stay unloaded.

    Args:
        cutoff_time: The expiry cutoff of this cleanup pass.

    Returns:
        The object keys.
    """
    expired_requests = db.session.query(
        TextWaitingPrompt.id,
        TextWaitingPrompt.messages,
        TextWaitingPrompt.chat_messages_offloaded,
    ).filter(
        TextWaitingPrompt.expiry < cutoff_time,
        TextWaitingPrompt.is_chat.is_(True),
        or_(
            chat_images_clause(),
            TextWaitingPrompt.chat_messages_offloaded.is_(True),
        ),
    )
    return [
        object_key
        for request_id, messages, messages_offloaded in expired_requests
        for object_key in list_stored_chat_object_keys(str(request_id), messages, messages_offloaded=messages_offloaded)
    ]


@logger.catch(reraise=True)
def check_waiting_prompts():
    with get_app().app_context():
        # Store store the cutoff_time at the start, to avoid things expiring while cleaning
        # and therefore missing images to cleanup
        cutoff_time = datetime.utcnow()
        # Clean expired source images
        # expired_source_img_wps = db.session.query(
        #     ImageWaitingPrompt.id
        # ).filter(
        #     ImageWaitingPrompt.source_image != None,
        #     ImageWaitingPrompt.expiry < cutoff_time,
        # ).all()
        # if len(expired_source_img_wps):
        #     logger.info(f"Deleting {len(expired_source_img_wps)} expired source image.")
        # for wp in expired_source_img_wps:
        #     # logger.debug(f"{wp.id}_src")
        #     delete_source_image(f"{wp.id}_src")
        # expired_source_msk_wps = db.session.query(
        #     ImageWaitingPrompt.id
        # ).filter(
        #     ImageWaitingPrompt.source_mask != None,
        #     ImageWaitingPrompt.expiry < cutoff_time,
        # ).all()
        # # Clean expired source masks
        # if len(expired_source_msk_wps):
        #     logger.info(f"Deleting {len(expired_source_msk_wps)} expired image masks.")
        # for wp in expired_source_msk_wps:
        #     # logger.debug(f"{wp.id}_msk")
        #     delete_source_image(f"{wp.id}_msk")
        # Cleans expired generated images, but not shared images
        # expired_r2_procgens = db.session.query(
        #     ImageProcessingGeneration.id,
        # ).join(
        #     ImageWaitingPrompt,
        # ).filter(
        #     ImageWaitingPrompt.expiry < cutoff_time,
        #     ImageWaitingPrompt.shared == False,
        # ).all()
        # Will handle this with another python process as it's taking too long
        # logger.info(f"Deleting {len(expired_r2_procgens)} procgens.")
        # last_procgen = ''
        # for procgen in expired_r2_procgens:
        #     delete_procgen_image(str(procgen.id))
        #     last_procgen = str(procgen.id)
        # logger.warning(f"Check Last procgen: {last_procgen}")
        for wp_class, procgen_class, gentype in [
            (ImageWaitingPrompt, ImageProcessingGeneration, "image"),
            (TextWaitingPrompt, TextProcessingGeneration, "text"),
        ]:
            expired_wps = db.session.query(wp_class).filter(wp_class.expiry < cutoff_time)
            expired_wp_ids = [wp_id for (wp_id,) in expired_wps.with_entities(wp_class.id).all()]
            # One row is returned per expired request. The aggregate columns
            # distinguish requests that never started from requests that made
            # progress before expiry. Example shape:
            #
            # id | created | n | faulted | first_start
            # A  | 12:00   | 1 | false   | 12:04
            # B  | 12:02   | 1 | false   | null
            expired_wp_rows = (
                db.session.query(
                    wp_class.id,
                    wp_class.created,
                    wp_class.n,
                    wp_class.faulted,
                    func.min(procgen_class.created).label("first_start"),
                )
                .outerjoin(
                    procgen_class,
                    (procgen_class.wp_id == wp_class.id) & procgen_class.fake.is_(False),
                )
                .filter(
                    wp_class.expiry < cutoff_time,
                    wp_class.terminal_outcome.is_(None),
                )
                .group_by(
                    wp_class.id,
                    wp_class.created,
                    wp_class.n,
                    wp_class.faulted,
                )
                .all()
            )
            logger.info(f"Pruned {len(expired_wp_ids)} expired Waiting Prompts")
            claimed_expiries = []
            for expired_wp in expired_wp_rows:
                if expired_wp.faulted:
                    terminal_outcome = RequestTerminalOutcome.FAULTED
                elif expired_wp.n <= 0:
                    # Rows created before terminal outcomes were persisted can
                    # no longer distinguish completion from cancellation.
                    terminal_outcome = RequestTerminalOutcome.LEGACY_TERMINAL
                elif expired_wp.first_start is None:
                    terminal_outcome = RequestTerminalOutcome.EXPIRED_UNSTARTED
                else:
                    terminal_outcome = RequestTerminalOutcome.EXPIRED_AFTER_START
                # The conditional UPDATE is also the terminal-state claim:
                # claimed_rows = 1 means this cleanup pass won; 0 means a
                # completion, cancellation, or fault already recorded it.
                claimed_rows = (
                    db.session.query(wp_class)
                    .filter(
                        wp_class.id == expired_wp.id,
                        wp_class.terminal_outcome.is_(None),
                    )
                    .update(
                        {
                            wp_class.terminal_outcome: terminal_outcome.value,
                            wp_class.terminal_recorded_at: cutoff_time,
                        },
                        synchronize_session=False,
                    )
                )
                if claimed_rows == 1 and terminal_outcome in {
                    RequestTerminalOutcome.EXPIRED_UNSTARTED,
                    RequestTerminalOutcome.EXPIRED_AFTER_START,
                }:
                    claimed_expiries.append((expired_wp, terminal_outcome))
            # Commit terminal claims before emitting best-effort telemetry. A
            # retry can then undercount after a process crash, but it cannot
            # classify one request as two different terminal outcomes.
            db.session.commit()
            for expired_wp, terminal_outcome in claimed_expiries:
                expiry_delay = max((cutoff_time - expired_wp.created).total_seconds(), 0)
                try:
                    attributes = {"horde.gentype": gentype, "horde.outcome": terminal_outcome.value}
                    request_time_to_expiry.record(expiry_delay, attributes)
                    request_outcomes.add(1, attributes)
                    record_request_expiry_forecast(
                        request_id=str(expired_wp.id),
                        gentype=gentype,
                        expired_at=cutoff_time,
                        expired_without_start=expired_wp.first_start is None,
                    )
                except Exception as err:
                    logger.warning(f"Unable to record expiry telemetry for request {expired_wp.id}: {err}")
            expired_chat_faults = []
            if wp_class is TextWaitingPrompt:
                # Only expiries this pass claimed: a request that completed or was cancelled already
                # published its terminal event.
                expired_chat_faults = collect_chat_faults([expired_wp.id for expired_wp, _ in claimed_expiries])
            # The bulk delete never runs WaitingPrompt.delete(), so release the
            # admission holds here in the same transaction.
            # Otherwise a request that expires unserved leaves its hold active and
            # permanently depresses the payer's available kudos.
            release_reservations_for_business_ids(upfront_hold_id(wp_id) for wp_id in expired_wp_ids)
            expired_chat_image_keys = collect_expired_chat_image_keys(cutoff_time) if wp_class is TextWaitingPrompt else []
            expired_wps.delete()
            db.session.commit()
            # Deleted after the rows, so a request is never left referencing a missing image; a key the store does
            # not delete is queued for retry.
            delete_stored_chat_images(expired_chat_image_keys)
            # An expired request's row is gone once the deletion commits, as a text request's is, so the status
            # route reports it as not found. Publishing after that commit means a client woken by the event
            # reads that settled state rather than racing the deletion.
            publish_chat_faults(expired_chat_faults)
            # Faults stale ProcGens
            # Each result is a pending, non-faulted processing-generation ORM
            # object joined to its request. Conceptual columns used below:
            #
            # procgen.id | procgen.wp_id | start_time | job_ttl | wp.n
            # G1         | A             | 12:04      | 300     | 1
            all_proc_gen = (
                db.session.query(
                    procgen_class,
                )
                .join(
                    wp_class,
                )
                .filter(
                    procgen_class.generation.is_(None),
                    procgen_class.faulted.is_(False),
                    # TODO: How do we calculate this in the query?
                    # cutoff_time - procgen_class.start_time > procgen_class.job_ttl,
                )
                .all()
            )
            modifed_procgens = 0
            for proc_gen in all_proc_gen:
                if proc_gen.is_stale():
                    # Share the worker-submit claim: rows loaded above can have completed or faulted since then.
                    proc_gen.fault_and_restart(stale=True)
                    modifed_procgens += 1
            if modifed_procgens >= 1:
                db.session.commit()
            # Faults WP with more than FAULTED_GENERATIONS_LIMIT faulted Procgens; the submit route applies the same
            # rule when a worker faults a generation, so this pass catches what that path does not see.
            # The grouped query returns only request IDs whose fault count
            # crossed the retry limit. Conceptual aggregate before HAVING:
            #
            # wp_id | faulted_procgens
            # A     | 3
            # B     | 5
            wp_ids = (
                db.session.query(
                    procgen_class.wp_id,
                )
                .filter(procgen_class.faulted.is_(True))
                .group_by(procgen_class.wp_id)
                .having(func.count(procgen_class.wp_id) > FAULTED_GENERATIONS_LIMIT)
            )
            wp_ids = [wp_id[0] for wp_id in wp_ids]
            waiting_prompts = db.session.query(wp_class).filter(wp_class.id.in_(wp_ids)).filter(wp_class.faulted.is_(False))
            newly_faulted_wp_ids = [wp_id for (wp_id,) in waiting_prompts.with_entities(wp_class.id).all()]
            logger.info(f"Found {len(newly_faulted_wp_ids)} New faulted WPs")
            waiting_prompts.update(
                {
                    wp_class.faulted: True,
                    wp_class.terminal_outcome: case(
                        (wp_class.terminal_outcome.is_(None), RequestTerminalOutcome.FAULTED.value),
                        else_=wp_class.terminal_outcome,
                    ),
                    wp_class.terminal_recorded_at: case(
                        (wp_class.terminal_outcome.is_(None), cutoff_time),
                        else_=wp_class.terminal_recorded_at,
                    ),
                },
                synchronize_session=False,
            )
            db.session.commit()
            for wp in db.session.query(wp_class).filter(wp_class.id.in_(newly_faulted_wp_ids)).all():
                wp.log_faulted_prompt()
            if wp_class is TextWaitingPrompt:
                publish_chat_faults(collect_chat_faults(newly_faulted_wp_ids))
        try:
            retry_chat_image_deletes()
        except Exception as err:
            logger.warning(f"Retrying chat image deletes failed: {err}")


@logger.catch(reraise=True)
def check_interrogations():
    with get_app().app_context():
        # Cleans expired interrogations
        cutoff_time = datetime.utcnow()
        expired_entries = db.session.query(Interrogation).filter(Interrogation.expiry < cutoff_time)
        expired_r_entries = expired_entries.filter(Interrogation.r2stored.is_(True))
        all_source_image_ids = [i.id for i in expired_r_entries.all()]
        for source_image_id in all_source_image_ids:
            delete_source_image(str(source_image_id))
        logger.info(f"Pruned {expired_entries.count()} expired Interrogations")
        expired_interrogation_ids = [i_id for (i_id,) in expired_entries.with_entities(Interrogation.id).all()]
        leaked_form_ids = [
            form_id
            for (form_id,) in db.session.query(InterrogationForms.id).filter(InterrogationForms.i_id.in_(expired_interrogation_ids)).all()
        ]
        # Deleting the interrogation cascades to its forms at the database level,
        # so their 'interrogation:<form-id>' admission holds must be released here
        # before the cascade removes the rows that name them; otherwise a hold on a
        # form still processing at expiry leaks and depresses the payer's balance.
        release_reservations_for_business_ids(f"interrogation:{form_id}" for form_id in leaked_form_ids)
        expired_entries.delete()
        db.session.commit()
        # Restarts stale forms
        all_stale_forms = (
            db.session.query(
                InterrogationForms,
            )
            .filter(
                InterrogationForms.state == State.PROCESSING,
                cutoff_time > InterrogationForms.expiry,
            )
            .all()
        )
        for form in all_stale_forms:
            form.abort()
        if len(all_stale_forms) >= 1:
            db.session.commit()


@logger.catch(reraise=True)
def store_available_models():
    """Stores the retrieved model details as json horde-wide, expiring after 600 seconds"""
    with get_app().app_context():
        json_models = json.dumps(get_available_models())
        try:
            hr.horde_r_setex("models_cache", timedelta(seconds=600), json_models)
        except (TypeError, OverflowError) as err:
            logger.error(f"Failed serializing workers with error: {err}")


@logger.catch(reraise=True)
def store_totals():
    """Stores the calculated totals as json.
    This is never expired to avoid ending up with massive operations in case the thread dies.
    The totals hold the time of the count, so a reader can tell when they have stopped being refreshed.
    """
    with get_app().app_context():
        json_totals = json.dumps(count_totals())
        try:
            hr.horde_r_set(TOTALS_CACHE_NAME, json_totals)
        except (TypeError, OverflowError) as err:
            logger.error(f"Failed serializing totals with error: {err}")


@logger.catch(reraise=True)
def prune_stats():
    """Prunes performances which are too old"""
    with get_app().app_context():
        prune_expired_stats()


@logger.catch(reraise=True)
def apply_moderation_retention() -> None:
    """Apply moderation retention to prompt moderation evidence, worker reports and worker suspicion history.

    Runs on the quorum node. A tick repeats bounded retention passes while any step fills its batch, up to
    ``RETENTION_MAX_CATCHUP_CYCLES``, so a backlog drains at many batches a tick while each pass keeps its short
    transactions. Both bounds are read at the call, so a changed module value applies to the next tick.
    """
    from horde.database import prompt_moderation
    from horde.metrics import (
        moderation_retention_cycles,
        moderation_retention_rows,
        moderation_retention_saturation,
    )

    # A counter with no recordings exports no series, so increase()-based alerts could not see its first event; a zero
    # add per tick keeps the series present without changing its value.
    moderation_retention_saturation.add(0)
    batch_size = prompt_moderation.CLEANUP_BATCH_SIZE
    max_cycles = prompt_moderation.RETENTION_MAX_CATCHUP_CYCLES
    totals = dict.fromkeys(
        (
            "anonymized",
            "text_redacted",
            "ipaddr_redacted",
            "problem_jobs_deleted",
            "problem_job_ipaddr_redacted",
            "worker_suspicion_deleted",
            "restriction_ids_cleared",
        ),
        0,
    )
    cycles_used = 0
    with get_app().app_context(), logfire.span("horde.moderation.retention.tick") as tick_span:
        for _ in range(max_cycles):
            result = prompt_moderation.apply_evidence_retention(batch_size=batch_size)
            cycles_used += 1
            moderation_retention_cycles.add(1)
            for step in totals:
                count = getattr(result, step)
                totals[step] += count
                if count:
                    moderation_retention_rows.add(count, {"horde.step": step})
            if not result.filled_batch(batch_size):
                break
        else:
            # Every cycle ended with a full batch in some step, so rows past their windows likely remain and the pass
            # is falling behind.
            moderation_retention_saturation.add(1)
            logger.warning(
                f"Moderation retention used all {max_cycles} catch-up cycles with a full final batch "
                f"({sum(totals.values())} rows this tick); rows may be falling behind their windows",
            )
        tick_span.set_attribute("horde.moderation.retention.cycles", cycles_used)
        tick_span.set_attribute("horde.moderation.retention.rows", sum(totals.values()))
        if any(totals.values()):
            logger.info(
                f"Moderation evidence retention ({cycles_used} passes): anonymized {totals['anonymized']}, "
                f"removed text from {totals['text_redacted']}, "
                f"removed addresses from {totals['ipaddr_redacted']} events; "
                f"deleted {totals['problem_jobs_deleted']} worker reports, "
                f"removed addresses from {totals['problem_job_ipaddr_redacted']} worker reports; "
                f"deleted {totals['worker_suspicion_deleted']} worker suspicion events, "
                f"cleared the user ID of {totals['restriction_ids_cleared']} restriction decisions",
            )


@logger.catch(reraise=True)
def upload_moderation_evidence_text() -> None:
    """Move pending prompt evidence text to object storage and record the evidence gauges.

    Runs on the quorum node. A tick keeps uploading while a cycle fills its batch, up to
    ``EVIDENCE_UPLOAD_MAX_CATCHUP_CYCLES``. The gauges are sampled before the uploads, so they describe the backlog the
    job faces, and are recorded even when no evidence store is configured, so a growing backlog stays visible. A
    session-level advisory lock on a dedicated connection keeps a second process from uploading the same batch; no
    transaction is open while the job uploads.
    """
    from horde import r2
    from horde.database import prompt_moderation as evidence_db
    from horde.metrics import (
        moderation_evidence_oldest_pending_seconds,
        moderation_evidence_pending_rows,
        moderation_evidence_upload_failures,
        moderation_evidence_uploads,
        moderation_evidence_write_failures,
        moderation_observation_timestamp,
        moderation_rejecting_subjects,
        moderation_rejections_per_minute,
    )

    with get_app().app_context():
        health = evidence_db.pending_text_health()
        moderation_evidence_pending_rows.set(health["pending_rows"])
        moderation_evidence_oldest_pending_seconds.set(health["oldest_pending_seconds"])
        activity = evidence_db.recent_rejection_activity()
        moderation_rejections_per_minute.set(activity["rejections_per_minute"])
        moderation_rejecting_subjects.set(activity["rejecting_subjects"])
        # Every process keeps exporting the last value it set, so a former quorum node's stale gauges persist; the
        # timestamp lets recording rules pick the freshest process, as kudos_applier_observation_timestamp does.
        moderation_observation_timestamp.set(time.time())
        # Rare-event counters export nothing until they first change, so a zero add per tick keeps their series
        # visible to increase()-based alerts, as in apply_kudos_ledger.
        moderation_evidence_write_failures.add(0)
        moderation_evidence_upload_failures.add(0)
        moderation_evidence_uploads.add(0)
        if r2.evidence_client is None:
            return
        with db.engine.connect() as lock_connection:
            if not evidence_db.try_evidence_upload_lock(lock_connection):
                return
            try:
                for _ in range(evidence_db.EVIDENCE_UPLOAD_MAX_CATCHUP_CYCLES):
                    result = evidence_db.upload_pending_text(evidence_db.EVIDENCE_UPLOAD_BATCH_SIZE)
                    moderation_evidence_uploads.add(result.stored)
                    moderation_evidence_upload_failures.add(result.failed)
                    # A failed upload means the store is struggling; leave the rest for the next tick.
                    if result.failed or result.claimed < evidence_db.EVIDENCE_UPLOAD_BATCH_SIZE:
                        break
            finally:
                evidence_db.release_evidence_upload_lock(lock_connection)


# The compiled_* stats tables accumulate a new snapshot on each compile run (totals every minute,
# models daily) and are otherwise never pruned. Reads only ever use the latest snapshot, so we only
# need to retain a short rolling window.
COMPILED_STATS_RETENTION = timedelta(days=7)


@logger.catch(reraise=True)
def purge_account_links() -> None:
    """Delete account and network pairs last seen before the retention window, one bounded batch per tick."""
    from horde.account_links import purge_expired_account_links

    with get_app().app_context():
        purge_expired_account_links()
        db.session.commit()


@logger.catch(reraise=True)
def prune_compiled_stats():
    """Prunes old rows from the precompiled stats tables, always keeping the latest snapshot.

    The raw image_gen_stats/text_gen_stats tables are intentionally left untouched as they back the
    all-time `total` figures.
    """
    with get_app().app_context():
        now = datetime.utcnow()
        for model in (
            CompiledImageGenStatsTotals,
            CompiledImageGenStatsModels,
            CompiledTextGensStatsTotals,
            CompiledTextGenStatsModels,
        ):
            latest = db.session.query(db.func.max(model.created)).scalar()
            if latest is None:
                continue
            # Never delete the latest snapshot, even if it is older than the retention window (e.g. a
            # stalled compile job), so the read endpoints always have data to serve.
            cutoff = min(now - COMPILED_STATS_RETENTION, latest)
            deleted = db.session.query(model).filter(model.created < cutoff).delete(synchronize_session=False)
            if deleted:
                logger.info(f"Pruned {deleted} rows older than {cutoff} from {model.__tablename__}")
        db.session.commit()


@logger.catch(reraise=True)
def apply_kudos_ledger() -> None:
    """Fold the unapplied kudos ledger rows into the materialized balances.

    Runs on the quorum node as the single writer of the balance columns, and
    records the applier lag (now minus the last fold time) as an observable so
    a stalled applier surfaces as growing lag rather than silent balance freeze.

    A single tick keeps folding while a cycle drains a full batch, up to
    ``KUDOS_APPLIER_MAX_CATCHUP_CYCLES``, so a backlog clears at many batches per
    tick rather than one. Each fold is its own bounded transaction. Health is
    sampled once per tick, before the fold loop, so the recorded backlog and
    queue age describe the live inflow the applier is facing; sampling after the
    drain would report a near-empty queue regardless of load.
    """
    from horde.database import kudos_ledger
    from horde.database.kudos_ledger import kudos_applier_health
    from horde.metrics import (
        kudos_active_reservations,
        kudos_applier_batch_size,
        kudos_applier_cycles,
        kudos_applier_cycles_per_tick,
        kudos_applier_lag_seconds,
        kudos_applier_max_catchup_cycles,
        kudos_applier_observation_timestamp,
        kudos_applier_quarantined,
        kudos_applier_saturation,
        kudos_newest_quarantine_seconds,
        kudos_oldest_pending_seconds,
        kudos_oldest_pending_seconds_by_type,
        kudos_oldest_reservation_seconds,
        kudos_pending_rows,
        kudos_pending_rows_by_type,
        kudos_quarantined_rows,
        kudos_transfers_idempotent_replays,
    )

    with get_app().app_context():
        health = kudos_applier_health()
        kudos_pending_rows.set(health["pending_rows"])
        kudos_pending_rows_by_type.set(health["ledger_pending_rows"], {"horde.kudos.row_type": "currency"})
        kudos_pending_rows_by_type.set(health["stat_pending_rows"], {"horde.kudos.row_type": "stat"})
        kudos_oldest_pending_seconds_by_type.set(
            health["oldest_ledger_pending_seconds"] or 0,
            {"horde.kudos.row_type": "currency"},
        )
        kudos_oldest_pending_seconds_by_type.set(
            health["oldest_stat_pending_seconds"] or 0,
            {"horde.kudos.row_type": "stat"},
        )
        kudos_quarantined_rows.set(health["quarantined_rows"])
        kudos_newest_quarantine_seconds.set(health["newest_quarantined_seconds"] or 0)
        kudos_active_reservations.set(health["active_reservations"])
        kudos_applier_lag_seconds.set(health["heartbeat_seconds"] or 0)
        kudos_oldest_pending_seconds.set(health["oldest_pending_seconds"] or 0)
        kudos_oldest_reservation_seconds.set(health["oldest_reservation_seconds"] or 0)
        kudos_applier_batch_size.set(kudos_ledger.KUDOS_APPLIER_BATCH_SIZE)
        kudos_applier_max_catchup_cycles.set(kudos_ledger.KUDOS_APPLIER_MAX_CATCHUP_CYCLES)
        kudos_applier_observation_timestamp.set(time.time())
        # Rare-event counters are exported lazily: an interval with no
        # recordings ships nothing, so a counter that has never incremented has
        # no series at all and increase()-based panels and alerts cannot see
        # its first event (the one-time startup baseline in horde.metrics does
        # not survive the export path either). A zero add per tick keeps the
        # series warm without changing its value.
        kudos_applier_quarantined.add(0)
        kudos_transfers_idempotent_replays.add(0)
        cycles_used = 0
        folded_rows = 0
        with logfire.span("horde.kudos.applier.tick") as tick_span:
            for _ in range(kudos_ledger.KUDOS_APPLIER_MAX_CATCHUP_CYCLES):
                folded = kudos_ledger.apply_pending_kudos(batch_size=kudos_ledger.KUDOS_APPLIER_BATCH_SIZE)
                cycles_used += 1
                folded_rows += folded
                kudos_applier_cycles.add(1)
                # A long catch-up tick still proves which process currently
                # owns and advances the projector. Former quorum processes keep
                # their last synchronous-gauge values, so recording rules join
                # them to this freshest timestamp before selecting health.
                kudos_applier_observation_timestamp.set(time.time())
                # apply_pending_kudos committed a fresh heartbeat. Do not leave
                # the pre-tick lag value looking stale throughout a multi-minute
                # catch-up loop that is demonstrably making progress.
                kudos_applier_lag_seconds.set(0)
                if folded < kudos_ledger.KUDOS_APPLIER_BATCH_SIZE:
                    break
            else:
                # The loop exhausted its catch-up bound without a short final
                # batch, so unapplied rows likely remain: the applier is at
                # capacity and queue lag may be building.
                kudos_applier_saturation.add(1)
                logger.warning(
                    f"Kudos applier exhausted {kudos_ledger.KUDOS_APPLIER_MAX_CATCHUP_CYCLES} catch-up cycles "
                    f"with a full final batch ({folded_rows} rows folded this tick); lag may be building",
                )
            tick_span.set_attribute("horde.kudos.folded_rows", folded_rows)
            tick_span.set_attribute("horde.kudos.cycles", cycles_used)
            kudos_applier_cycles_per_tick.record(cycles_used)


_kudos_archive_loaded = False
"""Whether ``_kudos_archive`` was built from the environment in this process."""
_kudos_archive: "KudosArchive | None" = None
"""The kudos archive client for this process, or None when the archive is not configured."""


def _get_kudos_archive() -> "KudosArchive | None":
    """Return the process's kudos archive client, built from ``KUDOS_ARCHIVE_*`` on first use.

    Built once so an unconfigured archive logs its warning once per process, not once per tick.
    """
    global _kudos_archive, _kudos_archive_loaded
    if not _kudos_archive_loaded:
        from horde.kudos_archive import KudosArchive

        _kudos_archive = KudosArchive.from_environment()
        _kudos_archive_loaded = True
    return _kudos_archive


KUDOS_ARCHIVE_RECONCILIATION_INTERVAL = timedelta(hours=1)
"""How often ``reconcile_kudos_archive_catalog`` lists the archive.

An object goes missing only through a delete outside the horde or an interrupted eviction, and the drop checks every
object again before it removes anything. An hourly listing reports such a loss soon enough, and a slow store then costs
one listing an hour.
"""
KUDOS_ARCHIVE_STALE_UPLOAD_INTERVAL = timedelta(days=1)
"""How often ``abort_stale_kudos_archive_uploads`` lists the open multipart uploads.

An upload counts as stale only after ``STALE_UPLOAD_AGE`` (one day), and its parts cost only storage until then, so a
daily pass is enough.
"""

KUDOS_ARCHIVE_JOB_WAKE_INTERVAL = timedelta(seconds=60)
"""How often the archive job threads wake to check whether a run is due.

``PrimaryTimedFunction`` sleeps one whole interval while the node is not the quorum, and the quorum is usually not yet
known when the threads start. With a job's own interval as the thread interval, the first run after a start or a quorum
change would come an hour or a day late. The threads wake at this interval instead, and ``_kudos_archive_job_due``
limits each job to its own interval.
"""

_kudos_archive_job_last_runs: dict[str, float] = {}
"""The ``time.monotonic`` reading at each archive job's last run in this process, by job name."""


def _kudos_archive_job_due(job_name: str, interval: timedelta) -> bool:
    """Return whether ``interval`` has passed since the job's last run in this process, and record a run when it has.

    A job without a recorded run is due, so each job runs within ``KUDOS_ARCHIVE_JOB_WAKE_INTERVAL`` of the node first
    being the quorum. A run that fails is recorded as well, so a failing store is tried again after the job's interval.
    """
    now = time.monotonic()
    last_run = _kudos_archive_job_last_runs.get(job_name)
    if last_run is not None and now - last_run < interval.total_seconds():
        return False
    _kudos_archive_job_last_runs[job_name] = now
    return True


_kudos_archive_tier_bytes: "dict[ArchiveTier, int] | None" = None
"""The stored bytes of each archive tier from the last successful archive reconciliation, or None before one.

The SDK exports a synchronous gauge only for a collection in which it was set. ``kudos_retention_tick`` sets the tier
bytes gauge from these values on every tick, so the series is exported between the hourly listings.
"""


_kudos_archive_listed_at: float | None = None
"""The ``time.monotonic`` reading when ``_kudos_archive_tier_bytes`` was listed, or None before a listing.

The listing age gauge is set from it, so a store that has stopped responding shows as a growing age while the tier bytes
gauge still has its last values.
"""


def _record_kudos_archive_tier_bytes() -> None:
    """Set the tier bytes gauge and the listing age gauge from the last listed tier sizes, when there are any."""
    from horde.metrics import kudos_archive_listing_age, kudos_archive_tier_bytes

    if _kudos_archive_tier_bytes is None or _kudos_archive_listed_at is None:
        return
    kudos_archive_listing_age.set(time.monotonic() - _kudos_archive_listed_at)
    for tier, stored_bytes in _kudos_archive_tier_bytes.items():
        kudos_archive_tier_bytes.set(stored_bytes, {"horde.kudos.archive.tier": str(tier)})


@logger.catch(reraise=True)
def reconcile_kudos_archive_catalog() -> None:
    """Compare the kudos retention catalog with the archive listing and record the tier sizes (ADR 42).

    Runs on the quorum node every ``KUDOS_ARCHIVE_RECONCILIATION_INTERVAL``. See
    ``horde.database.kudos_retention.reconcile_archive_catalog``. Returns at once without an archive or in SQLite mode.
    When the listing fails, the tick keeps setting the tier bytes gauge from the last listed sizes.
    """
    global _kudos_archive_tier_bytes, _kudos_archive_listed_at
    if SQLITE_MODE:
        return
    archive = _get_kudos_archive()
    if archive is None:
        return
    if not _kudos_archive_job_due("reconciliation", KUDOS_ARCHIVE_RECONCILIATION_INTERVAL):
        return
    from horde.database.kudos_retention import reconcile_archive_catalog

    with get_app().app_context():
        tier_bytes = reconcile_archive_catalog(archive)
    if tier_bytes is None:
        return
    _kudos_archive_tier_bytes = tier_bytes
    _kudos_archive_listed_at = time.monotonic()
    _record_kudos_archive_tier_bytes()


@logger.catch(reraise=True)
def abort_stale_kudos_archive_uploads() -> None:
    """Abort the kudos archive multipart uploads that a killed process left open (ADR 42).

    Runs on the quorum node every ``KUDOS_ARCHIVE_STALE_UPLOAD_INTERVAL``, without the retention lock. See
    ``horde.database.kudos_retention.abort_stale_archive_uploads``. Returns at once without an archive or in SQLite mode.
    """
    if SQLITE_MODE:
        return
    archive = _get_kudos_archive()
    if archive is None:
        return
    if not _kudos_archive_job_due("stale_uploads", KUDOS_ARCHIVE_STALE_UPLOAD_INTERVAL):
        return
    from horde.database.kudos_retention import abort_stale_archive_uploads

    abort_stale_archive_uploads(archive)


@logger.catch(reraise=True)
def kudos_retention_tick() -> None:
    """Make one kudos retention transition and record the retention gauges (ADR 42).

    Runs on the quorum node. The tick creates upcoming event partitions, expires idempotency keys and, when retention
    is enabled, moves one unit one step; see ``horde.database.kudos_retention.run_retention_tick``. The gauges are
    sampled after the step, so they show the state the step left.
    """
    from horde.database.kudos_retention import (
        KUDOS_RETENTION_POLICY,
        STEP_TABLE,
        dump_attempt_failed,
        retention_health,
        retention_outcome_warning,
        run_retention_tick,
    )
    from horde.enums import KudosRetentionDataset
    from horde.kudos_archive import ArchiveTier
    from horde.metrics import (
        kudos_archive_budget_bytes,
        kudos_retention_blocked_units,
        kudos_retention_dump_failures,
        kudos_retention_held_partitions,
        kudos_retention_oldest_eligible_age,
        kudos_retention_partition_coverage,
        kudos_retention_pending_units,
        kudos_retention_restored_partitions,
        kudos_retention_steps,
    )

    archive = _get_kudos_archive()
    with get_app().app_context(), logfire.span("horde.kudos.retention.tick") as tick_span:
        result = run_retention_tick(archive=archive)
        step = None
        if result.dataset is not None and result.from_state is not None:
            step = STEP_TABLE[result.dataset].get(result.from_state)
        step_attributes = {
            "horde.kudos.dataset": str(result.dataset or "none"),
            "horde.kudos.retention.step": str(step or "none"),
            "horde.kudos.retention.outcome": str(result.outcome),
        }
        # Blocked and failed ticks are rare. A counter with no recordings exports no series, so a zero add per tick
        # keeps those series present for increase()-based alerts without changing their values.
        for dataset in KudosRetentionDataset:
            for rare_outcome in ("blocked", "failed"):
                kudos_retention_steps.add(
                    0,
                    {
                        "horde.kudos.dataset": str(dataset),
                        "horde.kudos.retention.step": "none",
                        "horde.kudos.retention.outcome": rare_outcome,
                    },
                )
            kudos_retention_dump_failures.add(0, {"horde.kudos.dataset": str(dataset)})
        if dump_attempt_failed(result):
            kudos_retention_dump_failures.add(1, {"horde.kudos.dataset": str(result.dataset)})
        kudos_retention_steps.add(1, step_attributes)
        tick_span.set_attributes(step_attributes)
        warning = retention_outcome_warning(result)
        if warning is not None:
            # LOG CONTRACT: the line starts with RETENTION_BLOCKED_LOG_PREFIX ("Kudos retention blocked") or
            # RETENTION_DUMP_FAILED_LOG_PREFIX ("Kudos retention dump failed") from horde.database.kudos_retention.
            logger.warning(warning)
        health = retention_health()
        for dataset, age_seconds in health["oldest_eligible_age_seconds"].items():
            kudos_retention_oldest_eligible_age.set(age_seconds or 0, {"horde.kudos.dataset": str(dataset)})
        # Every reason is set, at zero when no unit has it, so an alert on one reason has a series before its first block.
        for block_reason, blocked_count in health["blocked_units_by_reason"].items():
            kudos_retention_blocked_units.set(blocked_count, {"horde.kudos.block_reason": str(block_reason)})
        kudos_retention_partition_coverage.set(1 if health["partition_coverage_ok"] else 0)
        kudos_retention_held_partitions.set(health["held_partitions"])
        kudos_retention_restored_partitions.set(len(health["restored_partitions"]))
        for dataset, pending_count in health["pending_units_by_dataset"].items():
            kudos_retention_pending_units.set(pending_count, {"horde.kudos.dataset": str(dataset)})
        if archive is None:
            return
        for tier in ArchiveTier:
            tier_budget = KUDOS_RETENTION_POLICY.budget_for(tier)
            if tier_budget is not None:
                kudos_archive_budget_bytes.set(tier_budget, {"horde.kudos.archive.tier": str(tier)})
        # The tier sizes come from the hourly archive reconciliation. Setting them again here keeps the series exported
        # between listings without an archive request from the tick.
        _record_kudos_archive_tier_bytes()


# How many performance samples per worker back the materialized ``workers.speed``
# average. Submits append without bound; the refresh below trims the surplus.
WORKER_SPEED_SAMPLE_LIMIT = 20
# How far back the refresh looks for newly appended samples. Deliberately several
# times the 30 second scheduling interval so a skipped or slow tick, or clock skew
# between the appending web nodes and the quorum node, still leaves every new sample
# inside the following tick's window. Overlap only costs recomputing an average that
# lands on the same value.
WORKER_SPEED_SAMPLE_WINDOW = timedelta(seconds=180)
# Reproduces the per-worker-type baseline of the 5.0.4 speed migration: image worker
# types are credited one megapixelstep per second, everything else one thing per
# second, before any sample exists to average.
WORKER_SPEED_IMAGE_TYPES = ("stable_worker", "worker", "worker_template")
# Upper bound on how many workers rows a single speed-refresh UPDATE locks. The
# refresh rewrites every recently active worker, which at fleet scale is close to
# every worker row a pop check-in or the kudos applier fold also updates. One
# fleet-wide UPDATE stalls mid-statement whenever it collides with either of
# those writers, and while stalled it already holds exclusive locks on the rows
# it has reached, so every check-in queues behind it for the full stall. Small
# chunks committed individually keep each hold window to a few milliseconds.
WORKER_SPEED_REFRESH_CHUNK = 100


@logger.catch(reraise=True)
def refresh_worker_speeds() -> None:
    """Retain the newest performance samples and rematerialize ``workers.speed``.

    ``workers.speed`` is the rolling average throughput of a worker's most recent
    ``WORKER_SPEED_SAMPLE_LIMIT`` samples, stored on the row so pop candidate
    filters read a plain column. Submits only append a sample; both the retention
    and the average belong here, on the quorum node, as a handful of set-based
    statements rather than a count, a prune and an aggregate inside every submit
    transaction.

    The stored average therefore trails the newest sample by up to one scheduling
    interval. ``speed`` feeds pop-side scheduling heuristics off an average of the
    last twenty jobs, so an average of that window computed seconds ago carries the
    same information as one computed now.

    Only workers with a sample inside ``WORKER_SPEED_SAMPLE_WINDOW`` are touched.
    A worker's sample set changes only when it submits, so a quiet worker's stored
    speed is already correct and rewriting it would put every workers row under an
    exclusive lock on every tick.

    The rewrite runs as chunked UPDATEs of ``WORKER_SPEED_REFRESH_CHUNK`` workers,
    each committed before the next, so the row locks it takes never cover the whole
    active fleet at once; pop check-ins and the kudos applier fold update the same
    rows concurrently and must only ever wait out one chunk. The prune commits
    first on its own: retention and the average need no shared atomicity, since a
    sample appended between the two only moves the average toward a value a later
    tick would store anyway.
    """
    with get_app().app_context():
        cutoff = datetime.utcnow() - WORKER_SPEED_SAMPLE_WINDOW
        recent_worker_id_list = [
            row[0] for row in db.session.query(WorkerPerformance.worker_id).filter(WorkerPerformance.created >= cutoff).distinct().all()
        ]
        if not recent_worker_id_list:
            return
        recent_worker_ids = (
            db.session.query(WorkerPerformance.worker_id).filter(WorkerPerformance.created >= cutoff).distinct().scalar_subquery()
        )
        # Rank within each worker rather than per worker in Python: one pass over the
        # sample rows of the recently active workers yields every surplus id.
        # ``id`` breaks ties on ``created`` so two samples stamped in the same instant
        # cannot make the retained set depend on scan order.
        ranked = (
            db.session.query(
                WorkerPerformance.id.label("id"),
                func.row_number()
                .over(
                    partition_by=WorkerPerformance.worker_id,
                    order_by=(WorkerPerformance.created.desc(), WorkerPerformance.id.desc()),
                )
                .label("recency"),
            )
            .filter(WorkerPerformance.worker_id.in_(recent_worker_ids))
            .subquery()
        )
        surplus_ids = db.session.query(ranked.c.id).filter(ranked.c.recency > WORKER_SPEED_SAMPLE_LIMIT).scalar_subquery()
        pruned = db.session.query(WorkerPerformance).filter(WorkerPerformance.id.in_(surplus_ids)).delete(synchronize_session=False)
        db.session.commit()
        workers_table = WorkerTemplate.__table__
        retained_average = (
            db.session.query(func.avg(WorkerPerformance.performance))
            .filter(WorkerPerformance.worker_id == workers_table.c.id)
            .correlate(workers_table)
            .scalar_subquery()
        )
        # NULLIF folds a zero average into the no-samples case: speed is a divisor in
        # ProcessingGeneration.get_seconds_needed, so a stored zero raises there.
        refreshed_speed = func.coalesce(
            func.nullif(retained_average, 0),
            case(
                (
                    workers_table.c.worker_type.in_(WORKER_SPEED_IMAGE_TYPES),
                    SPEED_BASELINE_THINGS_PER_SEC * hv.thing_divisors["image"],
                ),
                else_=SPEED_BASELINE_THINGS_PER_SEC * hv.thing_divisors["text"],
            ),
        )
        refreshed = 0
        for start in range(0, len(recent_worker_id_list), WORKER_SPEED_REFRESH_CHUNK):
            chunk = recent_worker_id_list[start : start + WORKER_SPEED_REFRESH_CHUNK]
            refreshed += db.session.execute(
                update(workers_table)
                .where(workers_table.c.id.in_(chunk))
                .values(speed=refreshed_speed)
                .execution_options(synchronize_session=False),
            ).rowcount
            db.session.commit()
            # A worker's row shows its speed as ``performance``. A worker can stop checking in before the job stores the
            # average of its last samples, and the worker list job rewrites only active workers.
            mark_worker_rows_dirty([str(worker_id) for worker_id in chunk])
        if pruned or refreshed:
            logger.debug(f"Refreshed speed on {refreshed} workers and pruned {pruned} surplus performance samples")


PATREON_ACTIVE_STATUS: str = "active_patron"
"""Include Patreon members with this `patron_status` in the report."""

STRIPE_ACTIVE_STATUS: str = "active"
"""Include Stripe subscriptions with this `status` in the report."""

STRIPE_MONTHS_OF_INTERVAL: dict[str, int] = {
    "month": 1,
    "year": 12,
}
"""Months per Stripe billing interval. Daily and weekly prices do not convert to whole months."""

LOGGED_SUPPORTER_PROBLEM_LABELS: dict[SupporterProblem, str] = {
    SupporterProblem.UNLINKED: "unlinked",
    SupporterProblem.UNREADABLE: "unreadable",
    SupporterProblem.UNKNOWN_TIER: "unknown tier",
    SupporterProblem.NO_ALIAS: "credited tier without an alias",
}
"""Warn about problems that can prevent a grant or public credit. Other labels appear only in the report."""


class SupporterRefreshProblems:
    """Group problems by member or subscription ID to keep names and email addresses out of logs."""

    def __init__(self) -> None:
        self._supporter_ids: dict[SupporterProblem, list[str]] = {}

    def add(self, problem: SupporterProblem, supporter_id: str) -> None:
        """Record a problem for one membership.

        Args:
            problem: The problem found for the supporter.
            supporter_id: The ID of the member or subscription at the support service.
        """
        self._supporter_ids.setdefault(problem, []).append(supporter_id)

    def has(self, problem: SupporterProblem, supporter_id: str) -> bool:
        """Return True when the supporter is listed under the problem."""
        return supporter_id in self._supporter_ids.get(problem, [])

    def of_supporter(self, supporter_id: str) -> tuple[SupporterProblem, ...]:
        """Return this membership's problems in the order of `SupporterProblem`."""
        return order_problems({problem for problem in self._supporter_ids if self.has(problem, supporter_id)})

    def _by_label(self) -> dict[str, list[str]]:
        """Group affected IDs by warning label and sort them to make comparisons independent of input order."""
        return {
            label: sorted(self._supporter_ids[problem])
            for problem, label in LOGGED_SUPPORTER_PROBLEM_LABELS.items()
            if self._supporter_ids.get(problem)
        }

    def log(self, service: SupportService) -> None:
        """Log the problems as one warning when they differ from the previous refresh of the service.

        The same supporters are found on every refresh until a maintainer acts, and a warning repeated on every refresh
        would hide a new problem. Unchanged problems are logged at debug level.

        Args:
            service: The service that was refreshed.
        """
        service_name = service.value.capitalize()
        problems_by_label = self._by_label()
        previous_problems_by_label = _previous_supporter_problems.get(service, {})
        _previous_supporter_problems[service] = problems_by_label
        if not problems_by_label:
            if previous_problems_by_label:
                logger.info(f"{service_name} supporters: the problems of the previous refresh are resolved")
            return
        listed_problems = ", ".join(f"{label} {supporter_ids}" for label, supporter_ids in problems_by_label.items())
        message = f"{service_name} supporters who may not get their benefits: {listed_problems}"
        if problems_by_label == previous_problems_by_label:
            logger.debug(message)
        else:
            logger.warning(message)


_previous_supporter_problems: dict[SupportService, dict[str, list[str]]] = {}
"""The problems found by the previous refresh of each support service in this process.

The memory is not shared between nodes or kept over a restart, so a node repeats the warning once after it starts.
"""


def _parse_supporter_user_id(raw_user_id: str | int) -> int:
    """Parse a Horde user ID entered as `5`, `"5"` or `"name#5"`."""
    return int(str(raw_user_id).split("#")[-1])


@dataclass(frozen=True)
class _PatreonBilling:
    """Patreon billing period, entitlement and highest-priced tier."""

    reported_amount: float
    """Patreon entitlement for one billing period in currency units."""
    months_between_charges: int
    """The number of months covered by one payment."""
    monthly_amount: float
    """Monthly amount used to calculate benefits."""
    tier_title: str | None
    """The title of the entitled tier with the highest listed price, or None without a tier or a title."""


def _read_patreon_billing(member: Any) -> _PatreonBilling:
    """Return the billing values of a Patreon member.

    The cache entry and the supporter report both read the values here, so that they cannot differ.

    Raises:
        ValueError: A number in the record is invalid.
        TypeError: The record does not have an amount.
    """
    entitled_tiers = [tier for tier in member.relationship("currently_entitled_tiers") or [] if tier is not None]
    reported_amount = member.attribute("currently_entitled_amount_cents") / 100
    months_between_charges = int(member.attribute("pledge_cadence") or 1)
    highest_tier = max(entitled_tiers, key=lambda tier: tier.attribute("amount_cents") or 0, default=None)
    return _PatreonBilling(
        reported_amount=reported_amount,
        months_between_charges=months_between_charges,
        monthly_amount=patreon_monthly_amount(
            reported_amount=reported_amount,
            months_between_charges=months_between_charges,
            tier_amounts=[(tier.attribute("amount_cents") or 0) / 100 for tier in entitled_tiers],
        ),
        tier_title=highest_tier.attribute("title") if highest_tier is not None else None,
    )


def _parse_patreon_member(member: Any) -> tuple[int, dict[str, Any]] | None:
    """Return the Horde user ID and the cache entry of a Patreon member, or None when the note does not have a user ID.

    Raises:
        ValueError: The note is not a JSON object, or a number in the record is invalid.
        TypeError: The record does not have an amount.
    """
    raw_note = member.attribute("note")
    if raw_note in [None, ""]:
        return None
    note = json.loads(raw_note)
    if not isinstance(note, dict):
        raise ValueError("The note is not a JSON object")
    if note.get("stable_id") in [None, ""]:
        return None
    member_dict = {
        "name": member.attribute("full_name"),
        "email": member.attribute("email"),
        "entitlement_amount": _read_patreon_billing(member).monthly_amount,
    }
    if "alias" in note:
        member_dict["alias"] = note["alias"]
    if "sponsor_link" in note:
        member_dict["sponsor_link"] = note["sponsor_link"]
    return _parse_supporter_user_id(note["stable_id"]), member_dict


def _duplicate_supporter_ids(linked_user_ids: dict[str, int]) -> set[str]:
    """Return all membership IDs linked to users with multiple memberships in this refresh.

    Args:
        linked_user_ids: The Horde user ID of each linked supporter of the refresh, by supporter ID.
    """
    membership_counts = Counter(linked_user_ids.values())
    return {supporter_id for supporter_id, user_id in linked_user_ids.items() if membership_counts[user_id] > 1}


def _patreon_report_entries(
    *,
    members: list[Any],
    linked_user_ids: dict[str, int],
    problems: SupporterRefreshProblems,
) -> list[SupporterReportEntry]:
    """Return one report entry per active member in Patreon response order.

    Args:
        members: Every member returned by Patreon, of any status.
        linked_user_ids: The Horde user ID of each member written to the cache, by member ID, in the order written.
        problems: The problems found by the refresh.
    """
    duplicate_member_ids = _duplicate_supporter_ids(linked_user_ids)
    # The cache keeps one entry for each user, so the last member written for a user is the one in effect.
    member_id_in_effect = {user_id: member_id for member_id, user_id in linked_user_ids.items()}
    entries = []
    for member in members:
        if member.attribute("patron_status") != PATREON_ACTIVE_STATUS:
            continue
        member_id = member.id()
        user_id = linked_user_ids.get(member_id)
        member_problems = set(problems.of_supporter(member_id))
        if member_id in duplicate_member_ids:
            member_problems.add(SupporterProblem.DUPLICATE)
        try:
            billing = _read_patreon_billing(member)
        except (ValueError, TypeError) as err:
            # The cache skips members without a note, so this may be the first attempt to read their billing data.
            logger.debug(f"The billing of Patreon member {member_id} could not be read: {type(err).__name__}")
            member_problems.add(SupporterProblem.UNREADABLE)
            billing = None
        entries.append(
            SupporterReportEntry(
                source_id=member_id,
                name=member.attribute("full_name") or None,
                email=member.attribute("email") or None,
                user_id=user_id,
                linked_by=SupporterLink.NOTE if user_id is not None else None,
                tier=billing.tier_title if billing else None,
                months_between_charges=billing.months_between_charges if billing else None,
                reported_amount=billing.reported_amount if billing else None,
                monthly_amount=billing.monthly_amount if billing else None,
                in_effect=user_id is not None and member_id_in_effect[user_id] == member_id,
                problems=order_problems(member_problems),
            ),
        )
    return entries


@logger.catch(reraise=True)
@recording_refresh_failure(SupportService.PATREON)
def store_patreon_members():
    if patreon is None:
        logger.debug("patreon library not installed, skipping store_patreon_members")
        return
    if not os.getenv("PATREON_CREATOR_ACCESS_TOKEN"):
        return
    api_client = patreon.API(os.getenv("PATREON_CREATOR_ACCESS_TOKEN"))
    # campaign_id = api_client.get_campaigns(10).data()[0].id()
    if api_client is None:
        logger.error("Failed to get patreon API client")
        return
    cursor = None
    members = []
    while True:
        members_response = api_client.get_campaigns_by_id_members(
            77119,
            100,
            cursor=cursor,
            includes=["user", "currently_entitled_tiers"],
            fields={
                # See patreon/schemas/member.py
                "member": [
                    "patron_status",
                    "full_name",
                    "email",
                    "currently_entitled_amount_cents",
                    "pledge_cadence",
                    "note",
                ],
                "tier": [
                    "amount_cents",
                    "title",
                ],
            },
        )
        if isinstance(members_response, dict) and "data" not in members_response:
            logger.error(
                f"Unexpected response received from patreon: {members_response}",
            )
            record_refresh_failure(service=SupportService.PATREON, error_class=UNEXPECTED_RESPONSE_ERROR_CLASS)
            return
        members += members_response.data()
        if members_response.json_data.get("links") is None:
            # Avoid Exception: ('Provided cursor path did not result in a link' ..
            break
        cursor = api_client.extract_cursor(members_response)
    active_members = {}
    linked_user_ids: dict[str, int] = {}
    problems = SupporterRefreshProblems()
    for member in members:
        if member.attribute("patron_status") != PATREON_ACTIVE_STATUS:
            continue
        try:
            parsed_member = _parse_patreon_member(member)
        except (ValueError, TypeError):
            # One unreadable record must not keep the other supporters out of the cache.
            problems.add(SupporterProblem.UNREADABLE, member.id())
            continue
        if parsed_member is None:
            problems.add(SupporterProblem.UNLINKED, member.id())
            continue
        user_id, member_dict = parsed_member
        benefits = patreon_benefits(member_dict["entitlement_amount"])
        if not benefits.is_known_tier:
            problems.add(SupporterProblem.UNKNOWN_TIER, member.id())
        if benefits.credit is not SupporterCredit.NONE and PatreonCache.credited_name(member_dict) is None:
            problems.add(SupporterProblem.NO_ALIAS, member.id())
        active_members[user_id] = member_dict
        linked_user_ids[member.id()] = user_id
    problems.log(SupportService.PATREON)
    cached_patreons = json.dumps(active_members)
    logger.info(
        f"patreon_cache ({len(active_members)}): {sorted(active_members.keys())}",
    )
    hr.horde_r_set("patreon_cache", cached_patreons)
    # Write the cache first so a report failure cannot interrupt the benefits update.
    save_supporter_report(
        service=SupportService.PATREON,
        build_entries=lambda: _patreon_report_entries(members=members, linked_user_ids=linked_user_ids, problems=problems),
    )


# The largest page Stripe will serve for a list endpoint. Asking for it keeps a
# full supporter refresh to as few round-trips as the API allows.
STRIPE_MAX_PAGE_SIZE = 100


def _read_stripe_subscription(subscription_data: dict[str, Any], product_names: dict[str, str]) -> dict[str, Any]:
    """Return the cache entry of a Stripe subscription, with the Horde user ID as written in the metadata.

    Args:
        subscription_data: The subscription, as a dictionary.
        product_names: The product names found so far by product ID. A product that is not there is fetched and added.

    Raises:
        KeyError: The subscription does not have a product or a customer.
        IndexError: The subscription does not have an item.
        TypeError: A part of the subscription does not have the expected type.
        stripe.InvalidRequestError: Stripe does not have the product or the customer.
    """
    product_id = subscription_data["items"]["data"][0]["price"]["product"]
    if product_id not in product_names:
        product_names[product_id] = stripe.Product.retrieve(product_id).to_dict()["name"]
    metadata = subscription_data.get("metadata", {})
    customer_data = stripe.Customer.retrieve(subscription_data["customer"]).to_dict()
    return {
        "product_name": product_names[product_id],
        "email": customer_data.get("email", "Unknown"),
        "name": customer_data.get("name", "Unknown"),
        "horde_id": (metadata.get("horde_id") if metadata.get("horde_id") else metadata.get("horde")),
        "alias": metadata.get("alias"),
        "sponsor_link": metadata.get("sponsor_link"),
        "status": subscription_data["status"],
    }


def _stripe_months_between_charges(subscription_data: dict[str, Any]) -> int | None:
    """Return the number of months covered by one payment of a subscription, or None for a period not in months.

    Raises:
        KeyError: The subscription does not have a price.
        IndexError: The subscription does not have an item.
        TypeError: A part of the subscription does not have the expected type.
        ValueError: The count of the period is not a number.
        AttributeError: The price is not a dictionary.
    """
    recurring = subscription_data["items"]["data"][0]["price"].get("recurring") or {}
    if recurring.get("interval") not in STRIPE_MONTHS_OF_INTERVAL:
        return None
    return STRIPE_MONTHS_OF_INTERVAL[recurring["interval"]] * int(recurring.get("interval_count") or 1)


def _stripe_report_entries(
    *,
    subscriptions: list[dict[str, Any]],
    members_by_subscription_id: dict[str, dict[str, Any]],
    linked_user_ids: dict[str, int],
    problems: SupporterRefreshProblems,
) -> list[SupporterReportEntry]:
    """Return one report entry per active subscription in Stripe response order.

    Args:
        subscriptions: Every subscription returned by Stripe, of any status.
        members_by_subscription_id: The cache entry of each subscription that could be read, by subscription ID.
        linked_user_ids: The Horde user ID of each subscription written to the cache, by subscription ID, in the order
            written.
        problems: The problems found by the refresh.
    """
    duplicate_subscription_ids = _duplicate_supporter_ids(linked_user_ids)
    # The cache keeps one entry for each user, so the last subscription written for a user is the one in effect.
    subscription_id_in_effect = {user_id: subscription_id for subscription_id, user_id in linked_user_ids.items()}
    entries = []
    for subscription_data in subscriptions:
        if subscription_data.get("status") != STRIPE_ACTIVE_STATUS:
            continue
        subscription_id = subscription_data["id"]
        member = members_by_subscription_id.get(subscription_id)
        user_id = linked_user_ids.get(subscription_id)
        subscription_problems = set(problems.of_supporter(subscription_id))
        if subscription_id in duplicate_subscription_ids:
            subscription_problems.add(SupporterProblem.DUPLICATE)
        linked_by = None
        if user_id is not None:
            was_linked_by_email = problems.has(SupporterProblem.LINKED_BY_EMAIL, subscription_id)
            linked_by = SupporterLink.EMAIL if was_linked_by_email else SupporterLink.METADATA
        try:
            months_between_charges = _stripe_months_between_charges(subscription_data)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as err:
            # The refresh already lists a subscription without an item or a price as unreadable.
            logger.debug(f"The billing period of Stripe subscription {subscription_id} could not be read: {type(err).__name__}")
            months_between_charges = None
        entries.append(
            SupporterReportEntry(
                source_id=subscription_id,
                name=(member["name"] or None) if member else None,
                email=(member["email"] or None) if member else None,
                user_id=user_id,
                linked_by=linked_by,
                tier=member["product_name"] if member else None,
                months_between_charges=months_between_charges,
                in_effect=user_id is not None and subscription_id_in_effect[user_id] == subscription_id,
                problems=order_problems(subscription_problems),
            ),
        )
    return entries


@logger.catch(reraise=True)
@recording_refresh_failure(SupportService.STRIPE)
def store_stripe_members():
    if stripe is None:
        logger.debug("stripe library not installed, skipping store_stripe_members")
        return
    if not os.environ.get("STRIPE_API_KEY"):
        return
    stripe.api_key = os.environ.get("STRIPE_API_KEY")
    # Stripe serves list endpoints one page at a time and iterating the returned
    # list object walks only the page already in hand, so a plain iteration
    # silently drops every supporter past the first page. auto_paging_iter
    # follows the cursor; the page size is the maximum Stripe accepts, which
    # bounds how many round-trips a full refresh costs.
    subscriptions = stripe.Subscription.list(limit=STRIPE_MAX_PAGE_SIZE).auto_paging_iter()
    members = []
    subscriptions_read: list[dict[str, Any]] = []
    linked_user_ids: dict[str, int] = {}
    # Supporters concentrate onto a handful of products, so resolving each
    # product once per refresh keeps the request count proportional to the tiers
    # on offer rather than to the number of subscribers.
    product_names: dict[str, str] = {}
    problems = SupporterRefreshProblems()
    for subscription in subscriptions:
        subscription_data = subscription.to_dict()
        subscriptions_read.append(subscription_data)
        try:
            member = _read_stripe_subscription(subscription_data, product_names)
        except (KeyError, IndexError, TypeError, stripe.InvalidRequestError):
            # Only an error that belongs to this record is skipped. A connection, authentication, rate limit or server
            # error is raised and stops the refresh. The previous cache then stays in place, so an outage at Stripe does
            # not remove the benefits of any supporter.
            if subscription_data.get("status") == STRIPE_ACTIVE_STATUS:
                problems.add(SupporterProblem.UNREADABLE, subscription_data["id"])
            continue
        members.append((subscription_data["id"], member))
    active_members = {}
    with get_app().app_context():
        for subscription_id, member in members:
            if member["status"] != STRIPE_ACTIVE_STATUS:
                continue
            # If we do not have a user ID or email, we cannot use it
            if member.get("horde_id") in [None, ""]:
                if member.get("email") in [None, ""]:
                    problems.add(SupporterProblem.UNLINKED, subscription_id)
                    continue
                existing_user = find_user_by_contact(member["email"])
                if existing_user is None:
                    problems.add(SupporterProblem.UNLINKED, subscription_id)
                    continue
                member["horde_id"] = existing_user.get_unique_alias()
                problems.add(SupporterProblem.LINKED_BY_EMAIL, subscription_id)
            try:
                user_id = _parse_supporter_user_id(member["horde_id"])
            except ValueError:
                # One unreadable record must not keep the other supporters out of the cache.
                problems.add(SupporterProblem.UNREADABLE, subscription_id)
                continue
            benefits = stripe_benefits(member["product_name"])
            if not benefits.is_known_tier:
                problems.add(SupporterProblem.UNKNOWN_TIER, subscription_id)
            if benefits.credit is not SupporterCredit.NONE and StripeCache.credited_name(member) is None:
                problems.add(SupporterProblem.NO_ALIAS, subscription_id)
            active_members[user_id] = member
            linked_user_ids[subscription_id] = user_id
    problems.log(SupportService.STRIPE)
    cached_stripe = json.dumps(active_members)
    logger.info(
        f"stripe_cache ({len(active_members)}): {sorted(active_members.keys())}",
    )
    hr.horde_r_set("stripe_cache", cached_stripe)
    # Write the cache first so a report failure cannot interrupt the benefits update.
    save_supporter_report(
        service=SupportService.STRIPE,
        build_entries=lambda: _stripe_report_entries(
            subscriptions=subscriptions_read,
            members_by_subscription_id=dict(members),
            linked_user_ids=linked_user_ids,
            problems=problems,
        ),
    )


@logger.catch(reraise=True)
def increment_extra_priority():
    """Increases the priority of every WP currently in the queue by 50 kudos"""
    # This runs every 10s. The original implementation issued one UPDATE *and
    # one commit per waiting prompt*, so the cost scaled linearly with queue
    # depth and turned a backlog into a per-tick storm of tiny transactions
    # that held pool connections and drove CPU/pool pressure.
    #
    # We now walk the queue in id-ordered chunks and lock each chunk with
    # SELECT ... FOR UPDATE SKIP LOCKED before updating it:
    #   * Chunking collapses the per-WP round-trips into one UPDATE per chunk.
    #   * Locking in a stable id order + SKIP LOCKED means we never *wait* on a
    #     row another transaction holds, so we can't deadlock with the WP delete
    #     thread (the reason the original used per-row commits). Rows currently
    #     locked by the deleter are simply skipped this pass and picked up on
    #     the next 10s tick.
    #   * Keyset pagination (id > last_id) guarantees forward progress even when
    #     rows are skipped, so the loop always terminates.
    chunk_size = 250
    with get_app().app_context():
        for wp_class in [ImageWaitingPrompt, TextWaitingPrompt]:
            last_id = None
            while True:
                id_query = db.session.query(wp_class.id).filter(
                    wp_class.live_queue_condition(),
                )
                if last_id is not None:
                    id_query = id_query.filter(wp_class.id > last_id)
                locked_ids = [row.id for row in id_query.order_by(wp_class.id.asc()).limit(chunk_size).with_for_update(skip_locked=True)]
                if not locked_ids:
                    break
                last_id = locked_ids[-1]
                db.session.query(wp_class).filter(wp_class.id.in_(locked_ids)).update(
                    {wp_class.extra_priority: wp_class.extra_priority + 50},
                    synchronize_session=False,
                )
                db.session.commit()


@logger.catch(reraise=True)
def store_compiled_filter_regex():
    """Compiles each filter as a final regex and stores it in redit"""
    with get_app().app_context():
        for filter_id in [10, 11, 20]:
            rfilter = compile_regex_filter(filter_id)
            # Empty string means compilation error
            if rfilter == "":
                continue
            # We don't expire filters once set, to avoid ever losing the cache and letting prompts through
            hr.horde_r_set(f"filter_{filter_id}", rfilter)


@logger.catch(reraise=True)
def store_compiled_filter_regex_replacements():
    """Compiles all regex and their replacements and stores them in redis"""
    with get_app().app_context():
        replacements = retrieve_regex_replacements(10)
        # We don't expire filters once set, to avoid ever losing the cache and letting prompts through
        hr.horde_r_set("cached_regex_replacements", json.dumps(replacements))


@logger.catch(reraise=True)
def store_known_image_models():
    """Stores the known image models in the database"""
    from horde.classes.stable.known_image_models import (
        add_known_image_models_from_records,
        delete_any_unspecified_image_models,
    )
    from horde.model_reference import model_reference

    with get_app().app_context():
        if model_reference.reference:
            logger.debug("Storing known image models from the model reference")
            add_known_image_models_from_records(model_reference.reference)
            delete_any_unspecified_image_models(list(model_reference.reference.keys()))

        else:
            logger.debug("No known image models to store from the model reference")


def publish_model_reference_snapshot():
    """Have the elected AI-Horde instance refresh the fleet's Redis snapshot once it is due."""
    from horde.model_reference import model_reference

    if not model_reference.publish_fleet_snapshot_if_due():
        # Let PrimaryTimedFunction use its ten-second failure retry instead of
        # waiting for the next poll.
        raise RuntimeError("The fleet image-reference snapshot was not published.")


def refresh_passkeys():
    with get_app().app_context():
        return get_all_users_passkeys()
