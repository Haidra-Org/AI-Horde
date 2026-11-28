# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import enum
from typing import Any


class KudosEntryType(enum.StrEnum):
    """Classifies a kudos ledger posting by the business event that produced it.

    The entry type does not imply direction: each posting carries a signed
    ``amount`` and the applier folds it into exactly one balance. The type is
    the audit and reporting axis, and new business events extend it.

    Members document which postings the producing event emits:

    * ``GENERATION`` -- a generation or interrogation settlement: worker-balance
      credit, worker-owner credit (half to escrow while untrusted), and
      requester debit (each a separate posting).
    * ``UPTIME_REWARD`` -- a worker uptime crossing: worker-balance credit and
      owner credit (escrow while untrusted, unless the worker type bypasses it).
    * ``EVALUATION_PROMOTION`` -- a trust promotion delta pair: escrow debit and
      spendable-balance credit for the amount read at promotion time.
    * ``TRANSFER`` -- a user-to-user gift: source debit and destination credit.
    * ``ADMIN_ADJUSTMENT`` -- an administrator balance delta.
    * ``AWARD`` -- an award or recurring monthly-kudos credit.
    * ``STYLE_REWARD`` is the style-owner credit for the part of a style surcharge
      that the requester's activation debit collected.
    * ``STAT_RECORD`` -- a per-user records movement (request/fulfilment counts
      and scaled thing totals); denominated in ``count`` or ``things``, not kudos.
    * ``STAT_CONTRIBUTION`` -- a worker aggregate movement (contributions things,
      fulfilment count); denominated in ``things`` or ``count``, not kudos.
    * ``FLOOR_ADJUSTMENT`` -- explicit supply created when the compatibility
      minimum-balance rule forgives the part of a debit below an account floor.
    * ``STAT_ACTIVITY`` -- an asynchronous ``users.last_active`` touch that
      keeps settlement transactions from locking requester/worker-owner rows.
    """

    GENERATION = "GENERATION"
    UPTIME_REWARD = "UPTIME_REWARD"
    EVALUATION_PROMOTION = "EVALUATION_PROMOTION"
    TRANSFER = "TRANSFER"
    ADMIN_ADJUSTMENT = "ADMIN_ADJUSTMENT"
    AWARD = "AWARD"
    STYLE_REWARD = "STYLE_REWARD"
    STAT_RECORD = "STAT_RECORD"
    STAT_CONTRIBUTION = "STAT_CONTRIBUTION"
    STAT_ACTIVITY = "STAT_ACTIVITY"
    FLOOR_ADJUSTMENT = "FLOOR_ADJUSTMENT"
    RECONCILIATION = "RECONCILIATION"


class KudosLedgerMode(enum.StrEnum):
    """Runtime cutover mode for kudos mutations."""

    SHADOW = "shadow"
    LEDGER = "ledger"


class KudosUnit(enum.StrEnum):
    """Units accepted by the kudos projection event schemas."""

    KUDOS = "kudos"
    THINGS = "things"
    COUNT = "count"


class KudosStatRecord(enum.StrEnum):
    """Reserved record discriminators interpreted by the stats projector."""

    USER_KUDOS = "user_kudos"
    WORKER_KUDOS = "worker_kudos"
    LAST_ACTIVE = "last_active"


class KudosStatEventQuarantineReason(enum.StrEnum):
    """Classifies deterministic statistic-event projection failures."""

    MISSING_USER = "missing_user"
    STAT_ACTION_TOO_LONG = "stat_action_too_long"
    RECORD_TOO_LONG = "record_too_long"
    INVALID_USER_KUDOS = "invalid_user_kudos"
    INVALID_WORKER_KUDOS = "invalid_worker_kudos"
    INVALID_STAT_RECORD = "invalid_stat_record"
    INVALID_STAT_RECORD_UNIT = "invalid_stat_record_unit"
    INVALID_STAT_CONTRIBUTION = "invalid_stat_contribution"
    INVALID_STAT_ACTIVITY = "invalid_stat_activity"
    UNKNOWN_PROJECTION = "unknown_projection"


class KudosAggregate(enum.StrEnum):
    """Worker and team aggregate names interpreted by the stats projector."""

    CONTRIBUTIONS = "contributions"
    FULFILMENTS = "fulfilments"


class KudosAuditDetail(enum.StrEnum):
    """Stable keys stored in kudos audit metadata."""

    REASON = "reason"
    RESERVATION_ID = "reservation_id"
    SNAPSHOT_ID = "snapshot_id"
    TOUCH_LAST_ACTIVE = "touch_last_active"
    STYLE_AUTHOR_ID = "style_author_id"
    """On an activation debit, the user id of the author of the style the request runs under."""
    STYLE_SURCHARGE = "style_surcharge"
    """On an activation debit, the part of the debit that is the style surcharge owed to the author."""
    STYLE_TYPE = "style_type"
    """On an activation debit, the style's type, which is the record the author's style count is kept under."""


class KudosIdempotencyKind(enum.StrEnum):
    """Classifies the posting set an idempotency key protects."""

    TRANSFER = "transfer"
    REPAIR = "repair"


class KudosRetentionDataset(enum.StrEnum):
    """Names the event table a retention unit belongs to."""

    CURRENCY = "currency"
    """The ``kudos_ledger`` postings."""
    STATISTICS = "statistics"
    """The ``kudos_stat_events`` counter events."""


class KudosRetentionState(enum.StrEnum):
    """Tracks one retention unit through its removal steps.

    Statistics units move ``PENDING``, ``ROLLED_UP``, ``DUMPED`` (or ``DUMP_FAILED`` while the dump is retried, and
    ``DUMP_WAIVED`` when an operator gives up on it), then ``DROPPED``. Currency units move ``PENDING``,
    ``CHECKPOINTED``, ``EXPORTED``, ``VERIFIED``, then ``DROPPED``. With a drop grace period, units of both datasets
    pass through ``DETACHED`` between their drop-ready state and ``DROPPED``. Any state before ``DROPPED`` can become
    ``BLOCKED``. An operator returns a blocked unit to ``PENDING``, or to ``CHECKPOINTED`` when its checkpoint is
    already committed.
    """

    PENDING = "pending"
    ROLLED_UP = "rolled_up"
    """Statistics only. The unit's rows are folded into rollups and its quarantined rows moved."""
    DUMPED = "dumped"
    """Statistics only. The archive dump of the unit was written."""
    DUMP_FAILED = "dump_failed"
    """Statistics only. The last dump attempt failed. Later ticks retry the dump, and the unit is not removable yet."""
    DUMP_WAIVED = "dump_waived"
    """Statistics only. The unit is dropped without a dump, because an operator accepted the loss of the raw rows or no
    archive is configured. The rollup alone replaces the unit."""
    CHECKPOINTED = "checkpointed"
    """Currency only. The per-user checkpoint and daily statements for the unit are committed."""
    EXPORTED = "exported"
    """Currency only. The unit's rows were written to the archive."""
    VERIFIED = "verified"
    """Currency only. The archive object was read back and matched its manifest and the online rows."""
    DETACHED = "detached"
    """The unit's partition is detached from its parent but not dropped, so an operator can still reattach it. The
    drop follows once the drop grace period has passed since ``detached_at``. The unit is drop-ready, and its state
    before the detach is kept in ``state_before_detach``."""
    DROPPED = "dropped"
    BLOCKED = "blocked"


class State(enum.Enum):
    WAITING = 0
    PROCESSING = 1
    DONE = 2
    CANCELLED = 3
    FAULTED = 4
    PARTIAL = 5


class RequestTerminalOutcome(enum.StrEnum):
    """Classify the first terminal state reached by a generation request."""

    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAULTED = "faulted"
    LEGACY_TERMINAL = "legacy_terminal"
    EXPIRED_UNSTARTED = "expired_unstarted"
    EXPIRED_AFTER_START = "expired_after_start"


class ImageGenState(enum.Enum):
    OK = 0
    CENSORED = 1
    CANCELLED = 3
    FAULTED = 4


class UserRecordTypes(enum.Enum):
    CONTRIBUTION = 0
    USAGE = 1
    FULFILLMENT = 3
    REQUEST = 4
    STYLE = 5


class UserRoleTypes(enum.StrEnum):
    """Represents a role that an account can hold.

    A member's value is the role's name in the API and in a shared key's stored roles. The ``user_roles`` table stores
    the member's name, in uppercase, so the values can differ from the database labels.
    """

    MODERATOR = "moderator"
    TRUSTED = "trusted"
    FLAGGED = "flagged"
    CUSTOMIZER = "customizer"
    VPN = "vpn"
    SPECIAL = "special"
    SERVICE = "service"
    EDUCATION = "education"
    DELETED = "deleted"


class ReturnedEnum(enum.Enum):
    @property
    def code(self) -> str:
        return self.name

    @property
    def message(self) -> Any:
        return self.value


class WarningMessage(ReturnedEnum):
    NoAvailableWorker = (
        "Warning: No available workers can fulfill this request. "
        "It will expire in 20 minutes unless a worker appears. "
        "Please confider reducing its size of the request or choosing a different model."
    )
    ClipSkipMismatch = "The clip skip specified for this generation does not match the requirements of one of the requested models."
    StepsTooFew = "The steps specified for this generation are too few for this model."
    StepsTooMany = "The steps specified for this generation are too many for this model."
    CfgScaleMismatch = "The cfg scale specified for this generation does not match the requirements of one of the requested models."
    CfgScaleTooSmall = "The cfg_scale specified for this generation is too small for this model."
    CfgScaleTooLarge = "The cfg_scale specified for this generation is too large for this model."
    SamplerMismatch = "The requested sampler does not match the requirements for one of the requested models."
    SchedulerMismatch = "The requested scheduler does not match the requirements for one of the requested models."
    CfgPPScaleTooLarge = (
        "The requested sampler applies the CFG++ correction, which expects a cfg_scale of roughly 1 to 2. "
        "The image still renders at the cfg_scale given, but is likely to be oversaturated."
    )


class BaselineFeature(enum.StrEnum):
    """Name one request feature whose acceptance depends on the baselines the request names.

    Members are declared in the order the request path evaluates them, so a request tripping two
    features is always refused for the same one.
    """

    FLOW_SHIFT = "flow_shift"
    HIRES_FIX = "hires_fix"
    TRANSPARENT = "transparent"
    QR_CODE = "qr_code"
    CONTROL_TYPE_UNAVAILABLE = "control_type_unavailable"
    CONTROL_TYPE = "control_type"
    REMIX = "remix"
