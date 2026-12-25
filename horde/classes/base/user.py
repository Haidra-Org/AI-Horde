# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import json
import math
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

import dateutil.relativedelta
from sqlalchemy import Enum, UniqueConstraint, and_, exists, false, func, or_, select
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, relationship
from sqlalchemy.sql.elements import ColumnElement

from horde import vars as hv
from horde.access_control import (
    SharedKeyLimits,
    SharedKeyRefusal,
    SharedKeyScope,
    SharedKeyStatus,
)
from horde.classes.base.kudos import (
    KudosAmount,
    StyleReward,
    emit_kudos_ledger_entry,
    emit_kudos_stat_event,
    get_kudos_trust_threshold,
)
from horde.classes.base.prompt_moderation import MAX_ORIGIN_TEXT_CHARACTERS
from horde.classes.base.sql_constructs import nullable_json_column_type
from horde.countermeasures import CounterMeasures
from horde.database.kudos_legacy_projection import (
    consume_user_reservation,
    project_trust_promotion,
    project_user_balance,
    project_user_escrow,
    project_user_record,
    touch_user_activity,
)
from horde.discord import moderation_event_url, send_problem_user_notification
from horde.enums import KudosAuditDetail, KudosEntryType, KudosStatRecord, KudosUnit, UserRecordTypes, UserRoleTypes
from horde.flask import SQLITE_MODE, db
from horde.horde_redis import horde_redis as hr
from horde.logger import logger
from horde.patreon import patrons
from horde.stripe_subs import stripe_subs
from horde.suspicions import SUSPICION_LOGS, Suspicions
from horde.utils import generate_api_key, generate_client_id, get_db_uuid, is_profane, sanitize_string
from horde.worker_rows import mark_worker_rows_dirty

uuid_column_type = lambda: UUID(as_uuid=True) if not SQLITE_MODE else db.String(36)  # FIXME # noqa E731

MONTHLY_GRANT_INTERVAL: dateutil.relativedelta.relativedelta = dateutil.relativedelta.relativedelta(months=+1)
"""The time from one monthly kudos grant of a user to the next."""

MODERATOR_MONTHLY_KUDOS: int = 300_000
"""The kudos added to each monthly grant of a moderator."""


def next_monthly_grant_due(last_received: datetime) -> datetime:
    """Return the next due date, one calendar month after the previous grant.

    If the day does not exist in the next month, use the last day of that month. The scheduled job issues
    the grant once the due date has passed and stores that date even if the job runs late.

    Args:
        last_received: When the previous grant was due, as stored in `User.monthly_kudos_last_received`.
    """
    return last_received + MONTHLY_GRANT_INTERVAL


# Which unit a STAT_RECORD posting denominates, by record type: request and
# fulfilment and style rows count events; usage and contribution rows total
# scaled things. Kept beside the emitting primitive so the mapping is one place.
_USER_RECORD_UNITS: dict[UserRecordTypes, KudosUnit] = {
    UserRecordTypes.CONTRIBUTION: KudosUnit.THINGS,
    UserRecordTypes.USAGE: KudosUnit.THINGS,
    UserRecordTypes.FULFILLMENT: KudosUnit.COUNT,
    UserRecordTypes.REQUEST: KudosUnit.COUNT,
    UserRecordTypes.STYLE: KudosUnit.COUNT,
}


class UserProblemJobs(db.Model):
    """Represent one job a worker reported as suspected child sexual abuse material, counted for the problem alerts.

    Moderation retention removes the address after the evidence address window and deletes the record at the
    evidence ceiling, unless the account is under moderation action; wiping the account keeps its records.
    """

    __tablename__ = "user_problem_jobs"
    __table_args__ = (
        # Lets the retention address step read only records that still carry an address.
        db.Index(
            "ix_user_problem_jobs_ipaddr_pending",
            "created",
            "id",
            postgresql_where=db.text("ipaddr IS NOT NULL OR origin_text IS NOT NULL"),
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    """The record identifier."""
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    """The account that submitted the job."""
    user = db.relationship("User", back_populates="problem_jobs")
    """The account that submitted the job."""
    worker_id = db.Column(
        uuid_column_type(),
        nullable=False,
    )
    """The worker that reported the job.

    It has no foreign key: the record is evidence about the reported account, so deleting the worker keeps it.
    """
    ipaddr = db.Column(db.String(39), nullable=True, index=True)
    """The submitting request's IP subject (``CounterMeasures.ip_subject``).

    It is null when the origin was not an IP subject, and once retention removed it.
    """
    origin_text = db.Column(db.String(MAX_ORIGIN_TEXT_CHARACTERS), nullable=True)
    """The request origin as a trusted proxy reported it, when it was not blank and had no IP subject.

    It is null when the origin had a subject, and once retention removed it with the address.
    """
    proxied_account = db.Column(db.String(255), nullable=True, index=True)
    """The service account's ID for the user of the request, when the service account supplied one."""
    service_user_id = db.Column(db.Integer, nullable=True)
    """The service account that sent ``proxied_account``, when ``user_id`` paid through a style's shared key.

    It is null when ``user_id`` is the service account.
    """
    job_id = db.Column(uuid_column_type(), nullable=False)
    """The reported job.

    This is not a foreign key, so the job ID stays traceable in the logs after the job is deleted.
    """
    created = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    """The naive UTC time the report was recorded; the alert windows and retention count from it."""


class UserStats(db.Model):
    __tablename__ = "user_stats"
    __table_args__ = (UniqueConstraint("user_id", "action", name="uq_user_stats_user_action"),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    user = db.relationship("User", back_populates="stats")
    action = db.Column(db.String(20), nullable=False, index=True)
    value = db.Column(db.BigInteger, nullable=False)
    # updated = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class UserSuspicions(db.Model):
    __tablename__ = "user_suspicions"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    user = db.relationship("User", back_populates="suspicions")
    suspicion_id = db.Column(db.Integer, primary_key=False)


class UserRecords(db.Model):
    __tablename__ = "user_records"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "record_type",
            "record",
            name="user_records_user_id_record_type_record_key",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    user = db.relationship("User", back_populates="records")
    # contribution, usage, fulfillment, request
    record_type = db.Column(Enum(UserRecordTypes), nullable=False, index=True)
    record = db.Column(db.String(30), nullable=False)
    value = db.Column(db.Float, default=0, nullable=False)


class UserRole(db.Model):
    __tablename__ = "user_roles"
    __table_args__ = (UniqueConstraint("user_id", "user_role", name="user_id_role"),)
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user = db.relationship("User", back_populates="roles")
    user_role = db.Column(Enum(UserRoleTypes), nullable=False)
    value = db.Column(db.Boolean, default=False, nullable=False)


class KudosTransferLog(db.Model):
    __tablename__ = "kudos_transfers"
    # Decided to add one row per
    # __table_args__ = (UniqueConstraint('source_id', 'dest_id', name='source_dest'),)
    id = db.Column(db.Integer, primary_key=True)
    source_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    dest_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kudos = db.Column(db.BigInteger, default=0, nullable=False)
    created = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


@dataclass
class SharedKeyUsageSummary:
    """Represents aggregate outstanding work for one generation type.

    Attributes:
        requests: Number of requests with queued or processing generations.
        queued: Number of generations waiting for assignment.
        processing: Number of generations assigned to workers.
        finished: Number of completed generations within outstanding requests.
        oldest_queued_age: Age in seconds of the oldest request still waiting for assignment.
    """

    requests: int = 0
    queued: int = 0
    processing: int = 0
    finished: int = 0
    oldest_queued_age: int = 0


@dataclass
class SharedKeyActiveUsage:
    """Represents aggregate shared-key activity without request identifiers or contents.

    Attributes:
        image: Outstanding image work.
        text: Outstanding text work.
    """

    image: SharedKeyUsageSummary = field(default_factory=SharedKeyUsageSummary)
    text: SharedKeyUsageSummary = field(default_factory=SharedKeyUsageSummary)


class UserSharedKey(db.Model):
    __tablename__ = "user_sharedkeys"
    id = db.Column(uuid_column_type(), primary_key=True, default=get_db_uuid)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user = db.relationship("User", back_populates="sharedkeys")
    kudos = db.Column(db.BigInteger, default=5000, nullable=False)
    created = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expiry = db.Column(db.DateTime, index=True)
    name = db.Column(db.String(255), nullable=True)
    utilized = db.Column(db.BigInteger, default=0, nullable=False)
    waiting_prompts = db.relationship(
        "WaitingPrompt",
        back_populates="sharedkey",
        passive_deletes=True,
        cascade="all, delete-orphan",
    )
    styles = db.relationship("Style", back_populates="sharedkey")
    max_image_pixels = db.Column(db.Integer, default=-1, nullable=False)
    max_image_steps = db.Column(db.Integer, default=-1, nullable=False)
    max_text_tokens = db.Column(db.Integer, default=-1, nullable=False)
    scopes = db.Column(
        nullable_json_column_type,
        default=lambda: [scope.value for scope in SharedKeyScope],
        server_default=json.dumps([scope.value for scope in SharedKeyScope]),
        nullable=False,
    )
    """Allowed request types. New keys allow both scopes by default."""
    roles = db.Column(
        nullable_json_column_type,
        default=list,
        server_default="[]",
        nullable=False,
    )
    """Roles granted to the key. A row inserted without a role list gets an empty list. The API gives a key created
    without a role list the roles from [`default_sharedkey_roles`][horde.access_control.default_sharedkey_roles]."""
    allowed_models = db.Column(nullable_json_column_type, nullable=True)
    """The models that the key may request. Null means any model."""
    max_concurrency = db.Column(db.Integer, default=-1, server_default="-1", nullable=False)
    """Maximum number of generations waiting for a worker. Use -1 to apply only the account limit."""
    allowed_networks = db.Column(nullable_json_column_type, nullable=True)
    """Allowed CIDR ranges. Null allows any network."""
    allowed_workers = db.Column(nullable_json_column_type, nullable=True)
    """The IDs of the workers that may serve the key's requests. Null means any worker."""
    status = db.Column(db.String(32), default="active", server_default="active", nullable=False)
    """A [`SharedKeyStatus`][horde.access_control.SharedKeyStatus] value."""
    status_reason = db.Column(db.String(SharedKeyLimits.MAX_STATUS_REASON_CHARACTERS), nullable=True)
    """The moderator's reason for the latest status change, if supplied."""
    status_changed = db.Column(db.DateTime, nullable=True)
    """When the status last changed. Null when the status has not changed since the key was created."""

    def get_scopes(self) -> list[SharedKeyScope]:
        """Return the request types that the key may submit."""
        return [SharedKeyScope(scope) for scope in self.scopes]

    def get_roles(self) -> list[UserRoleTypes]:
        """Return the owner roles granted to the key."""
        return [UserRoleTypes(stored_role) for stored_role in self.roles]

    def get_allowed_models(self) -> list[str] | None:
        """Return the models that the key may request, or None when any model is allowed."""
        if self.allowed_models is None:
            return None
        return list(self.allowed_models)

    def get_allowed_networks(self) -> list[str] | None:
        """Return the CIDR ranges that the key may be used from, or None when any network is allowed."""
        if self.allowed_networks is None:
            return None
        return list(self.allowed_networks)

    def get_allowed_workers(self) -> list[str] | None:
        """Return the IDs of the workers that may serve the key's requests, or None when any worker may serve them."""
        if self.allowed_workers is None:
            return None
        return list(self.allowed_workers)

    def get_status(self) -> SharedKeyStatus:
        """Return the key's status."""
        return SharedKeyStatus(self.status)

    @logger.catch(reraise=True)
    def get_details(self, *, include_active_usage: bool = False, include_private_policy: bool = False) -> dict[str, Any]:
        """Return shared-key metadata and optionally its owner's activity summary.

        Args:
            include_active_usage: Whether to include activity. The caller must authenticate the owner first.
            include_private_policy: Whether to include the network allowlist and the status reason. The caller must
                authenticate the owner or a moderator first, because the allowlist can reveal where the key's holders
                connect from.

        Returns:
            Shared-key details ready for API serialization.
        """
        ret_dict = {
            "username": self.user.get_unique_alias(),
            "id": self.id,
            "name": self.name,
            "kudos": self.kudos,
            "expiry": self.expiry,
            "utilized": self.utilized,
            "max_image_pixels": self.max_image_pixels,
            "max_image_steps": self.max_image_steps,
            "max_text_tokens": self.max_text_tokens,
            "scopes": [scope.value for scope in self.get_scopes()],
            "roles": [role.value for role in self.get_roles()],
            "allowed_models": self.get_allowed_models(),
            "allowed_workers": self.get_allowed_workers(),
            "max_concurrency": self.max_concurrency,
            "status": self.get_status().value,
        }
        if include_private_policy:
            ret_dict["allowed_networks"] = self.get_allowed_networks()
            ret_dict["status_reason"] = self.status_reason
            ret_dict["status_changed"] = self.status_changed
        if include_active_usage:
            ret_dict["active_usage"] = asdict(self.get_active_usage())
        return ret_dict

    def get_active_usage(self) -> SharedKeyActiveUsage:
        """Return outstanding work counts without request identifiers or contents.

        Only activated, unexpired, non-terminal requests with queued or processing work count.
        Finished generations are counted only within those requests.

        Returns:
            Image and text activity summaries, with zeroes when no work is outstanding.

        Performance:
            One statement reads counters for this key's requests and their generations, using the
            sharedkey_id and processing_gens.wp_id indexes. It does not load ORM relationships or
            request contents. Counts and remaining slots use the same database snapshot.
        """
        from horde.classes.base.processing_generation import ProcessingGeneration
        from horde.classes.base.waiting_prompt import WaitingPrompt

        now = datetime.utcnow()
        request_counts = (
            db.session.query(
                WaitingPrompt.wp_type,
                WaitingPrompt.n,
                WaitingPrompt.jobs,
                WaitingPrompt.created,
                func.count(ProcessingGeneration.id).filter(ProcessingGeneration.generation.is_not(None)).label("finished"),
                func.count(ProcessingGeneration.id)
                .filter(ProcessingGeneration.generation.is_(None), ProcessingGeneration.faulted.is_(False))
                .label("processing"),
            )
            .outerjoin(
                ProcessingGeneration,
                and_(ProcessingGeneration.wp_id == WaitingPrompt.id, ProcessingGeneration.fake.is_(False)),
            )
            .filter(
                WaitingPrompt.sharedkey_id == self.id,
                WaitingPrompt.active.is_(True),
                WaitingPrompt.faulted.is_(False),
                WaitingPrompt.terminal_outcome.is_(None),
                WaitingPrompt.expiry > now,
            )
            # The request primary key determines its type, slot counts and creation time.
            .group_by(WaitingPrompt.id)
            .all()
        )
        usage = SharedKeyActiveUsage()
        for request_count in request_counts:
            queued = max(request_count.n, 0)
            # Match status accounting: retries may leave more slots than unfinished jobs.
            if request_count.jobs > 0:
                unfinished_jobs = max(request_count.jobs - request_count.finished - request_count.processing, 0)
                queued = min(queued, unfinished_jobs)
            if queued == 0 and request_count.processing == 0:
                continue
            summary = usage.image if request_count.wp_type == "image" else usage.text
            summary.requests += 1
            summary.queued += queued
            summary.processing += request_count.processing
            summary.finished += request_count.finished
            if queued > 0:
                request_age = int((now - request_count.created).total_seconds())
                summary.oldest_queued_age = max(summary.oldest_queued_age, request_age)
        return usage

    def consume_kudos(self, kudos, commit=True):
        if self.kudos == 0:
            return
        if self.kudos != -1:
            self.kudos = round(self.kudos - kudos, 2)
            if self.kudos < 0:
                self.kudos = 0
        self.utilized = round(self.utilized + kudos, 2)
        logger.debug(f"Utilized {kudos} from shared key {self.id}. {self.kudos} remaining.")
        if commit:
            db.session.commit()

    def is_valid(self) -> tuple[bool, str | None, str | None]:
        """Return whether the key can be used at all, with the refusal message and return code when it cannot.

        Suspension is checked first, so a suspended key without kudos is refused rather than downgraded to anonymous.

        Returns:
            Whether the key is usable, the message, and the return code.
        """
        status = self.get_status()
        if status is not SharedKeyStatus.ACTIVE:
            return False, f"This shared key is suspended ({status.value}).", SharedKeyRefusal.SUSPENDED.value
        if self.kudos == 0:
            return False, "This shared key has run out of kudos.", "SharedKeyEmpty"
        if self.is_expired():
            return False, "This shared key has expired", "SharedKeyExpired"
        return True, None, None

    def is_expired(self) -> bool:
        """Returns true if the key has expired"""
        return self.expiry is not None and self.expiry < datetime.utcnow()

    def is_adhoc(self) -> bool:
        """Returns true if the key is not assigned to any styles"""
        return len(self.styles) == 0

    def is_job_within_limits(
        self,
        *,
        image_pixels: int | None = None,
        image_steps: int | None = None,
        text_tokens: int | None = None,
    ) -> tuple[bool, str | None]:
        """Checks if the job is within the limits of the shared key

        Args:
            image_pixels (int, optional): The number of requested pixels. Defaults to None.
            image_steps (int, optional): The number of requested steps. Defaults to None.
            text_tokens (int, optional): The number of requested tokens. Defaults to None.

        Returns:
            tuple[bool, str | None]: Whether the job is within the limits and a message if it is not
        """

        if image_pixels is not None and self.max_image_pixels is not None:
            if self.max_image_pixels > -1 and image_pixels > self.max_image_pixels:
                return (
                    False,
                    f"This shared key is limited to {self.max_image_pixels} pixels per job. You requested {image_pixels} pixels.",
                )

        if image_steps is not None and self.max_image_steps is not None:
            if self.max_image_steps > -1 and image_steps > self.max_image_steps:
                return (
                    False,
                    f"This shared key is limited to {self.max_image_steps} steps per job. You requested {image_steps} steps.",
                )

        if text_tokens is not None and self.max_text_tokens is not None:
            if self.max_text_tokens > -1 and text_tokens > self.max_text_tokens:
                return (
                    False,
                    f"This shared key is limited to {self.max_text_tokens} tokens per job. You requested {text_tokens} tokens.",
                )

        return True, None


class PromotionStatus(StrEnum):
    """Represent the outcome of the automatic trust promotion decision for one account."""

    PROMOTE = "promote"
    """Every criterion holds, so ``check_for_trust`` promotes the account."""
    BLOCKED_BY_SUSPICION = "blocked_by_suspicion"
    """Every criterion but suspicion holds; the account waits in the blocked review queue."""
    NOT_A_CANDIDATE = "not_a_candidate"
    """Automatic promotion is disabled, or the account is below the threshold, trusted, anonymous or too new."""


class User(db.Model):
    __tablename__ = "users"
    __table_args__ = (
        # Backs the applier's trusted-escrow drain scan: it looks for users still
        # holding evaluation escrow so a trusted user's escrow drains to their
        # spendable balance. The index holds exactly the users currently carrying
        # escrow (the active evaluating population), not an empty set. Trusted
        # state lives in user_roles, not on this table, so it cannot be part of a
        # single-table partial index; the scan's join applies the trust filter,
        # which narrows the result to a normally-empty set (trusted users rarely
        # carry residual escrow).
        db.Index(
            "ix_users_evaluating_kudos_positive",
            "id",
            postgresql_where=db.text("evaluating_kudos > 0"),
        ),
        # Backs the moderation promotion queues (``promotion_queue_criteria``). Each
        # queue reads the range above the trust threshold highest first and stops at
        # its limit, so the cost follows that range, not the size of this table. Every
        # non-negative threshold implies the partial predicate, so the index stays limited
        # to the evaluating population.
        db.Index(
            "ix_users_evaluating_kudos_rank",
            db.text("evaluating_kudos DESC"),
            "id",
            postgresql_where=db.text("evaluating_kudos > 0"),
        ),
    )
    SUSPICION_THRESHOLD = 5
    PROMOTION_MIN_ACCOUNT_AGE: timedelta = timedelta(days=7)
    """The age an account needs before automatic promotion, the week ``check_for_trust`` has always required.

    Kudos earned in a burst by a new account do not promote it before moderators can notice the account.
    """
    SAME_IP_WORKER_THRESHOLD = 3
    SAME_IP_TRUSTED_WORKER_THRESHOLD = 20

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=False, nullable=False)
    oauth_id = db.Column(db.String(50), unique=True, nullable=False, index=True)
    api_key = db.Column(db.String(100), unique=True, nullable=False, index=True)
    client_id = db.Column(db.String(50), unique=True, default=generate_client_id, nullable=False)
    created = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    last_active = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    contact = db.Column(db.String(50), default=None, index=True)
    admin_comment = db.Column(db.Text, default=None)
    proxy_passkey = db.Column(db.String(100), default=None)

    kudos = db.Column(db.BigInteger, default=0, nullable=False, index=True)
    monthly_kudos = db.Column(db.Integer, default=0, nullable=False)
    monthly_kudos_last_received = db.Column(db.DateTime, default=None)
    evaluating_kudos = db.Column(db.Integer, default=0, nullable=False)
    usage_multiplier = db.Column(db.Float, default=1.0, nullable=False)

    worker_invited = db.Column(db.Integer, default=0, nullable=False)
    public_workers = db.Column(db.Boolean, default=False, nullable=False)
    concurrency = db.Column(db.Integer, default=30, nullable=False)
    proxied_concurrency: Mapped[int | None] = db.Column(db.Integer, nullable=True)
    """The maximum number of waiting generations of one ``proxied_account`` of this service account, within ``concurrency``.

    It is null when the limit is off. ``concurrency`` still applies to the account as a whole.
    """

    workers = db.relationship("Worker", back_populates="user", cascade="all, delete-orphan")
    teams = db.relationship("Team", back_populates="owner", cascade="all, delete-orphan")
    styles = db.relationship("Style", back_populates="user", cascade="all, delete-orphan")
    style_collections = db.relationship("StyleCollection", back_populates="user", cascade="all, delete-orphan")
    sharedkeys = db.relationship("UserSharedKey", back_populates="user", cascade="all, delete-orphan")
    suspicions = db.relationship("UserSuspicions", back_populates="user", cascade="all, delete-orphan")
    records = db.relationship("UserRecords", back_populates="user", cascade="all, delete-orphan")
    roles: Mapped[list[UserRole]] = relationship("UserRole", back_populates="user", cascade="all, delete-orphan")
    stats = db.relationship("UserStats", back_populates="user", cascade="all, delete-orphan")
    problem_jobs = db.relationship("UserProblemJobs", back_populates="user", cascade="all, delete-orphan")
    waiting_prompts = db.relationship("WaitingPrompt", back_populates="user", cascade="all, delete-orphan")
    interrogations = db.relationship("Interrogation", back_populates="user", cascade="all, delete-orphan")
    worker_messages = db.relationship("WorkerMessage", back_populates="user", cascade="all, delete-orphan")
    filters = db.relationship("Filter", back_populates="user")

    ## TODO: Figure out how to make the below work
    # def get_role_expr(cls, role):
    #     subquery = db.session.query(UserRole.user_id
    #         ).filter(
    #             UserRole.user_role == UserRoleTypes.MODERATOR,
    #             UserRole.value == True,
    #             UserRole.user_id == cls.id
    #         ).correlate(
    #             cls
    #         ).as_scalar()
    #     return cls.id == subquery

    # Role hybrid_property getters iterate ``self.roles`` so the entire
    # user_roles row set is loaded once per user (first access triggers one
    # SELECT; subsequent accesses use the in-session cache). Separate
    # ``UserRole.query.filter_by(...).first()`` calls per role type added
    # 5–15 ms per request under load via 6–7 round-trips.
    def has_role(self, role_type) -> bool:
        for role in self.roles:
            if role.user_role == role_type:
                return bool(role.value)
        return False

    @hybrid_property
    def trusted(self) -> bool:
        return self.has_role(UserRoleTypes.TRUSTED)

    @trusted.inplace.expression
    @classmethod
    def _trusted_expression(cls) -> ColumnElement[bool]:
        return (
            exists()
            .where(
                UserRole.user_role == UserRoleTypes.TRUSTED,
                UserRole.value.is_(True),
                UserRole.user_id == cls.id,
            )
            .correlate(cls)
        )

    @staticmethod
    def get_supporter_ids() -> set[int]:
        """Return the user IDs of every financial supporter in this node's supporter caches.

        This is the set form of [`is_supporter`][horde.classes.base.user.User.is_supporter], for queries over many
        users. Both read the same caches, so a user is in this set exactly when `is_supporter` is true for them. The
        caches hold user IDs that supporters entered themselves, so an ID may not match any user.

        Returns:
            The IDs of the users in any supporter cache.
        """
        # Membership is the only test, as in `is_supporter`. The entitlement-filtered ID lists of the caches would leave
        # out a member whose entitlement is outside their range or cannot be compared.
        return set(patrons.get_member_ids() | stripe_subs.get_member_ids())

    @staticmethod
    def get_monthly_kudos_supporter_ids() -> set[int]:
        """Return the user IDs of the supporters considered by the monthly kudos assignment.

        Unlike [`get_supporter_ids`][horde.classes.base.user.User.get_supporter_ids], this reads the entitlement-filtered
        ID lists of the caches. A Patreon member's monthly kudos are computed from the member's entitlement, so a member
        whose entitlement is negative is not included.

        Returns:
            The IDs of the users in the entitlement-filtered supporter lists.
        """
        # The Patreon cache's ID list is capped at an entitlement of 1000 by default, for the name lists on the front
        # page. Lifting the cap includes every member with an entitlement of 0 or more.
        return set(patrons.get_ids(max_entitlement=math.inf)) | set(stripe_subs.get_ids())

    def is_supporter(self) -> bool:
        """Return whether the user currently supports the Horde financially.

        Every way of supporting the Horde counts the same, such as a Patreon membership or a Stripe subscription. Each
        support method keeps its own cache on this node, refreshed by its own job. This method and
        [`get_supporter_ids`][horde.classes.base.user.User.get_supporter_ids] read every such cache, so adding a support
        method means adding its cache to both. Support is not stored on the user, so there is nothing to grant when support
        starts and nothing to remove when it stops.

        Returns:
            True when the user is in any supporter cache.
        """
        return patrons.is_patron(self.id) or stripe_subs.is_patron(self.id)

    def is_trustworthy(self) -> bool:
        """Return whether the user gets the per-request allowances of a trusted user.

        Two kinds of user get these allowances, for different reasons:

        - A trusted user holds the stored trusted role. The role records reputation: the user earned it by contributing
          enough work to pass automatic promotion, or a moderator granted it. It stays until a moderator removes it.
        - A financial supporter currently supports the Horde, for example through Patreon, a Stripe subscription or
          another support method. Paying for the service is not a record of good conduct, so it does not grant the
          trusted role. A supporter gets the allowances only while
          [`is_supporter`][horde.classes.base.user.User.is_supporter] is true, and loses them when the support stops.

        Use this for allowances checked on each request:

        - sending more than one extra source image
        - the larger chat image total
        - disabling batching
        - exemption from the IP safety check on worker pops and, during raids, on image and interrogation requests
        - exemption from a worker's upfront kudos requirement for image and interrogation requests
        - having a request from an unsafe IP delivered to a worker whose owner is not trusted

        Checks that rest on reputation read [`trusted`][horde.classes.base.user.User.trusted] instead: worker counts and
        worker trust, kudos evaluation escrow, suspicion, moderation, and every SQL filter on the role.

        Returns:
            True for a trusted user or a current financial supporter.
        """
        return self.trusted or self.is_supporter()

    @hybrid_property
    def flagged(self) -> bool:
        return self.has_role(UserRoleTypes.FLAGGED)

    @flagged.expression
    def flagged(cls):
        subquery = (
            db.session.query(UserRole.user_id)
            .filter(
                UserRole.user_role == UserRoleTypes.FLAGGED,
                UserRole.value.is_(True),
                UserRole.user_id == cls.id,
            )
            .correlate(cls)
            .as_scalar()
        )
        return cls.id == subquery

    @hybrid_property
    def moderator(self) -> bool:
        return self.has_role(UserRoleTypes.MODERATOR)

    @moderator.expression
    def moderator(cls):
        subquery = (
            db.session.query(UserRole.user_id)
            .filter(
                UserRole.user_role == UserRoleTypes.MODERATOR,
                UserRole.value.is_(True),
                UserRole.user_id == cls.id,
            )
            .correlate(cls)
            .as_scalar()
        )
        return cls.id == subquery

    @hybrid_property
    def customizer(self) -> bool:
        return self.has_role(UserRoleTypes.CUSTOMIZER)

    @customizer.expression
    def customizer(cls):
        subquery = (
            db.session.query(UserRole.user_id)
            .filter(
                UserRole.user_role == UserRoleTypes.CUSTOMIZER,
                UserRole.value.is_(True),
                UserRole.user_id == cls.id,
            )
            .correlate(cls)
            .as_scalar()
        )
        return cls.id == subquery

    @hybrid_property
    def vpn(self) -> bool:
        return self.has_role(UserRoleTypes.VPN)

    @vpn.expression
    def vpn(cls):
        subquery = (
            db.session.query(UserRole.user_id)
            .filter(
                UserRole.user_role == UserRoleTypes.VPN,
                UserRole.value.is_(True),
                UserRole.user_id == cls.id,
            )
            .correlate(cls)
            .as_scalar()
        )
        return cls.id == subquery

    @hybrid_property
    def service(self) -> bool:
        return self.has_role(UserRoleTypes.SERVICE)

    @service.expression
    def service(cls):
        subquery = (
            db.session.query(UserRole.user_id)
            .filter(
                UserRole.user_role == UserRoleTypes.SERVICE,
                UserRole.value.is_(True),
                UserRole.user_id == cls.id,
            )
            .correlate(cls)
            .as_scalar()
        )
        return cls.id == subquery

    @hybrid_property
    def education(self) -> bool:
        return self.has_role(UserRoleTypes.EDUCATION)

    @education.expression
    def education(cls):
        subquery = (
            db.session.query(UserRole.user_id)
            .filter(
                UserRole.user_role == UserRoleTypes.EDUCATION,
                UserRole.value.is_(True),
                UserRole.user_id == cls.id,
            )
            .correlate(cls)
            .as_scalar()
        )
        return cls.id == subquery

    @hybrid_property
    def special(self) -> bool:
        user_role = UserRole.query.filter_by(user_id=self.id, user_role=UserRoleTypes.SPECIAL).first()
        return user_role is not None and user_role.value

    @special.expression
    def special(cls):
        subquery = (
            db.session.query(UserRole.user_id)
            .filter(
                UserRole.user_role == UserRoleTypes.SPECIAL,
                UserRole.value.is_(True),
                UserRole.user_id == cls.id,
            )
            .correlate(cls)
            .as_scalar()
        )
        return cls.id == subquery

    # ``oauth_id`` is unique, so a wiped account cannot keep a shared placeholder there; the marker
    # is followed by the account's own id. Every reader that must skip wiped accounts uses ``is_wiped``.
    WIPED_OAUTH_ID_PREFIX = "<wiped>"

    ANONYMOUS_OAUTH_ID: str = "anon"
    """The OAuth id of the anonymous account (user id 0)."""

    @hybrid_property
    def is_wiped(self) -> bool:
        return self.oauth_id.startswith(self.WIPED_OAUTH_ID_PREFIX)

    @is_wiped.expression
    def is_wiped(cls):
        return cls.oauth_id.like(f"{cls.WIPED_OAUTH_ID_PREFIX}%")

    @hybrid_property
    def deleted(self) -> bool:
        user_role = UserRole.query.filter_by(user_id=self.id, user_role=UserRoleTypes.DELETED).first()
        return user_role is not None and user_role.value

    @deleted.expression
    def deleted(cls):
        subquery = (
            db.session.query(UserRole.user_id)
            .filter(
                UserRole.user_role == UserRoleTypes.DELETED,
                UserRole.value.is_(True),
                UserRole.user_id == cls.id,
            )
            .correlate(cls)
            .as_scalar()
        )
        return cls.id == subquery

    def create(self):
        db.session.add(self)
        db.session.commit()
        self.check_for_bad_actor()
        logger.info(f"New User Created {self.get_unique_alias()}")

    def wipe(self):
        logger.info(f"User Wiped {self.get_unique_alias()}")
        self.username = "<wiped>"
        self.oauth_id = f"{self.WIPED_OAUTH_ID_PREFIX}{self.id}"
        self.contact = "<wiped>"
        for worker in self.workers:
            worker.delete()
        for sk in self.sharedkeys:
            db.session.delete(sk)
        db.session.commit()

    ANONYMOUS_MIN_KUDOS: int = -50
    """The anonymous account's minimum kudos balance."""

    PSEUDONYMOUS_MIN_KUDOS: int = 14
    """The minimum kudos balance of a pseudonymous account, whose OAuth id is a UUID."""

    REGISTERED_MIN_KUDOS: int = 25
    """The minimum kudos balance of every other account."""

    LOWEST_NON_ANONYMOUS_MIN_KUDOS: int = min(PSEUDONYMOUS_MIN_KUDOS, REGISTERED_MIN_KUDOS)
    """The lowest minimum kudos balance of an account that is not anonymous.

    The pseudonymous test parses the OAuth id as a UUID in Python, so SQL filters cannot separate pseudonymous accounts
    from registered ones and use this value for both.
    """

    def get_min_kudos(self) -> int:
        if self.is_anon():
            return self.ANONYMOUS_MIN_KUDOS
        elif self.is_pseudonymous():
            return self.PSEUDONYMOUS_MIN_KUDOS
        else:
            return self.REGISTERED_MIN_KUDOS

    def check_for_bad_actor(self):
        if len(self.username) > 30:
            self.username = self.username[:30]
            self.report_suspicion(reason=Suspicions.USERNAME_LONG)
        if is_profane(self.username):
            self.report_suspicion(reason=Suspicions.USERNAME_PROFANITY)

    def check_key(self, api_key):
        return self.api_key == api_key

    def set_username(self, new_username):
        if is_profane(new_username):
            return "Profanity"
        if len(new_username) > 30:
            return "Too Long"
        self.username = sanitize_string(new_username)
        db.session.commit()
        return "OK"

    def set_contact(self, new_contact):
        if self.contact == new_contact:
            return "OK"
        if is_profane(new_contact):
            return "Profanity"
        self.contact = sanitize_string(new_contact)
        db.session.commit()
        return "OK"

    def set_admin_comment(self, new_comment):
        if self.admin_comment == new_comment:
            return "OK"
        if is_profane(new_comment):
            return "Profanity"
        self.admin_comment = sanitize_string(new_comment)
        db.session.commit()
        return "OK"

    def generate_proxy_passkey(self):
        passkey = generate_api_key()
        self.proxy_passkey = passkey
        db.session.commit()
        return "OK"

    def set_user_role(self, role, value):
        user_role = UserRole.query.filter_by(
            user_id=self.id,
            user_role=role,
        ).first()
        if value is False:
            if user_role is None:
                return
            else:
                # No entry means false
                db.session.delete(user_role)
                db.session.commit()
                return
        if user_role is None:
            new_role = UserRole(user_id=self.id, user_role=role, value=value)
            db.session.add(new_role)
            db.session.commit()
            return
        if user_role.value is False:
            user_role.value = True
            db.session.commit()

    def set_trusted(self, is_trusted):
        # Anonymous can never be trusted
        if self.is_anon():
            return
        self.set_user_role(UserRoleTypes.TRUSTED, is_trusted)
        if self.trusted:
            for worker in self.workers:
                worker.paused = False

    def set_flagged(self, is_flagged):
        # Anonymous can never be flagged
        if self.is_anon():
            return
        self.set_user_role(UserRoleTypes.FLAGGED, is_flagged)
        # A module-level import would be circular: horde.database.functions imports this module.
        from horde.database.functions import get_worker_ids_of_user

        # set_user_role has committed the role, and each worker's row shows whether its owner is flagged.
        mark_worker_rows_dirty(get_worker_ids_of_user(self.id))

    def set_moderator(self, is_moderator):
        if self.is_anon():
            return
        self.set_user_role(UserRoleTypes.MODERATOR, is_moderator)
        if self.moderator:
            logger.warning(f"{self.username} Set as moderator")
            self.set_trusted(True)

    def set_customizer(self, is_customizer):
        if self.is_anon():
            return
        self.set_user_role(UserRoleTypes.CUSTOMIZER, is_customizer)

    def set_vpn(self, is_vpn):
        if self.is_anon():
            return
        self.set_user_role(UserRoleTypes.VPN, is_vpn)

    def set_service(self, is_service):
        if self.is_anon():
            return
        self.set_user_role(UserRoleTypes.SERVICE, is_service)

    def set_education(self, is_service):
        if self.is_anon():
            return
        self.set_user_role(UserRoleTypes.EDUCATION, is_service)

    def set_special(self, is_special):
        if self.is_anon():
            return
        self.set_user_role(UserRoleTypes.SPECIAL, is_special)

    def set_deleted(self, is_deleted):
        if self.is_anon():
            return
        if self.moderator:
            return
        self.set_user_role(UserRoleTypes.DELETED, is_deleted)

    def set_public_workers(self, has_public_workers):
        if self.is_anon():
            return
        self.public_workers = has_public_workers
        db.session.commit()

    def get_unique_alias(self):
        return f"{self.username}#{self.id}"

    def update_user_record(
        self,
        record_type: UserRecordTypes,
        record: str,
        increment_value: float,
        commit: bool = True,
        touch_activity: bool = False,
    ) -> None:
        # user_records is applier-maintained: append a counter posting the applier
        # folds into the row instead of upserting the hot row here. The quantity is
        # dimensioned by things or request counts, not kudos, so it rides the ledger
        # as a STAT_RECORD posting with the record type and record as its dimensions.
        project_user_record(
            self,
            record_type=record_type,
            record=record,
            increment=increment_value,
            touch_activity=touch_activity,
        )
        emit_kudos_stat_event(
            KudosEntryType.STAT_RECORD,
            round(increment_value, 2),
            user_id=self.id,
            unit=_USER_RECORD_UNITS[record_type],
            stat_action=record_type.name,
            record=record,
            detail={KudosAuditDetail.TOUCH_LAST_ACTIVE: True} if touch_activity else None,
            commit=commit,
        )

    def record_usage(
        self,
        raw_things: float,
        kudos: float,
        usage_type: str,
        commit: bool = True,
        reservation_id: str | None = None,
        *,
        style_reward: StyleReward | None = None,
    ) -> Decimal:
        """Debit a request's cost and count the request and its usage in the user's records.

        Args:
            raw_things: The things the request generates, before the usage multiplier.
            kudos: The kudos to debit.
            usage_type: The record the request and usage counts are kept under.
            commit: Commit the session afterwards.
            reservation_id: The admission hold the debit consumes.
            style_reward: The style surcharge ``kudos`` includes, carried on the debit's detail so the
                applier can credit the style's author what the debit collected.

        Returns:
            The part of the debit the minimum-balance floor forgave inline, which is only ever nonzero in
            shadow mode. In ledger mode the applier applies the floor when it folds the debit.
        """
        detail: dict[str, object] = {}
        if reservation_id is not None:
            detail[KudosAuditDetail.RESERVATION_ID] = reservation_id
        if style_reward is not None:
            detail.update(style_reward.audit_detail())
        floor_adjustment = self.modify_kudos(
            -kudos,
            "accumulated",
            commit=False,
            entry_type=KudosEntryType.GENERATION,
            detail=detail or None,
        )
        if reservation_id is not None:
            consume_user_reservation(reservation_id, kudos)
        self.update_user_record(
            record_type=UserRecordTypes.REQUEST,
            record=usage_type,
            increment_value=1,
            commit=False,
            touch_activity=not self.is_anon(),
        )
        self.update_user_record(
            record_type=UserRecordTypes.USAGE,
            record=usage_type,
            increment_value=raw_things * self.usage_multiplier / hv.thing_divisors[usage_type],
            commit=False,
        )
        if commit:
            db.session.commit()
        return floor_adjustment

    def record_contributions(self, raw_things, kudos, contrib_type, commit=True):
        self.update_user_record(
            record_type=UserRecordTypes.FULFILLMENT,
            record=contrib_type,
            increment_value=1,
            commit=False,
            touch_activity=True,
        )
        # While a worker is untrusted, half of all generated kudos go for evaluation
        if not self.trusted and not self.is_anon():
            kudos_eval = round(kudos / 2, 2)
            kudos -= kudos_eval
            self.modify_evaluating_kudos(kudos_eval, KudosEntryType.GENERATION)
            self.modify_kudos(kudos, "accumulated", commit=False, entry_type=KudosEntryType.GENERATION)
            self.check_for_trust()
        else:
            self.modify_kudos(kudos, "accumulated", commit=False, entry_type=KudosEntryType.GENERATION)
        self.update_user_record(
            record_type=UserRecordTypes.CONTRIBUTION,
            record=contrib_type,
            increment_value=raw_things / hv.thing_divisors[contrib_type],
            commit=False,
        )
        if commit:
            db.session.commit()

    def record_uptime(self, kudos: float, bypass_eval: bool = False, commit: bool = True) -> None:
        touch_user_activity(self)
        emit_kudos_stat_event(
            KudosEntryType.STAT_ACTIVITY,
            0,
            user_id=self.id,
            unit=KudosUnit.COUNT,
            record=KudosStatRecord.LAST_ACTIVE,
            detail={KudosAuditDetail.TOUCH_LAST_ACTIVE: True},
        )
        # While a worker is untrusted, all uptime kudos go for evaluation
        if not bypass_eval and not self.trusted and not self.is_anon():
            self.modify_evaluating_kudos(kudos, KudosEntryType.UPTIME_REWARD)
            self.check_for_trust()
        else:
            self.modify_kudos(kudos, "accumulated", commit=False, entry_type=KudosEntryType.UPTIME_REWARD)
        if commit:
            db.session.commit()

    def record_style(self, kudos: KudosAmount, contrib_type: str, *, commit: bool = True) -> None:
        """Credit the user for a request that ran under one of their styles.

        Args:
            kudos: The part of the style surcharge the request collected.
            contrib_type: The style's type, which is the record the style count is kept under.
            commit: Commit the session afterwards. The kudos applier passes False, since it credits
                inside its fold transaction.
        """
        self.update_user_record(
            record_type=UserRecordTypes.STYLE,
            record=contrib_type,
            increment_value=1,
            commit=False,
        )
        self.modify_kudos(kudos, "styled", commit=False, entry_type=KudosEntryType.STYLE_REWARD)
        if commit:
            db.session.commit()

    def promotion_status(self, threshold: int | float | Decimal | None) -> PromotionStatus:
        """Decide automatic promotion to trusted without applying it.

        ``check_for_trust`` promotes on PROMOTE. ``promotion_queue_criteria`` is the
        SQL form of the same decision for the moderation review queues; a change here
        must be mirrored there.

        Args:
            threshold: Evaluating-kudos level that opens promotion, or None when
                automatic promotion is disabled.

        Returns:
            PROMOTE when every criterion holds, BLOCKED_BY_SUSPICION when suspicion
            alone withholds it, NOT_A_CANDIDATE otherwise.
        """
        if threshold is None or self.evaluating_kudos <= threshold:
            return PromotionStatus.NOT_A_CANDIDATE
        if self.trusted or self.is_anon():
            return PromotionStatus.NOT_A_CANDIDATE
        if datetime.utcnow() - self.created < self.PROMOTION_MIN_ACCOUNT_AGE:
            return PromotionStatus.NOT_A_CANDIDATE
        if self.is_suspicious():
            return PromotionStatus.BLOCKED_BY_SUSPICION
        return PromotionStatus.PROMOTE

    @classmethod
    def promotion_queue_criteria(
        cls,
        threshold: int | float | Decimal | None,
        status: PromotionStatus,
    ) -> ColumnElement[bool]:
        """Return the SQL filter selecting accounts whose ``promotion_status`` is ``status``.

        This mirrors ``promotion_status`` so a review queue is one bounded query instead
        of a Python pass over every candidate. The evaluating-kudos bound is a plain
        range on ``ix_users_evaluating_kudos_rank``; the remaining terms are checked per
        row inside that range.

        Args:
            threshold: Evaluating-kudos level that opens promotion, or None when
                automatic promotion is disabled.
            status: PROMOTE or BLOCKED_BY_SUSPICION.

        Returns:
            A filter for ``User`` rows. It matches nothing when ``threshold`` is None.

        Raises:
            ValueError: If ``status`` is NOT_A_CANDIDATE, which is the complement of
                both queues and has no bounded form.
        """
        if status is PromotionStatus.NOT_A_CANDIDATE:
            raise ValueError("NOT_A_CANDIDATE has no queue filter")
        if threshold is None:
            return false()
        # evaluating_kudos is an integer, so ``> threshold`` equals ``> floor(threshold)``.
        # Binding an integer keeps the comparison on the integer column; a numeric
        # literal would cast the column and defeat the index.
        integer_threshold = math.floor(threshold)
        suspicion_count = select(func.count(UserSuspicions.id)).where(UserSuspicions.user_id == cls.id).correlate(cls).scalar_subquery()
        if status is PromotionStatus.BLOCKED_BY_SUSPICION:
            suspicion_criterion = suspicion_count >= cls.SUSPICION_THRESHOLD
        else:
            suspicion_criterion = suspicion_count < cls.SUSPICION_THRESHOLD
        return and_(
            cls.evaluating_kudos > integer_threshold,
            ~cls.trusted,
            cls.oauth_id != cls.ANONYMOUS_OAUTH_ID,
            cls.created <= datetime.utcnow() - cls.PROMOTION_MIN_ACCOUNT_AGE,
            suspicion_criterion,
        )

    def check_for_trust(self) -> None:
        """After a user passes the evaluation threshold (?? kudos)
        All the evaluating Kudos added to their total and they automatically become trusted
        Suspicious users do not automatically pass evaluation
        """
        if self.promotion_status(get_kudos_trust_threshold()) is not PromotionStatus.PROMOTE:
            return
        # The escrow-to-balance movement is applier-owned: the fold rule is that a
        # trusted user's evaluation escrow always drains to the spendable balance,
        # emitted by the applier as an EVALUATION_PROMOTION delta pair. Flipping the
        # trust flag is the whole decision here; no kudos posting is emitted inline,
        # so promotion timing can never strand an escrow posting.
        self.set_trusted(True)
        project_trust_promotion(self)

    def modify_monthly_kudos(self, monthly_kudos):
        # We always give upfront the monthly kudos to the user once.
        # If they already had some, we give the difference but don't change the date
        logger.info(f"Modifying monthly kudos of {self.get_unique_alias()} by {monthly_kudos}")
        if monthly_kudos > 0:
            self.modify_kudos(monthly_kudos, "recurring", entry_type=KudosEntryType.AWARD)
        if not self.monthly_kudos_last_received:
            self.monthly_kudos_last_received = datetime.utcnow()
            logger.info(f"Last received date set to {self.monthly_kudos_last_received}")
        self.monthly_kudos += monthly_kudos
        if self.monthly_kudos < 0:
            self.monthly_kudos = 0
        db.session.commit()

    def receive_monthly_kudos(self, force=False, prevent_date_change=False):
        logger.info(
            f"Checking {self.get_unique_alias()} for monthly kudos. "
            f"They currently have {self.kudos} kudos last received at {self.monthly_kudos_last_received}",
        )
        kudos_amount = self.calculate_monthly_kudos()
        if kudos_amount == 0:
            logger.warning(f"receive_monthly_kudos() received 0 kudos account {self.get_unique_alias()}")
            return
        if force:
            has_month_passed = True
        elif self.monthly_kudos_last_received:
            has_month_passed = datetime.utcnow() > next_monthly_grant_due(self.monthly_kudos_last_received)
        else:
            # If the user is supposed to receive Kudos, but doesn't have a last received date,
            # it means it is a moderator who hasn't received it the first time
            has_month_passed = True
        if has_month_passed:
            logger.info(
                f"Preparing to assign {kudos_amount} monthly kudos to {self.get_unique_alias()}. "
                f"Current total: {self.kudos}. Last received date: {self.monthly_kudos_last_received}",
            )
            # Not committing as it'll happen in modify_kudos() anyway
            if not self.monthly_kudos_last_received:
                self.monthly_kudos_last_received = datetime.utcnow()
            # We increase the last received date by 1 exact month from the previous reward time, to avoid date creeping forward
            elif not prevent_date_change:
                self.monthly_kudos_last_received = next_monthly_grant_due(self.monthly_kudos_last_received)
            self.modify_kudos(kudos_amount, "recurring", entry_type=KudosEntryType.AWARD)
            logger.info(
                f"User {self.get_unique_alias()} received their {kudos_amount} monthly Kudos. "
                f"Their new total is {self.kudos} and the last received date set to {self.monthly_kudos_last_received}",
            )

    def calculate_monthly_kudos(self):
        base_amount = self.monthly_kudos
        if self.moderator:
            base_amount += MODERATOR_MONTHLY_KUDOS
        base_amount += patrons.get_monthly_kudos(self.id)
        base_amount += stripe_subs.get_monthly_kudos(self.id)
        return base_amount

    def modify_kudos(
        self,
        kudos: KudosAmount,
        action: str = "accumulated",
        commit: bool = True,
        entry_type: KudosEntryType = KudosEntryType.ADMIN_ADJUSTMENT,
        detail: dict[str, object] | None = None,
    ) -> Decimal:
        """Record a signed movement of the user's spendable balance.

        Args:
            kudos: The signed amount.
            action: The per-action statistics bucket the movement counts under.
            commit: Commit the session afterwards.
            entry_type: The producing event's classification.
            detail: Audit metadata for the movement's posting.

        Returns:
            The amount the minimum-balance floor forgave inline. Only shadow mode applies the floor inline;
            in ledger mode this is zero and the applier applies the floor when it folds the posting.
        """
        # The spendable balance is applier-maintained: record the movement as a
        # signed ledger posting instead of mutating users.kudos here. The floor
        # clamp (ensure_kudos_positive) is reproduced by the applier at fold time.
        # The per-action UserStats total is unchanged and stays lock-free.
        logger.debug(f"recording {kudos} kudos movement for {self.get_unique_alias()} ({action}/{entry_type})")
        # The per-action UserStats total is applier-maintained too: the movement's
        # own posting carries the stats bucket in stat_action, and the applier folds
        # user_stats from it. No inline write of the hot per-user stats row.
        floor_adjustment = project_user_balance(self, kudos, action)
        emit_kudos_ledger_entry(entry_type, kudos, user_id=self.id, detail=detail)
        if floor_adjustment > 0:
            emit_kudos_ledger_entry(
                KudosEntryType.FLOOR_ADJUSTMENT,
                floor_adjustment,
                user_id=self.id,
                detail={KudosAuditDetail.REASON: "minimum_balance_floor"},
            )
        emit_kudos_stat_event(
            entry_type,
            kudos,
            user_id=self.id,
            unit=KudosUnit.KUDOS,
            stat_action=action,
            record=KudosStatRecord.USER_KUDOS,
        )
        if commit:
            db.session.commit()
        return floor_adjustment

    def modify_evaluating_kudos(
        self,
        kudos: KudosAmount,
        entry_type: KudosEntryType,
        commit: bool = False,
    ) -> None:
        # The evaluation escrow is applier-maintained too: record an escrow-marked
        # ledger posting instead of mutating users.evaluating_kudos here.
        project_user_escrow(self, kudos)
        emit_kudos_ledger_entry(entry_type, kudos, user_id=self.id, escrow=True)
        if commit:
            db.session.commit()

    def ensure_kudos_positive(self) -> None:
        if self.kudos < self.get_min_kudos():
            self.kudos = self.get_min_kudos()

    # def get_last_kudos_stat_time(action = "award"):
    #     return db.session.query(UserStats).filter_by(user_id=self.id).filter_by(action=action).first()

    def is_anon(self) -> bool:
        if self.oauth_id == self.ANONYMOUS_OAUTH_ID:
            return True
        return False

    def is_pseudonymous(self) -> bool:
        try:
            uuid.UUID(str(self.oauth_id))
            return True
        except ValueError:
            return False

    @classmethod
    def pseudonymous_condition(cls) -> ColumnElement[bool]:
        """Return a query condition that matches pseudonymous accounts.

        A pseudonymous registration stores ``str(uuid4())`` as its ``oauth_id``. The pattern matches that form, which has
        groups of 8, 4, 4, 4 and 12 characters joined by hyphens. OAuth IDs have a provider prefix such as ``g_``, so
        they do not match it. ``is_pseudonymous`` also accepts other spellings of a UUID, which registration does not
        write.
        """
        return cls.oauth_id.like("________-____-____-____-____________")

    def get_concurrency(self, models_requested=None, models_dict=None):
        if not models_requested:
            models_requested = []
        if not models_dict:
            models_dict = {}
        if not self.is_anon() or len(models_requested) == 0:
            return self.concurrency
        return self.concurrency  # FIXME: For this to work, each model_dict needs to contain a list of worker ids in the "workers" key
        found_workers = []
        for model_name in models_requested:
            model_dict = models_dict.get(model_name)
            if model_dict:
                for worker in model_dict["workers"]:
                    if worker not in found_workers:
                        found_workers.append(worker)
        # We allow 10 concurrency per worker serving the models requested
        allowed_concurrency = len(found_workers) * 4
        # logger.debug([allowed_concurrency,models_dict.get(model_name,{"count":0})["count"]])
        return allowed_concurrency

    def report_suspicion(self, amount=1, reason=Suspicions.USERNAME_PROFANITY, formats=None, *, commit: bool = True):
        """Record a suspicion against this user. An anonymous user is never suspicious.

        Args:
            amount: Suspicion amount; one row is recorded regardless.
            reason: Suspicion category.
            formats: Values interpolated into the category's diagnostic template.
            commit: Commit the suspicion at once. A caller inside a larger transaction, such as a submit's
                settlement, passes False so the suspicion is committed or rolled back with that transaction.
        """
        if not formats:
            formats = []
        # Anon is never considered suspicious
        if self.is_anon():
            return
        if reason not in [Suspicions.UNREASONABLY_FAST, Suspicions.TOO_MANY_JOBS_ABORTED] and int(reason) in self.get_suspicion_reasons():
            return
        new_suspicion = UserSuspicions(user_id=self.id, suspicion_id=int(reason))
        db.session.add(new_suspicion)
        if commit:
            db.session.commit()
        if reason:
            reason_log = SUSPICION_LOGS[reason].format(*formats)
            logger.warning(f"User '{self.id}' suspicion increased to {len(self.suspicions)}. Reason: {reason_log}")

    def get_suspicion_reasons(self):
        return set([s.suspicion_id for s in self.suspicions])

    def reset_suspicion(self):
        """Clears the user's suspicion and resets their reasons"""
        if self.is_anon():
            return
        db.session.query(UserSuspicions).filter_by(user_id=self.id).delete()
        db.session.commit()
        for worker in self.workers:
            worker.reset_suspicion()

    def get_suspicion(self):
        return db.session.query(UserSuspicions).filter_by(user_id=self.id).count()

    def count_workers(self):
        return len(self.workers)

    def count_sharedkeys(self):
        return len(self.sharedkeys)

    def max_sharedkeys(self):
        if self.trusted:
            return 10
        if self.education:
            return 1000
        return 3

    def is_suspicious(self) -> bool:
        if self.trusted:
            return False
        if len(self.suspicions) >= self.SUSPICION_THRESHOLD:
            return True
        return False

    def exceeding_ipaddr_restrictions(self, ipaddr):
        """Checks that the ipaddr of the new worker does not have too many other workers
        to prevent easy spamming of new workers with a script
        """
        ipcount = 0
        for worker in self.workers:
            if worker.ipaddr == ipaddr:
                ipcount += 1
        if self.trusted:
            if ipcount > self.SAME_IP_TRUSTED_WORKER_THRESHOLD and ipcount > self.worker_invited:
                return True
        elif ipcount > self.SAME_IP_WORKER_THRESHOLD and ipcount > self.worker_invited:
            return True
        return False

    def is_stale(self):
        # Stale users have to be inactive for a month
        days_threshold = 30
        days_inactive = (datetime.utcnow() - self.last_active).days
        if days_inactive < days_threshold:
            return False
        # Stale user have to have little accumulated kudos.
        # The longer a user account is inactive. the more kudos they need to have stored to not be deleted
        # logger.debug([days_inactive,self.kudos, 10 * (days_inactive - days_threshold)])
        if self.kudos > 10 * (days_inactive - days_threshold):
            return False
        # Anonymous cannot be stale
        if self.is_anon():
            return False
        if self.moderator:
            return False
        if self.trusted:
            return False
        logger.debug([days_inactive, self.kudos, 10 * (days_inactive - days_threshold)])
        return True

    def compile_kudos_details(self):
        kudos_details_dict = {}
        for stat in self.stats:
            kudos_details_dict[stat.action] = stat.value
        return kudos_details_dict

    def compile_records_details(self):
        records_dict = {}
        for r in self.records:
            rtype = r.record_type.name.lower()
            if rtype not in records_dict:
                records_dict[rtype] = {}
            record_key = r.record
            if r.record_type in {UserRecordTypes.USAGE, UserRecordTypes.CONTRIBUTION} and r.record in hv.thing_names:
                record_key = hv.thing_names[r.record]
            records_dict[rtype][record_key] = r.value
        return records_dict

    @logger.catch(reraise=True)
    def get_active_generation_ids_by_type(self) -> dict[str, list[str]]:
        """Return the ids of this user's direct live requests grouped by ``wp_type``.

        Reads only the two columns needed; iterating the ``waiting_prompts`` relationship would load whole rows
        (prompt, params, gen_payload, ...) for every live request of the account. The anonymous account's ids are
        not exposed: it gets an empty list under the first type only.
        """
        # Imported here: horde.classes.base.waiting_prompt transitively imports this module at import time.
        from horde.classes.base.waiting_prompt import WaitingPrompt

        active_generations: dict[str, list[str]] = {}
        id_and_type_rows = (
            db.session.query(WaitingPrompt.id, WaitingPrompt.wp_type)
            .filter(WaitingPrompt.user_id == self.id, WaitingPrompt.sharedkey_id.is_(None))
            .all()
        )
        for waiting_prompt_id, wp_type in id_and_type_rows:
            active_generations.setdefault(wp_type, [])
            if self.is_anon():
                break
            active_generations[wp_type].append(str(waiting_prompt_id))
        return active_generations

    def get_details(self, details_privilege=0):
        ret_dict = {
            "username": self.get_unique_alias(),
            "id": self.id,
            "kudos": self.kudos,
            "kudos_details": self.compile_kudos_details(),
            "usage": {},  # Obsolete in favor or records
            "contributions": {},  # Obsolete in favor or records
            "records": self.compile_records_details(),
            "concurrency": self.concurrency,
            "worker_invited": self.worker_invited,
            "moderator": self.moderator,
            "trusted": self.trusted,
            "flagged": self.flagged,
            "pseudonymous": self.is_pseudonymous(),
            "worker_count": self.count_workers(),
            "account_age": (datetime.utcnow() - self.created).total_seconds(),
            "service": self.service,
            "deleted": self.deleted,
            "education": self.education,
            "customizer": self.customizer,
            # unnecessary information, since the workers themselves wil be visible
            # "public_workers": self.public_workers,
        }
        styles_array = []
        for s in self.styles:
            if s.public or details_privilege >= 1:
                styles_array.append(
                    {
                        "name": s.get_unique_name(),
                        "id": str(s.id),
                        "type": str(s.style_type),
                    },
                )
        ret_dict["styles"] = styles_array
        if self.public_workers or details_privilege >= 1:
            workers_array = []
            for worker in self.workers:
                workers_array.append(str(worker.id))
            ret_dict["worker_ids"] = workers_array
        if details_privilege >= 1:
            sharedkeys_array = []
            for sk in self.sharedkeys:
                sharedkeys_array.append(str(sk.id))
            ret_dict["sharedkey_ids"] = sharedkeys_array
            ret_dict["contact"] = self.contact
            ret_dict["proxied_concurrency"] = self.proxied_concurrency
            ret_dict["vpn"] = self.vpn
            ret_dict["special"] = self.special
            ret_dict["active_generations"] = self.get_active_generation_ids_by_type()
        if details_privilege >= 2:
            mk_dict = {
                "amount": self.calculate_monthly_kudos(),
                "last_received": self.monthly_kudos_last_received,
            }
            ret_dict["evaluating_kudos"] = self.evaluating_kudos
            ret_dict["monthly_kudos"] = mk_dict
            ret_dict["suspicious"] = len(self.suspicions)
            ret_dict["admin_comment"] = self.admin_comment
            ret_dict["proxy_passkey"] = self.proxy_passkey
        return ret_dict

    def import_suspicions(self, suspicions):
        for s in suspicions:
            new_suspicion = UserSuspicions(user_id=self.id, suspicion_id=int(s))
            db.session.add(new_suspicion)
        db.session.commit()

    def import_kudos_details(self, kudos_details):
        for key in kudos_details:
            new_kd = UserStats(user_id=self.id, action=key, value=kudos_details[key])
            db.session.add(new_kd)
        db.session.commit()

    def refresh_cache(self):
        try:
            privileges = [0, 1, 2]  # public, self-view, moderator
            for privilege in privileges:
                cache_name = f"cached_user_id_v2_{self.id}_privilege_{privilege}"
                hr.horde_r_delete(cache_name)

            api_cache_name = f"cached_apikey_user_v2_{self.api_key}"
            hr.horde_r_delete(api_cache_name)

        except Exception:
            return None

    def record_problem_job(self, procgen, ipaddr, worker, prompt):
        """Capture worker-reported evidence, record the problem job, and notify moderators past the thresholds.

        Args:
            procgen: Reported generation and its waiting request.
            ipaddr: Request origin.
            worker: Worker making the report.
            prompt: Effective worker input, not original submission provenance.

        Side Effects:
            Persists evidence independently of this session, records the problem job, and may send a Discord alert.
        """
        from horde.classes.base.waiting_prompt import SubmittedPromptPurpose
        from horde.database.prompt_moderation import (
            PromptEvidence,
            PromptModerationReason,
            record_prompt_evidence,
            subjectless_origin_text,
        )

        # Capture every worker-reported problem job before notification thresholds
        # or account exceptions return. The pre-moderation stage is unavailable here;
        # never invent it from either the raw submission or the effective prompt.
        models = procgen.wp.get_model_names()
        event_id = record_prompt_evidence(
            PromptEvidence(
                user_id=self.id,
                reason=PromptModerationReason.WORKER_CSAM,
                submitted_prompt=procgen.wp.read_privileged_submitted_prompt(
                    purpose=SubmittedPromptPurpose.MODERATION_EVIDENCE,
                ),
                moderation_prompt=None,
                effective_prompt=prompt,
                request_id=str(procgen.wp.id),
                job_id=str(procgen.id),
                worker_id=str(worker.id),
                proxied_account=procgen.wp.proxied_account,
                service_user_id=procgen.wp.service_user_id,
                ipaddr=ipaddr,
                models=models,
            ),
        )
        # A style's shared key can pay for a service account's request. The service identifies the user who sent it, so
        # the report counts against the service's user and not against the owner of the key.
        service_account = db.session.get(User, procgen.wp.service_user_id) if procgen.wp.service_user_id is not None else None
        reported_account = service_account or self
        # We do not report the admin as they do dev work often.
        if reported_account.id == 1:
            return
        origin = ipaddr
        ipaddr = CounterMeasures.ip_subject(origin)
        new_problem_job = UserProblemJobs(
            user_id=self.id,
            ipaddr=ipaddr,
            origin_text=subjectless_origin_text(origin, ipaddr),
            job_id=procgen.id,
            worker_id=worker.id,
            proxied_account=procgen.wp.proxied_account,
            service_user_id=procgen.wp.service_user_id,
        )
        db.session.add(new_problem_job)
        db.session.commit()
        HOURLY_THRESHOLD = 50
        DAILY_THRESHOLD = 200
        redis_id = reported_account.id
        latest_user = reported_account.get_unique_alias()
        if reported_account.service or service_account is not None:
            redis_id = f"{redis_id}:{procgen.wp.proxied_account}"
            latest_user = f"{latest_user}:{procgen.wp.proxied_account}"
        loras = [lor["name"] for lor in procgen.wp.params.get("loras", [])]

        def alert(subject: str, count: int, threshold: int, window: str) -> str:
            # The prompt and the address stay in the evidence row. A Discord message outlives the
            # evidence retention window and cannot be redacted, so the alert carries only the event ID
            # and identifiers a moderator needs to open it. The mute matches the Redis key set below.
            lines = [
                f"CSAM censor threshold: {subject}",
                f"{count} worker reports in the past {window} (threshold {threshold}). Muted for this subject for 1 {window}.",
                f"Latest: event {event_id if event_id is not None else 'unavailable (evidence write failed)'}, "
                f"job {procgen.id}, worker {worker.name} ({worker.id})",
                f"Models: {', '.join(models) or 'none'}. LoRAs: {', '.join(loras) or 'none'}.",
            ]
            if event_id is not None:
                review_url = moderation_event_url(event_id)
                lines.append(f"Review: {review_url}" if review_url else f"Review: event {event_id} in the frontpage Prompts tab.")
            return "\n".join(lines)

        # Manual exception for pawky as they won't add proxied_accounts for a while
        # And I'm tired of seeing reports from their user instead of from IPs
        # TODO: Remove id check once pawkygame adds proxied_accounts
        if not reported_account.is_anon() and reported_account.id != 1560:
            account_subject = f"account {latest_user}"
            # Count reports on requests that the account paid for itself, and on requests that it sent as a service while a
            # style's key paid. A report of the second kind is not counted for the account that paid.
            user_count_q = UserProblemJobs.query.filter(
                UserProblemJobs.proxied_account == procgen.wp.proxied_account,
                or_(
                    and_(UserProblemJobs.user_id == reported_account.id, UserProblemJobs.service_user_id.is_(None)),
                    UserProblemJobs.service_user_id == reported_account.id,
                ),
            )
            user_hourly = user_count_q.filter(
                UserProblemJobs.created > datetime.utcnow() - dateutil.relativedelta.relativedelta(hours=+1),
            ).count()
            if user_hourly > HOURLY_THRESHOLD:
                if hr.horde_r_get(f"user_{redis_id}_hourly_problem_notified"):
                    return
                send_problem_user_notification(alert(account_subject, user_hourly, HOURLY_THRESHOLD, "hour"))
                hr.horde_r_setex(f"user_{redis_id}_hourly_problem_notified", timedelta(hours=1), 1)
                return
            user_daily = user_count_q.filter(
                UserProblemJobs.created > datetime.utcnow() - dateutil.relativedelta.relativedelta(days=+1),
            ).count()
            if user_daily > DAILY_THRESHOLD:
                # We don't want to spam notifications
                if hr.horde_r_get(f"user_{redis_id}_daily_problem_notified"):
                    return
                send_problem_user_notification(alert(account_subject, user_daily, DAILY_THRESHOLD, "day"))
                hr.horde_r_setex(f"user_{redis_id}_daily_problem_notified", timedelta(days=1), 1)
                return
        # Without a subject the records match no address, and counting ipaddr=None would pool every subjectless
        # report from every account into one alert and one mute key.
        if ipaddr is None:
            return
        # The pseudonym prefix lets a moderator match repeat alerts for one address in the channel without the
        # address itself appearing there. No pseudonym exists under a placeholder secret.
        subject_key = CounterMeasures.ip_subject_key(ipaddr)
        ip_subject = f"IP subject {subject_key[:12]}" if subject_key else "one IP subject"
        ip_subject = f"{ip_subject}, latest account {latest_user}"
        ip_count_q = UserProblemJobs.query.filter_by(ipaddr=ipaddr)
        ip_hourly = ip_count_q.filter(
            UserProblemJobs.created > datetime.utcnow() - dateutil.relativedelta.relativedelta(hours=+1),
        ).count()
        if ip_hourly > HOURLY_THRESHOLD:
            if hr.horde_r_get(f"ip_{ipaddr}_hourly_problem_notified"):
                return
            send_problem_user_notification(alert(ip_subject, ip_hourly, HOURLY_THRESHOLD, "hour"))
            hr.horde_r_setex(f"ip_{ipaddr}_hourly_problem_notified", timedelta(hours=1), 1)
            return
        ip_daily = ip_count_q.filter(
            UserProblemJobs.created > datetime.utcnow() - dateutil.relativedelta.relativedelta(days=+1),
        ).count()
        if ip_daily > DAILY_THRESHOLD:
            if hr.horde_r_get(f"ip_{ipaddr}_daily_problem_notified"):
                return
            send_problem_user_notification(alert(ip_subject, ip_daily, DAILY_THRESHOLD, "day"))
            hr.horde_r_setex(f"ip_{ipaddr}_daily_problem_notified", timedelta(days=1), 1)
            return
