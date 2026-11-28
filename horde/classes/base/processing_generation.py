# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import queue
import random
import threading
import time
from datetime import datetime
from decimal import Decimal
from typing import Any

import logfire
from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql import expression

from horde.classes.base.kudos import kudos_event
from horde.classes.base.stats import build_fulfilment_records
from horde.enums import RequestTerminalOutcome
from horde.flask import SQLITE_MODE, db
from horde.logger import logger
from horde.outbound import HTTPS_SCHEMES, OutboundRequestRefused, OutboundResponseTooLarge, send_public_request
from horde.request_scheduling import CapacityReturn, record_capacity_return, record_request_completion_forecast
from horde.utils import get_db_uuid

uuid_column_type = lambda: UUID(as_uuid=True) if not SQLITE_MODE else db.String(36)  # FIXME # noqa E731
json_column_type = JSONB if not SQLITE_MODE else JSON

# Generation and interrogation webhooks deliver through this bounded queue
# instead of on the submit request path: a slow subscriber endpoint (up to
# three attempts) would otherwise hold the worker's submit response open for
# seconds. Delivery is best-effort either way (a failed delivery only logs
# after the final attempt), so a subscriber observes the same guarantees.
# The bound keeps one unreachable endpoint from accumulating deliveries
# without limit; overflow drops the delivery and counts it as an outcome.
WEBHOOK_QUEUE_MAXSIZE = 256

WEBHOOK_ATTEMPTS = 3
"""How many times one webhook delivery is attempted before it is abandoned."""

WEBHOOK_HOP_TIMEOUT_SECONDS = 3
"""Connect timeout and libcurl low-speed window for a webhook URL."""

WEBHOOK_ATTEMPT_DEADLINE_SECONDS = 6
"""How long one delivery attempt may take in all, including a subscriber trickling its response."""

WEBHOOK_MAX_RESPONSE_BYTES = 64 * 1024
"""The most bytes of a subscriber's response that are read. The response body is not used, so a small cap only
stops a large response from costing the sender memory and time."""

WEBHOOK_SCHEMES = HTTPS_SCHEMES
"""The schemes a webhook URL may use. The submit routes accept only https webhook URLs, and the sender holds every
delivery to the same rule."""

WEBHOOK_SENDER_THREADS = 4
"""How many sender threads drain the queue in each process. One subscriber that stalls every attempt holds a sender
for up to ``WEBHOOK_ATTEMPTS * WEBHOOK_ATTEMPT_DEADLINE_SECONDS``, so with a single sender every other delivery
waits behind it. Each sender spends that time blocked in libcurl with the GIL released, so the extra threads use
little CPU."""

_webhook_queue: queue.Queue[tuple[str, dict[str, Any], str, str, float]] = queue.Queue(maxsize=WEBHOOK_QUEUE_MAXSIZE)
_webhook_sender_lock = threading.Lock()
_webhook_senders: list[threading.Thread] = []


def _ensure_webhook_sender() -> None:
    # Started lazily on first use so every serving process has live threads.
    # Threads started at import time would not survive a post-import fork.
    if len(_webhook_senders) == WEBHOOK_SENDER_THREADS and all(sender.is_alive() for sender in _webhook_senders):
        return
    with _webhook_sender_lock:
        _webhook_senders[:] = [sender for sender in _webhook_senders if sender.is_alive()]
        while len(_webhook_senders) < WEBHOOK_SENDER_THREADS:
            sender = threading.Thread(target=_webhook_sender_loop, name="webhook-sender", daemon=True)
            sender.start()
            _webhook_senders.append(sender)


def _webhook_sender_loop() -> None:
    from horde.metrics import webhook_queue_wait

    while True:
        url, data, wp_id, procgen_id, enqueued_at = _webhook_queue.get()
        webhook_queue_wait.record(time.monotonic() - enqueued_at)
        try:
            _deliver_webhook(url, data, wp_id, procgen_id)
        except Exception as err:
            logger.warning(f"Unexpected error delivering generation webhook for procgen {procgen_id}: {err}")


def _deliver_webhook(url: str, data: dict[str, Any], wp_id: str, procgen_id: str) -> None:
    """POST one webhook payload to its subscriber, with bounded retries.

    The request goes through [`send_public_request`][horde.outbound.send_public_request], so a webhook URL that
    resolves to a private address is refused before any connection. Redirects are not followed: a 307 or 308 would
    re-send the payload to a target the subscriber did not register, and a subscriber that owns its URL has no need
    to redirect. A refused URL is logged once and not retried, since a retry would be refused the same way.

    Args:
        url: The subscriber URL.
        data: The JSON payload.
        wp_id: The waiting prompt or interrogation the delivery belongs to, for telemetry.
        procgen_id: The generation or interrogation form the delivery reports, for telemetry.
    """
    with logfire.span("horde.webhook.send", wp_id=wp_id, procgen_id=procgen_id) as span:
        from horde.metrics import webhook_duration, webhook_outcomes

        outcome = "giveup"
        attempts = 0
        for riter in range(WEBHOOK_ATTEMPTS):
            attempts += 1
            t0 = time.monotonic()
            status_code = None
            attempt_outcome = "exception"
            try:
                response = send_public_request(
                    url,
                    method="POST",
                    json_body=data,
                    hop_timeout_seconds=WEBHOOK_HOP_TIMEOUT_SECONDS,
                    deadline_seconds=WEBHOOK_ATTEMPT_DEADLINE_SECONDS,
                    max_redirects=0,
                    max_response_bytes=WEBHOOK_MAX_RESPONSE_BYTES,
                    allowed_schemes=WEBHOOK_SCHEMES,
                )
                status_code = response.status
                if status_code >= 400:
                    attempt_outcome = "http_error"
                    webhook_duration.record(
                        time.monotonic() - t0,
                        {"attempt": riter, "outcome": attempt_outcome, "status_code": status_code},
                    )
                    logger.debug(
                        f"Something went wrong when sending webhook for {procgen_id}: {status_code}. "
                        f"Will retry {WEBHOOK_ATTEMPTS - riter - 1} more times...",
                    )
                    continue
                attempt_outcome = "ok"
                outcome = "ok"
                webhook_duration.record(
                    time.monotonic() - t0,
                    {"attempt": riter, "outcome": attempt_outcome, "status_code": status_code},
                )
                break
            except OutboundRequestRefused as err:
                attempt_outcome = "refused"
                outcome = "refused"
                webhook_duration.record(time.monotonic() - t0, {"attempt": riter, "outcome": attempt_outcome})
                logger.warning(f"Refused webhook for {procgen_id}: {err}")
                break
            except OutboundResponseTooLarge:
                # The subscriber returned a success status before the body passed the cap, so the payload
                # was delivered.
                attempt_outcome = "ok"
                outcome = "ok"
                webhook_duration.record(time.monotonic() - t0, {"attempt": riter, "outcome": attempt_outcome})
                break
            except Exception as err:
                webhook_duration.record(
                    time.monotonic() - t0,
                    {"attempt": riter, "outcome": attempt_outcome},
                )
                logger.debug(
                    f"Exception when sending webhook for {procgen_id}: {err}. Will retry {WEBHOOK_ATTEMPTS - riter - 1} more times...",
                )
        webhook_outcomes.add(1, {"outcome": outcome})
        span.set_attribute("horde.webhook.outcome", outcome)
        span.set_attribute("horde.webhook.attempts", attempts)


def enqueue_webhook(url: str, data: dict[str, Any], wp_id: str, procgen_id: str) -> None:
    """Hand one webhook delivery to the background sender.

    The payload must be plain data: it is built on the request thread, which holds the ORM session, and the sender
    thread performs only HTTP I/O. A full queue drops the delivery and counts it.

    Args:
        url: The subscriber URL.
        data: The JSON payload.
        wp_id: The waiting prompt or interrogation the delivery belongs to.
        procgen_id: The generation or interrogation form the delivery reports.
    """
    from horde.metrics import webhook_outcomes

    _ensure_webhook_sender()
    try:
        _webhook_queue.put_nowait((url, data, wp_id, procgen_id, time.monotonic()))
    except queue.Full:
        webhook_outcomes.add(1, {"outcome": "dropped"})
        logger.warning(f"Webhook queue full; dropping delivery for {procgen_id}")


def is_aborted_generation(generation: "ProcessingGeneration | None") -> bool:
    """Return whether a generation read from the database is aborted: its row is gone or it is faulted.

    A worker does not submit an aborted generation. A faulted one was faulted by its worker, by a lapsed lease or by
    a cancel; a missing one belonged to a request that expired or was deleted.

    Args:
        generation: The generation as read from the database, or None when no row was found.

    Returns:
        bool: True when the generation is missing or faulted.
    """
    return generation is None or generation.is_faulted()


class ProcessingGeneration(db.Model):
    """For storing processing generations in the DB"""

    __tablename__ = "processing_gens"
    __table_args__ = (
        db.Index(
            "ix_processing_gens_active_worker_dispatch",
            "worker_id",
            "dispatch_batch_id",
            postgresql_where=db.text(
                "dispatch_batch_id IS NOT NULL AND generation IS NULL AND NOT faulted AND NOT fake",
            ),
        ),
    )
    __mapper_args__ = {
        "polymorphic_identity": "template",
        "polymorphic_on": "procgen_type",
    }
    id = db.Column(uuid_column_type(), primary_key=True, default=get_db_uuid)
    procgen_type = db.Column(db.String(30), nullable=False, index=True)
    generation = db.Column(db.Text)
    gen_metadata = db.Column(json_column_type, nullable=True)

    model = db.Column(db.String(255), default="", nullable=False)
    seed = db.Column(db.BigInteger, default=0, nullable=False)
    start_time = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    cancelled = db.Column(db.Boolean, default=False, nullable=False)
    faulted = db.Column(db.Boolean, default=False, nullable=False)
    fake = db.Column(db.Boolean, default=False, nullable=False)
    censored = db.Column(
        db.Boolean,
        default=False,
        nullable=False,
        server_default=expression.literal(False),
    )
    job_ttl = db.Column(db.Integer, default=150, nullable=False, index=True)
    dispatch_batch_id = db.Column(uuid_column_type(), nullable=True, index=True)

    wp_id = db.Column(
        uuid_column_type(),
        db.ForeignKey("waiting_prompts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    worker_id = db.Column(uuid_column_type(), db.ForeignKey("workers.id"), nullable=False)
    created = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        db.session.add(self)
        # A flush makes the row persistent so the request and worker relationships load for
        # the model choice and the lease below. The row, its model and its lease are then
        # committed together at the end, so a failure in between leaves no pending job behind.
        db.session.flush()
        if kwargs.get("model") is None:
            # Callers on the pop path pass an explicit model selected against the
            # worker's declared list. This branch serves the remaining callers
            # (e.g. fake generations) that construct without one, deriving the
            # model from the intersection of the worker's hosted models and the
            # WP's requested models.
            worker_models = list(self.worker.get_model_names())
            # Under load, cache/session staleness can return an empty model list right
            # after check-in updates. Fall back to a direct DB read before giving up.
            if len(worker_models) == 0:
                from horde.classes.base.worker import WorkerModel

                worker_models = [
                    row.model for row in db.session.query(WorkerModel.model).filter(WorkerModel.worker_id == self.worker_id).all()
                ]
            wp_models = list(self.wp.get_model_names())
            if len(wp_models) != 0:
                matching_models = [model for model in wp_models if model in worker_models]
            else:
                matching_models = worker_models.copy()
            if len(matching_models) == 0:
                # An empty intersection still has to name a model: workers reject a nameless job
                # outright and fault it back, which defeats this path's remaining caller (the fake
                # generation handed to a paused worker). Prefer a model the worker hosts, since it
                # can actually run it; fall back to the WP's own list; go blank only when neither
                # side names anything.
                matching_models = worker_models.copy() or wp_models.copy()
            if len(matching_models) == 0:
                logger.warning(
                    f"No models matched between worker and request for generation {self.id}. "
                    f"Worker Models: {worker_models}. Request Models: {wp_models}. Using empty model string.",
                )
                self.model = ""
            else:
                random.shuffle(matching_models)
                self.model = matching_models[0]
        else:
            self.model = kwargs["model"]
        self.set_job_ttl()
        db.session.commit()

    def set_generation(
        self,
        generation: str,
        things_per_sec: float,
        *,
        submitted_things: float | None = None,
        **kwargs: object,
    ) -> float | int:
        """Claim this pending generation for a submission, settle it, store its statistics and complete its request.

        Args:
            generation: The submitted generation.
            things_per_sec: The submission's speed from
                [`calculate_things_per_sec`][horde.classes.base.stats.calculate_things_per_sec].
            submitted_things: The things the submission delivered, for its fulfilment sample. The request's things
                are used when it is not given.
            **kwargs: Further submitted fields, such as ``seed``, ``gen_metadata`` and the gentype's columns.

        Returns:
            The kudos reward, 0 when the generation was already stored, or -1 when it was faulted or is missing.
        """
        from horde.metrics import (
            request_outcomes,
            request_time_to_completion,
            submit_claim_duration,
            submit_commit_duration,
            submit_gen_kudos_duration,
            submit_record_duration,
            submit_statistics_duration,
            submit_webhook_call_duration,
            submit_wp_completion_duration,
        )

        gentype_label = {"horde.gentype": self.procgen_type}
        # Use an atomic compare-and-set update so exactly one concurrent submit
        # can transition this procgen from pending -> completed.
        completion_columns = {
            "generation": generation.replace("\x00", "\ufffd"),
            "seed": kwargs.get("seed", self.seed),
            "gen_metadata": kwargs.get("gen_metadata", self.gen_metadata),
            "cancelled": False,
            **self.get_submission_columns(**kwargs),
        }

        _t = time.monotonic()
        updated_rows = (
            db.session.query(type(self))
            .filter(
                type(self).id == self.id,
                type(self).generation.is_(None),
                type(self).faulted.is_(False),
            )
            .update(
                {getattr(type(self), column_name): value for column_name, value in completion_columns.items()},
                synchronize_session=False,
            )
        )
        submit_claim_duration.record(time.monotonic() - _t, gentype_label)
        if updated_rows == 0:
            current_procgen = db.session.query(type(self)).filter(type(self).id == self.id).populate_existing().first()
            if is_aborted_generation(current_procgen):
                return -1
            if current_procgen is not None and current_procgen.is_completed():
                return 0
            return -1
        # The compare-and-set already wrote these fields. Make them available to
        # reward calculation without scheduling another UPDATE at flush, while
        # leaving unrelated pending changes in this session intact. The cancelled
        # flag is synchronized after settlement, so record() can still log that
        # this submission arrived for a job that had been cancelled.
        for column_name, value in completion_columns.items():
            if column_name != "cancelled":
                set_committed_value(self, column_name, value)
        # The reward is derived from what the worker returned (text kudos scale
        # with the delivered token count), so it is computed once the generation
        # fields above are populated.
        _t = time.monotonic()
        kudos = self.get_gen_kudos()
        submit_gen_kudos_duration.record(time.monotonic() - _t, gentype_label)
        _t = time.monotonic()
        self.record(things_per_sec, kudos)
        submit_record_duration.record(time.monotonic() - _t)
        set_committed_value(self, "cancelled", False)
        _t = time.monotonic()
        db.session.commit()
        submit_commit_duration.record(time.monotonic() - _t)
        self._record_capacity_return()
        # After the settlement commit, so the statistics inserts stay out of the settlement transaction.
        _t = time.monotonic()
        self.record_submission_statistics(
            things=self.wp.things if submitted_things is None else submitted_things,
            things_per_sec=things_per_sec,
        )
        submit_statistics_duration.record(time.monotonic() - _t, gentype_label)
        _t = time.monotonic()
        request_completed = self.wp.is_completed()
        if request_completed:
            upfront_hold = self.wp.release_upfront_hold()
            completed_at = datetime.utcnow()
            outcome_claimed = self.wp.claim_terminal_outcome(
                RequestTerminalOutcome.COMPLETED,
                recorded_at=completed_at,
                commit=False,
            )
            db.session.commit()
            if outcome_claimed and upfront_hold is not None:
                self.record_upfront_hold_charge(upfront_hold.original_amount)
            if outcome_claimed:
                completion_delay = max((completed_at - self.wp.created).total_seconds(), 0)
                try:
                    request_time_to_completion.record(completion_delay, gentype_label)
                    request_outcomes.add(
                        1,
                        {**gentype_label, "horde.outcome": RequestTerminalOutcome.COMPLETED.value},
                    )
                except Exception as err:
                    logger.warning(f"Unable to record completion metrics for request {self.wp.id}: {err}")
                record_request_completion_forecast(
                    request_id=str(self.wp.id),
                    gentype=self.procgen_type,
                    completed_at=completed_at,
                )
        submit_wp_completion_duration.record(time.monotonic() - _t, gentype_label)
        # Queue the webhook after commit; delivery runs on the background
        # sender thread, so this only measures payload build and enqueue.
        _t = time.monotonic()
        self.send_webhook(kudos)
        submit_webhook_call_duration.record(time.monotonic() - _t)
        return kudos

    def record_upfront_hold_charge(self, held_kudos: Decimal) -> None:
        """Record how a completed request's total charge compares with the kudos it held upfront.

        Called once per request, at completion, only for a request that held kudos upfront.

        Args:
            held_kudos: The kudos the request held upfront.

        Subclass Integration:
            Override to record the comparison for a request type. The base records nothing.
        """

    def get_submission_columns(self, **kwargs: object) -> dict[str, object]:
        """Return further columns a submission writes in the same compare-and-set as its generation.

        Subclass Integration:
            Override where a gentype stores more of the submission than the shared fields. Every column returned
            here is written by the update that claims the generation, so a refused submission writes none of them.

        Args:
            **kwargs: The submission's keyword arguments to ``set_generation``.

        Returns:
            Column names mapped to the values to store; none by default.
        """
        return {}

    def record_submission_statistics(self, *, things: float, things_per_sec: float) -> None:
        """Store the statistics of a stored submission in one transaction, after its settlement is committed.

        A submission is recorded only when its completion claim succeeded. It records the model performance and
        fulfilment samples, the worker performance sample and the gentype's generation statistic. A duplicate or
        refused submission does not record any of them, since it did not deliver anything new. A faulted
        generation is recorded only by the ``FAULTED`` generation statistic that its fault writes.

        The settlement is committed before this runs, so these inserts do not lengthen its transaction. A failure is
        logged and rolled back without raising. The settlement stands, the submit still succeeds, and a repeated
        submit is a duplicate that does not record anything.

        Args:
            things: The things the submission delivered.
            things_per_sec: The submission's speed, as settled.

        Side Effects:
            Commits the session. On failure the session is rolled back, which expires every loaded instance.
        """
        # Read before the inserts: after a rollback these attributes are expired and
        # reloading them needs the database that just failed.
        procgen_id, wp_id, worker_id = self.id, self.wp_id, self.worker_id
        statistic_records: list[db.Model] = build_fulfilment_records(
            model=self.model,
            thing_type=self.procgen_type,
            things=things,
            things_per_sec=things_per_sec,
        )
        generation_statistic = self.build_generation_statistic()
        if generation_statistic is not None:
            statistic_records.append(generation_statistic)
        try:
            db.session.add_all(statistic_records)
            # worker_performances is folded into the worker's speed and pruned by threads.refresh_worker_speeds.
            self.worker.record_performance(things_per_sec, commit=False)
            db.session.commit()
        except SQLAlchemyError as error:
            db.session.rollback()
            logger.error(
                f"Submit statistics insert failed after settlement ({type(error).__name__}): "
                f"procgen {procgen_id} of wp {wp_id} by worker {worker_id}: {error}",
            )

    def build_generation_statistic(self) -> db.Model | None:
        """Create the generation statistic of a stored submission without adding it to the session.

        Subclass Integration:
            Override where a gentype keeps a generation statistic. It is stored in
            [`record_submission_statistics`][horde.classes.base.processing_generation.ProcessingGeneration.record_submission_statistics].

        Returns:
            The new statistic, or None when the gentype does not keep one, which is the default.
        """
        return None

    def cancel(self) -> float | None:
        """Cancelling requests in progress still rewards/burns the relevant amount of kudos"""
        if self.is_completed() or self.is_faulted():
            return None
        self.faulted = True
        # We  don't want cancelled requests to raise suspicion
        things_per_sec = self.worker.speed
        kudos = self.get_gen_kudos()
        self.cancelled = True
        self.record(things_per_sec, kudos)
        db.session.commit()
        self._record_capacity_return()
        # After the settlement commit, so the worker_performances insert stays out of the settlement transaction.
        self.worker.record_performance(things_per_sec)
        if self.wp.is_completed():
            self.wp.release_upfront_hold()
            db.session.commit()
        return kudos * self.worker.get_bridge_kudos_multiplier()

    def record(self, things_per_sec, kudos):
        from horde.metrics import submit_worker_contrib_duration, submit_wp_record_usage_duration

        cancel_txt = ""
        if self.cancelled:
            cancel_txt = " Cancelled"
        if self.fake:
            # A tricked worker's submission is never delivered and its job is
            # fulfilled (and settled) by another worker, so a fake generation
            # credits no contribution and debits no usage.
            logger.info(
                f"Fake{cancel_txt} Generation {self.id} discarded without kudos, submitted by worker: "
                f"{self.worker.name} for wp {self.wp.id}",
            )
            return
        # The worker-owner credit and the requester debit are now recorded as
        # ledger postings (see kudos.py) rather than in-place `users` row UPDATEs,
        # so this settlement no longer takes any users-row lock and cannot form the
        # activate/submit deadlock cycle the old FOR NO KEY UPDATE ordering guarded
        # against. Grouping every posting of this settlement under one event id.
        with kudos_event(job_id=self.id, wp_type=self.wp.wp_type):
            _t = time.monotonic()
            self.worker.record_contribution(raw_things=self.wp.things, kudos=kudos, things_per_sec=things_per_sec)
            submit_worker_contrib_duration.record(time.monotonic() - _t)
            _t = time.monotonic()
            self.wp.record_usage(raw_things=self.wp.things, kudos=self.adjust_user_kudos(kudos), commit=False)
            submit_wp_record_usage_duration.record(time.monotonic() - _t)
            log_string = (
                f"New{cancel_txt} Generation {self.id} worth {kudos} kudos, delivered by worker: {self.worker.name} for wp {self.wp.id} "
            )
            log_string += f" (requesting user {self.wp.user.get_unique_alias()} [{self.wp.ipaddr}])"
            # Only a text request carries is_chat; a chat settlement is logged as chat so it can be told apart.
            settlement_gentype = "chat" if getattr(self.wp, "is_chat", False) else self.procgen_type
            log_string += f" gentype={settlement_gentype}"
            logger.info(log_string)
        from horde.account_links import report_shared_network_generation

        report_shared_network_generation(
            requester=self.wp.user,
            requester_ipaddr=self.wp.ipaddr,
            worker_owner_id=self.worker.user_id,
            worker_id=str(self.worker.id),
            worker_ipaddr=self.worker.ipaddr,
            kudos=kudos,
        )

    def adjust_user_kudos(self, kudos):
        if self.censored:
            return 0
        return kudos

    def abort(self):
        """Called when this request needs to be stopped without rewarding kudos. Say because it timed out due to a worker crash"""
        if self.is_completed() or self.is_faulted():
            return
        self.faulted = True
        self.log_worker_abort()
        self.log_aborted_generation()
        db.session.commit()
        self._record_capacity_return()

    def fault_and_restart(self, *, stale: bool = False) -> bool:
        """Fault this pending generation on a worker report or timeout and apply retries and the fault limit atomically.

        A status read between a separate fault commit and the restart would show the request with nothing waiting, and
        one before the request's fault would offer the job to another worker. A fault that is not restarted and leaves
        nothing waiting or processing with results missing faults the request in the same commit, since it could
        otherwise never complete. Once the fault is committed it is reported at once, then the worker's counters and the
        statistic are written; a failure there is logged and leaves the fault in place.

        Args:
            stale: Retry a timed-out job even when the image worker-fault policy would stop retrying. A request
                cancelled by maintenance never receives a retry, regardless of this flag.

        Returns:
            Whether this call faulted the generation; False when another submit or the stale-generation thread had
            already finished or faulted it.

        Concurrency:
            The fault is a compare-and-set on the stored row: only a submit that moves the generation from pending to
            faulted restarts its job, so a repeated or concurrent faulted submit, or one racing the stale-generation
            thread, restarts it once. The restart is an SQL-side ``n = n + 1``, so it cannot overwrite a concurrent
            pop's decrement.
        """
        # Decided before the fault, so the rule sees the request as it was when the worker reported it.
        # Timeouts have always retried image jobs too; worker-reported image faults use their own retry policy.
        restarts_job = stale or self.restarts_after_fault()
        generation_class = type(self)
        claimed_rows = (
            db.session.query(generation_class)
            .filter(
                generation_class.id == self.id,
                generation_class.faulted.is_(False),
                generation_class.generation.is_(None),
            )
            .update({generation_class.faulted: True}, synchronize_session="fetch")
        )
        if claimed_rows != 1:
            # Already finished or faulted by another submit or the stale-generation thread; this submit did not write.
            return False
        if restarts_job:
            self.wp.requeue_faulted_job()
        request_faulted = self.wp.mark_faulted_after_repeated_faults()
        request_stranded = False
        if not restarts_job and not request_faulted:
            request_stranded = self.wp.mark_faulted_when_stranded()
        db.session.commit()
        self.end_progress_after_fault()
        if request_faulted:
            self.wp.report_repeated_faults()
        if request_stranded:
            self.wp.report_stranded_fault()
        try:
            if stale:
                self.record_stale_abort()
            self.log_worker_abort()
            self.log_aborted_generation()
            self._record_capacity_return()
        except SQLAlchemyError as error:
            db.session.rollback()
            logger.error(f"Recording the fault of generation {self.id} failed after the fault was committed: {error}")
        return True

    def restarts_after_fault(self) -> bool:
        """Return whether a worker's fault of this generation puts its job back on the request; it always does."""
        return True

    def record_stale_abort(self) -> None:
        """Count this generation's abort for a lapsed lease; a generation type without a stale-abort metric does not."""

    def end_progress_after_fault(self) -> None:
        """Tell a reader of this generation's progress that the attempt ended; a generation does not stream progress by default.

        Runs once the fault is committed and before the request's own fault is reported, so a reader learns that the
        attempt ended before it learns that the request did.
        """

    def log_worker_abort(self) -> None:
        """Count this generation's abort on its worker as a dropped job."""
        self.worker.log_aborted_job()

    def _record_capacity_return(self) -> None:
        """Record one returned worker thread when this pop batch is terminal."""

        if self.dispatch_batch_id is None:
            return
        pending_sibling = (
            db.session.query(ProcessingGeneration.id)
            .filter(
                ProcessingGeneration.dispatch_batch_id == self.dispatch_batch_id,
                ProcessingGeneration.generation.is_(None),
                ProcessingGeneration.faulted.is_(False),
                ProcessingGeneration.fake.is_(False),
            )
            .first()
        )
        if pending_sibling is not None:
            return
        record_capacity_return(
            CapacityReturn(
                worker_id=str(self.worker_id),
                dispatch_id=str(self.dispatch_batch_id),
                returned_at=datetime.utcnow(),
            ),
        )

    def log_aborted_generation(self):
        logger.info(f"Aborted Stale Generation {self.id} from by worker: {self.worker.name} ({self.worker.id})")

    # Overridable function
    def get_gen_kudos(self):
        return self.wp.kudos
        # return(database.convert_things_to_kudos(self.wp.things, seed = self.seed, model_name = self.model))

    def is_completed(self):
        if self.generation is not None:
            return True
        return False

    def is_faulted(self):
        return self.faulted

    def is_stale(self):
        if self.is_completed() or self.is_faulted():
            return False
        return (datetime.utcnow() - self.start_time).total_seconds() > self.job_ttl

    def delete(self):
        db.session.delete(self)
        db.session.commit()

    def get_seconds_needed(self):
        return self.wp.things / self.worker.speed

    def get_expected_time_left(self):
        if self.is_completed():
            return 0
        seconds_needed = self.get_seconds_needed()
        seconds_elapsed = (datetime.utcnow() - self.start_time).total_seconds()
        expected_time = seconds_needed - seconds_elapsed
        # In case we run into a slow request
        if expected_time < 0:
            expected_time = 0
        return expected_time

    # This should be extended by every horde type
    def get_details(self):
        """Returns a dictionary with details about this processing generation"""
        ret_dict = {
            "gen": self.generation,
            "worker_id": self.worker.id,
            "worker_name": self.worker.name,
            "model": self.model,
            "gen_metadata": self.gen_metadata if self.gen_metadata is not None else [],
        }
        return ret_dict

    # Extendable function to be able to dynamically adjust the amount of things
    # based on what the worker actually returned.
    # Typically needed for LLMs using EOS tokens etc
    def get_things_count(self, generation):
        return self.wp.things

    def send_webhook(self, kudos: float) -> None:
        """Hand the generation webhook to the background sender.

        The payload is materialized here because it reads session-bound ORM
        state; the sender thread performs only HTTP I/O on plain data.
        """
        if not self.wp.webhook:
            return
        data = self.get_details()
        data["request"] = str(self.wp.id)
        data["id"] = str(self.id)
        data["kudos"] = kudos
        data["worker_id"] = str(data["worker_id"])
        enqueue_webhook(self.wp.webhook, data, str(self.wp.id), str(self.id))

    def set_job_ttl(self):
        """Set how many seconds the job may stay out before it is considered stale and cancelled.

        Subclasses override this with their own lease calculation. The value is persisted by the
        caller's commit, together with the rest of the assignment.
        """
        self.job_ttl = 150
