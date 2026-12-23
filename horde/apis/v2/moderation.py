# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Expose moderator-only review of retained evidence, promotion candidates, paused workers and linked accounts,
moderator suspension of shared keys, and restrictions on single users of a service.

Every resource here requires a moderator ``apikey``. Every response has ``Cache-Control: private, no-store``, because
the payloads hold account identity, IP addresses, network pseudonyms, key policies and retained prompt text.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from flask_restx import Resource, fields, inputs, reqparse

import horde.apis.limiter_api as lim
from horde import exceptions as e
from horde import r2
from horde.access_control import MODERATOR_SETTABLE_STATUSES, SharedKeyActor, SharedKeyLimits, SharedKeyStatus
from horde.account_links import list_account_links, list_subject_accounts
from horde.apis.models.v2 import UTCDateTime
from horde.apis.v2.base import api, check_for_mod, check_proxied_account, models
from horde.classes.base.prompt_moderation import MAX_NOTE_CHARACTERS, EvidenceTextState, PromptModerationReason
from horde.classes.base.proxied_account import MAX_RESTRICTION_REASON_CHARACTERS, ProxiedAccountRestriction, RestrictionLevel
from horde.classes.base.user import User, UserSharedKey
from horde.classes.base.waiting_prompt import MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS
from horde.countermeasures import CounterMeasures
from horde.database import functions as database
from horde.database import moderation as moderation_db
from horde.database import prompt_moderation as evidence_db
from horde.database import proxied_accounts
from horde.database.sharedkeys import change_sharedkey_status
from horde.end_user import blocked_refusals_key, proxied_account_timeout_key
from horde.flask import db
from horde.limiter import limiter
from horde.suspicions import Suspicions

PRIVATE_HEADERS: dict[str, str] = {"Cache-Control": "private, no-store"}
"""The caching headers of every response here.

The payloads carry account identity, addresses and prompt text, so no shared or browser cache may keep them.
"""
MAX_EVIDENCE_PAGE: int = 100
"""The most events one evidence page returns.

An event carries up to three prompt stages of ``MAX_EVIDENCE_CHARACTERS`` each, so 100 events bound a page near five
million characters of prompt text.
"""
MAX_OPERATIONS_PAGE: int = 500
"""The most rows one overview queue or suspicion history page returns.

Each overview row loads its account's or worker's relationships, so the bound caps the rows those reads return and the
time one request holds a database connection, while one page still covers the whole of a normal review queue.
"""
IP_SUBJECT_KEY_PATTERN: re.Pattern[str] = re.compile(r"[0-9a-f]{64}")
"""The form of an address pseudonym, the hex HMAC-SHA256 digest ``CounterMeasures.ip_subject_key`` returns."""


def _moderator_limits() -> list[Any]:
    """Return the rate limits of a moderator resource: 120 reads and 30 writes a minute per API key and resource.

    Moderators share office addresses and VPN exits, so the count follows the key. Each limit is scoped to its
    resource's endpoint, so all of one resource's paths, such as the notes of every event, share one budget. A request
    without a key counts against the anonymous key's bucket, and the missing header refuses it anyway.
    """
    return [
        limiter.limit("120/minute", key_func=lim.get_request_api_key_per_method, methods=["GET"]),
        limiter.limit(
            "30/minute",
            key_func=lim.get_request_api_key_per_method,
            methods=[
                "POST",
                "PUT",
                "PATCH",
                "DELETE",
            ],
        ),
    ]


def _add_moderator_credentials(parser: reqparse.RequestParser) -> None:
    """Add the moderator key and client agent headers every resource here requires."""
    parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )


def _parse_utc_bound(value: str | None, field: str) -> datetime | None:
    """Convert an ISO 8601 bound with an explicit timezone into a naive UTC datetime.

    Raises:
        e.BadRequest: The value is not ISO 8601 or carries no timezone.
    """
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as err:
        raise e.BadRequest(f"{field} must be an ISO 8601 timestamp", rc="InvalidModerationTimeRange") from err
    if parsed.tzinfo is None:
        raise e.BadRequest(f"{field} must carry an explicit timezone", rc="InvalidModerationTimeRange")
    return parsed.astimezone(UTC).replace(tzinfo=None)


def _assert_page_bounds(limit: int, before_id: int | None, maximum: int) -> None:
    """Reject a page size or descending cursor outside the documented range.

    Raises:
        e.BadRequest: The page size or the cursor is out of range.
    """
    if not 1 <= limit <= maximum:
        raise e.BadRequest(f"limit must be between 1 and {maximum}", rc="InvalidOperationsLimit")
    if before_id is not None and before_id < 1:
        raise e.BadRequest("before_id must be positive", rc="InvalidOperationsCursor")


def _parse_ipaddr_filter(value: str | None) -> str | None:
    """Parse the ``ipaddr`` filter into an IP subject; a missing or blank value restricts nothing.

    Raises:
        e.BadRequest: The value is neither an address nor an IPv6 network of /64 or narrower.
    """
    if value is None or not value.strip():
        return None
    try:
        return CounterMeasures.parse_ip_subject(value)
    except ValueError as err:
        raise e.BadRequest(
            "ipaddr must be an IP address or an IPv6 network of /64 or narrower",
            rc="InvalidModerationAddressFilter",
        ) from err


def _assert_ip_subject_key(value: str | None) -> str | None:
    """Validate the ``ip_subject_key`` filter.

    Raises:
        e.BadRequest: The value is not 64 lowercase hexadecimal characters.
    """
    if value is not None and IP_SUBJECT_KEY_PATTERN.fullmatch(value) is None:
        raise e.BadRequest("ip_subject_key must be 64 lowercase hexadecimal characters", rc="InvalidModerationAddressFilter")
    return value


def _assert_note(note: str, *, field: str = "note", maximum: int = MAX_NOTE_CHARACTERS) -> None:
    """Validate moderator text against the length and character limits.

    Args:
        note: The text a moderator sent.
        field: The request field, for the message.
        maximum: The most characters the field's column holds.

    Raises:
        e.BadRequest: With ``InvalidModerationNote``.
    """
    if not note.strip() or len(note) > maximum or "\x00" in note:
        raise e.BadRequest(
            f"{field} must be 1 to {maximum} characters and contain no NUL characters",
            rc="InvalidModerationNote",
        )


def _moderation_reasons(values: list[str] | None) -> list[PromptModerationReason] | None:
    """Validate repeated evidence reason filters.

    Raises:
        e.BadRequest: A value is not a moderation reason.
    """
    if values is None:
        return None
    reasons = []
    for value in values:
        try:
            reasons.append(PromptModerationReason(value))
        except ValueError as err:
            raise e.BadRequest(f"Unknown moderation reason {value}", rc="InvalidModerationReason") from err
    return reasons


class OperationsPromptEvents(Resource):
    """Return actionable evidence; ordinary filter replacements are not events."""

    decorators = _moderator_limits()

    get_parser = reqparse.RequestParser()
    _add_moderator_credentials(get_parser)
    get_parser.add_argument("limit", type=int, default=50, help="Rows per page (1-100).", location="args")
    get_parser.add_argument("before_id", type=int, required=False, help="Exclusive descending cursor.", location="args")
    get_parser.add_argument(
        "event_id",
        type=int,
        required=False,
        help="Restrict to one event; the event_id of a moderator alert link.",
        location="args",
    )
    get_parser.add_argument(
        "user_id",
        type=int,
        required=False,
        help="Restrict to one account. It matches the account that paid and the service account that sent the request.",
        location="args",
    )
    get_parser.add_argument(
        "proxied_account",
        type=str,
        required=False,
        help="Restrict to one proxied account.",
        location="args",
    )
    get_parser.add_argument(
        "ipaddr",
        type=str,
        required=False,
        help="Restrict to one IP subject, including events whose address retention removed; an IPv6 address selects its /64.",
        location="args",
    )
    get_parser.add_argument(
        "ip_subject_key",
        type=str,
        required=False,
        help="Restrict to one address pseudonym, the ip_subject_key of an event.",
        location="args",
    )
    get_parser.add_argument("worker_id", type=str, required=False, help="Restrict to one reporting worker.", location="args")
    get_parser.add_argument(
        "reason",
        type=str,
        action="append",
        required=False,
        help="Restrict to events of any of these reasons; repeatable.",
        location="args",
    )
    get_parser.add_argument("since", type=str, required=False, help="Inclusive ISO 8601 lower bound.", location="args")
    get_parser.add_argument("until", type=str, required=False, help="Exclusive ISO 8601 upper bound.", location="args")

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_prompt_moderation_events,
        code=200,
        description="Retained prompt moderation evidence",
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self) -> tuple[dict[str, Any], int, dict[str, str]]:
        """Return a bounded evidence page filtered by subject, time, or ID range."""
        self.args = self.get_parser.parse_args()
        check_for_mod(self.args.apikey, "GET OperationsPromptEvents")
        _assert_page_bounds(self.args.limit, self.args.before_id, MAX_EVIDENCE_PAGE)
        since = _parse_utc_bound(self.args.since, "since")
        until = _parse_utc_bound(self.args.until, "until")
        if since and until and since >= until:
            raise e.BadRequest("since must be earlier than until", rc="InvalidModerationTimeRange")
        if self.args.event_id is not None and self.args.event_id < 1:
            raise e.BadRequest("event_id must be positive", rc="InvalidModerationEventID")
        events = evidence_db.get_prompt_events(
            limit=self.args.limit,
            before_id=self.args.before_id,
            event_id=self.args.event_id,
            user_id=self.args.user_id,
            proxied_account=self.args.proxied_account,
            ip_subject=_parse_ipaddr_filter(self.args.ipaddr),
            ip_subject_key=_assert_ip_subject_key(self.args.ip_subject_key),
            worker_id=self.args.worker_id,
            reasons=_moderation_reasons(self.args.reason),
            since=since,
            until=until,
        )
        # Signing a link is local computation, so a full page costs no object storage round trip.
        for event in events["events"]:
            event["text_url"] = r2.evidence_text_url(event["id"]) if event["text_state"] == EvidenceTextState.STORED else None
        policy = evidence_db.MODERATION_RETENTION_POLICY
        events["retention"] = {
            "text_days": policy.text_days,
            "ipaddr_days": policy.ipaddr_days,
            "ceiling_days": policy.ceiling_days,
        }
        # The page is fully materialized; release the pooled connection before marshalling.
        db.session.remove()
        return events, 200, PRIVATE_HEADERS


class OperationsPromptNotes(Resource):
    """Attach moderator notes to an event without modifying the evidence."""

    decorators = _moderator_limits()

    post_parser = reqparse.RequestParser()
    _add_moderator_credentials(post_parser)
    # Not required here: _assert_note refuses a missing note too, so every invalid note reports InvalidModerationNote.
    post_parser.add_argument(
        "note",
        type=str,
        required=False,
        help=f"Note text, 1 to {MAX_NOTE_CHARACTERS} characters.",
        location="json",
    )

    @api.expect(post_parser, models.input_model_prompt_moderation_note)
    @api.marshal_with(models.response_model_prompt_moderation_note, code=201, description="The stored note")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Moderation Event Not Found", models.response_model_error)
    def post(self, event_id: int) -> tuple[evidence_db.NoteRecord, int, dict[str, str]]:
        """Add a note to an event.

        Args:
            event_id: Evidence identifier returned by the event listing.

        Returns:
            The stored note.

        Raises:
            e.BadRequest: The note is missing, empty, too long, or carries a NUL byte.
            e.ModerationEventNotFound: The event does not exist.
        """
        self.args = self.post_parser.parse_args()
        moderator = check_for_mod(self.args.apikey, "POST OperationsPromptNotes")
        note = self.args.note or ""
        _assert_note(note)
        author_id = moderator.id
        # add_prompt_note owns its own transaction; release this request's first.
        db.session.remove()
        stored = evidence_db.add_prompt_note(event_id=event_id, author_id=author_id, note=note)
        if stored is None:
            raise e.ModerationEventNotFound(event_id)
        return stored, 201, PRIVATE_HEADERS


def _suspicion_ids(values: list[int] | None) -> list[int] | None:
    """Validate repeated suspicion reason codes.

    Raises:
        e.BadRequest: A code is not a known suspicion reason.
    """
    for value in values or []:
        try:
            Suspicions(value)
        except ValueError as err:
            raise e.BadRequest(f"Unknown suspicion_id {value}", rc="InvalidSuspicionID") from err
    return values


class OperationsModeration(Resource):
    """Expose current promotion and paused-worker review queues to moderators."""

    decorators = _moderator_limits()

    get_parser = reqparse.RequestParser()
    _add_moderator_credentials(get_parser)
    get_parser.add_argument(
        "limit",
        default=100,
        type=int,
        required=False,
        help="Maximum rows returned in each review section (1-500).",
        location="args",
    )
    get_parser.add_argument(
        "worker_type",
        choices=list(moderation_db.WORKER_TYPE_IDENTITIES),
        action="append",
        required=False,
        help="Paused workers of these types; repeatable.",
        location="args",
    )
    get_parser.add_argument(
        "suspicion_id",
        type=int,
        action="append",
        required=False,
        help="Paused workers carrying any of these suspicion reasons; repeatable.",
        location="args",
    )
    get_parser.add_argument(
        "online",
        type=inputs.boolean,
        required=False,
        help="Paused workers that checked in within five minutes (true) or not (false).",
        location="args",
    )
    get_parser.add_argument(
        "sort",
        choices=list(moderation_db.PausedWorkerSort),
        default=moderation_db.PausedWorkerSort.LAST_CHECK_IN,
        help="Paused-worker order.",
        location="args",
    )

    @api.expect(get_parser)
    @api.marshal_with(models.response_model_moderation_overview, code=200, description="Moderation operations review")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self) -> tuple[moderation_db.ModerationOverview, int, dict[str, str]]:
        """Return promotion exceptions and paused workers for moderator review."""
        self.args = self.get_parser.parse_args()
        check_for_mod(self.args.apikey, "GET OperationsModeration")
        _assert_page_bounds(self.args.limit, None, MAX_OPERATIONS_PAGE)
        overview = moderation_db.get_moderation_overview(
            limit=self.args.limit,
            worker_types=self.args.worker_type,
            suspicion_ids=_suspicion_ids(self.args.suspicion_id),
            online=self.args.online,
            sort=moderation_db.PausedWorkerSort(self.args.sort),
        )
        # The queues are fully materialized; release the pooled connection before marshalling.
        db.session.remove()
        return overview, 200, PRIVATE_HEADERS


class OperationsWorkerSuspicionEvents(Resource):
    """Expose retained worker suspicion history to moderators."""

    decorators = _moderator_limits()

    get_parser = reqparse.RequestParser()
    _add_moderator_credentials(get_parser)
    get_parser.add_argument("limit", default=100, type=int, required=False, help="Rows per page (1-500).", location="args")
    get_parser.add_argument("before_id", type=int, required=False, help="Exclusive descending cursor.", location="args")
    get_parser.add_argument("worker_id", type=str, required=False, help="Restrict to one worker UUID.", location="args")
    get_parser.add_argument("user_id", type=int, required=False, help="Restrict to one owning account.", location="args")

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_worker_suspicion_events,
        code=200,
        description="Retained worker suspicion history",
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self) -> tuple[moderation_db.WorkerSuspicionEventsPage, int, dict[str, str]]:
        """Return a cursor-paginated page of worker suspicion history, newest first."""
        self.args = self.get_parser.parse_args()
        check_for_mod(self.args.apikey, "GET OperationsWorkerSuspicionEvents")
        _assert_page_bounds(self.args.limit, self.args.before_id, MAX_OPERATIONS_PAGE)
        if self.args.worker_id is not None:
            try:
                uuid.UUID(self.args.worker_id)
            except ValueError as err:
                raise e.BadRequest("worker_id must be a UUID", rc="InvalidWorkerID") from err
        page = moderation_db.get_worker_suspicion_events(
            limit=self.args.limit,
            before_id=self.args.before_id,
            worker_id=self.args.worker_id,
            user_id=self.args.user_id,
        )
        # The page is fully materialized; release the pooled connection before marshalling.
        db.session.remove()
        return page, 200, PRIVATE_HEADERS


_moderator_sharedkey_model = api.model(
    "ModeratorSharedKey",
    {
        "owner_id": fields.Integer(description="User ID of the key owner."),
        "sharedkey": fields.Nested(models.response_model_sharedkey_details, description="The key, with its private policy."),
    },
)
_moderator_sharedkey_status_input = api.model(
    "ModeratorSharedKeyStatusInput",
    {
        "status": fields.String(
            required=True,
            enum=sorted(status.value for status in MODERATOR_SETTABLE_STATUSES),
            description="Set suspended_by_moderator to suspend the key or active to lift any suspension.",
        ),
        "reason": fields.String(
            required=True,
            min_length=1,
            max_length=SharedKeyLimits.MAX_STATUS_REASON_CHARACTERS,
            description="Reason for the status change. The key owner can view it.",
        ),
    },
)
_linked_account_model = api.model(
    "LinkedAccount",
    {
        "user_id": fields.Integer(),
        "username": fields.String(description="The account's unique alias."),
        "first_seen": fields.DateTime(dt_format="iso8601"),
        "last_seen": fields.DateTime(dt_format="iso8601"),
        "flagged": fields.Boolean(),
        "deleted": fields.Boolean(),
        "trusted": fields.Boolean(),
    },
)
_linked_network_model = api.model(
    "LinkedNetwork",
    {
        "subject_key": fields.String(description="Network pseudonym, also recorded as ip_subject_key in prompt evidence."),
        "first_seen": fields.DateTime(dt_format="iso8601"),
        "last_seen": fields.DateTime(dt_format="iso8601"),
        "other_accounts": fields.List(fields.Nested(_linked_account_model)),
    },
)
_account_links_model = api.model(
    "AccountLinks",
    {
        "user_id": fields.Integer(allow_null=True, description="Requested user ID, if supplied."),
        "networks": fields.List(
            fields.Nested(_linked_network_model),
            description="Networks used by the account in the past 30 days. Shared networks appear first.",
        ),
        "accounts": fields.List(
            fields.Nested(_linked_account_model),
            description="Accounts that used the requested network in the past 30 days.",
        ),
    },
)


def _find_sharedkey_or_raise(sharedkey_id: str) -> UserSharedKey:
    sharedkey = database.find_sharedkey(str(sharedkey_id))
    if sharedkey is None:
        raise e.InvalidAPIKey("Shared Key Not Found.", keytype="Shared")
    return sharedkey


def _find_user_or_raise(user_id: int) -> User:
    user = database.find_user_by_id(user_id)
    if user is None:
        raise e.UserNotFound(str(user_id))
    return user


class OperationsSharedKey(Resource):
    """Let moderators inspect, suspend and reactivate any shared key."""

    decorators = _moderator_limits()

    get_parser = reqparse.RequestParser()
    _add_moderator_credentials(get_parser)

    @api.expect(get_parser)
    @api.marshal_with(_moderator_sharedkey_model, code=200, description="The key and its private policy")
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self, sharedkey_id: str = "") -> tuple[dict[str, Any], int, dict[str, str]]:
        """Return a shared key with its private policy.

        Args:
            sharedkey_id: The key's ID.

        Returns:
            The key and its owner.
        """
        self.args = self.get_parser.parse_args()
        check_for_mod(self.args.apikey, "GET OperationsSharedKey")
        return self._payload(_find_sharedkey_or_raise(sharedkey_id))

    patch_parser = reqparse.RequestParser()
    _add_moderator_credentials(patch_parser)
    patch_parser.add_argument("status", type=str, required=True, location="json", help="The new status.")
    patch_parser.add_argument("reason", type=str, required=True, location="json", help="The reason for the change.")

    @api.expect(patch_parser, _moderator_sharedkey_status_input)
    @api.marshal_with(_moderator_sharedkey_model, code=200, description="The key after the change")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def patch(self, sharedkey_id: str = "") -> tuple[dict[str, Any], int, dict[str, str]]:
        """Change the key's status and record the moderator's reason.

        Args:
            sharedkey_id: The key's ID.

        Returns:
            The key and its owner.

        Raises:
            e.BadRequest: The status is not one that a moderator sets, or the reason is empty or too long.
        """
        self.args = self.patch_parser.parse_args()
        moderator = check_for_mod(self.args.apikey, "PATCH OperationsSharedKey")
        sharedkey = _find_sharedkey_or_raise(sharedkey_id)
        if self.args.status not in MODERATOR_SETTABLE_STATUSES:
            raise e.BadRequest("status must be suspended_by_moderator or active.", rc="InvalidSharedKeyPolicy")
        reason = (self.args.reason or "").strip()
        _assert_note(reason, field="reason", maximum=SharedKeyLimits.MAX_STATUS_REASON_CHARACTERS)
        change_sharedkey_status(
            sharedkey,
            SharedKeyStatus(self.args.status),
            actor=SharedKeyActor.MODERATOR,
            actor_user_id=moderator.id,
            reason=reason,
        )
        db.session.commit()
        return self._payload(sharedkey)

    @staticmethod
    def _payload(sharedkey: UserSharedKey) -> tuple[dict[str, Any], int, dict[str, str]]:
        payload = {
            "owner_id": sharedkey.user_id,
            "sharedkey": sharedkey.get_details(include_private_policy=True),
        }
        return payload, 200, PRIVATE_HEADERS


class OperationsAccountLinks(Resource):
    """Let moderators see which accounts share networks."""

    decorators = _moderator_limits()

    get_parser = reqparse.RequestParser()
    _add_moderator_credentials(get_parser)
    get_parser.add_argument("user_id", type=int, required=False, location="args", help="List this account's networks.")
    get_parser.add_argument(
        "ip_subject_key",
        type=str,
        required=False,
        location="args",
        help="List the accounts seen on this network pseudonym, as shown on prompt evidence.",
    )

    @api.expect(get_parser)
    @api.marshal_with(_account_links_model, code=200, description="Linked accounts")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "User Not Found", models.response_model_error)
    def get(self) -> tuple[dict[str, Any], int, dict[str, str]]:
        """Return an account's networks with the other accounts on each, or the accounts on one network.

        Returns:
            The listing. Exactly one of user_id and ip_subject_key must be given.

        Raises:
            e.BadRequest: Neither or both filters were given, or the pseudonym is malformed.
        """
        self.args = self.get_parser.parse_args()
        check_for_mod(self.args.apikey, "GET OperationsAccountLinks")
        subject_key = _assert_ip_subject_key(self.args.ip_subject_key)
        has_user_filter = self.args.user_id is not None
        has_subject_filter = subject_key is not None
        if has_user_filter == has_subject_filter:
            raise e.BadRequest("Specify exactly one filter, user_id or ip_subject_key.", rc="InvalidAccountLinkFilter")
        if has_user_filter:
            _find_user_or_raise(self.args.user_id)
            networks = [asdict(network) for network in list_account_links(self.args.user_id)]
            return {"user_id": self.args.user_id, "networks": networks, "accounts": []}, 200, PRIVATE_HEADERS
        accounts = [asdict(account) for account in list_subject_accounts(subject_key)]
        return {"user_id": None, "networks": [], "accounts": accounts}, 200, PRIVATE_HEADERS


_restriction_input_model = api.model(
    "ProxiedAccountRestrictionInput",
    {
        "service_user_id": fields.Integer(
            required=True,
            description="Service account that sends the user's requests. To restrict the user of an event, send the event's "
            "service_user_id, or its user_id when service_user_id is null.",
        ),
        "proxied_account": fields.String(
            required=True,
            min_length=1,
            max_length=MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS,
            description="The service's ID for the user, matched exactly.",
        ),
        "level": fields.String(
            required=True,
            enum=[level.value for level in RestrictionLevel],
            description="flagged: the user's image prompts are always filtered and the requests get the lowest priority. "
            "blocked: the requests are refused. The user's evidence is kept at both levels. none: the restriction is lifted "
            "and the user's timeout ends.",
        ),
        "reason": fields.String(
            required=True,
            min_length=1,
            max_length=MAX_RESTRICTION_REASON_CHARACTERS,
            description="The reason for the decision. Only moderators can view it.",
        ),
    },
)
_restriction_model = api.model(
    "ProxiedAccountRestriction",
    {
        "id": fields.Integer(description="Decision identifier, also the pagination cursor."),
        "service_user_id": fields.Integer(),
        "proxied_account": fields.String(description="Null once retention cleared it from an old decision."),
        "level": fields.String(enum=[level.value for level in RestrictionLevel]),
        "reason": fields.String(),
        "moderator_id": fields.Integer(description="Moderator who made the decision."),
        "created": UTCDateTime(description="UTC time of the decision."),
        "recent_refusals": fields.Integer(
            description="Refused requests of a blocked user, counted for a day from the first one. A value above 0 means that "
            "the service still sends them.",
        ),
    },
)


def _restriction_payloads(decisions: list[ProxiedAccountRestriction]) -> list[dict[str, Any]]:
    refusals = CounterMeasures.read_counts([blocked_refusals_key(decision.id) for decision in decisions])
    column_names = [name for name in _restriction_model if name != "recent_refusals"]
    return [
        {**{name: getattr(decision, name) for name in column_names}, "recent_refusals": recent_refusals}
        for decision, recent_refusals in zip(decisions, refusals, strict=True)
    ]


class OperationsProxiedAccounts(Resource):
    """Let moderators restrict single users of a service."""

    decorators = _moderator_limits()

    get_parser = reqparse.RequestParser()
    _add_moderator_credentials(get_parser)
    get_parser.add_argument("limit", default=50, type=int, required=False, help="Decisions per page (1-500).", location="args")
    get_parser.add_argument("before_id", type=int, required=False, help="Exclusive descending cursor.", location="args")
    get_parser.add_argument("service_user_id", type=int, required=False, help="Only users of this service account.", location="args")
    get_parser.add_argument("proxied_account", type=str, required=False, help="Only this user of service_user_id.", location="args")
    get_parser.add_argument(
        "history",
        type=inputs.boolean,
        default=False,
        required=False,
        help="Also return superseded decisions and decisions that lifted a restriction.",
        location="args",
    )

    @api.expect(get_parser)
    @api.marshal_list_with(_restriction_model, code=200, description="Decisions, newest first")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self) -> tuple[list[dict[str, Any]], int, dict[str, str]]:
        """Return moderator decisions about users of services, newest first."""
        self.args = self.get_parser.parse_args()
        check_for_mod(self.args.apikey, "GET OperationsProxiedAccounts")
        _assert_page_bounds(self.args.limit, self.args.before_id, MAX_OPERATIONS_PAGE)
        decisions = proxied_accounts.list_restrictions(
            limit=self.args.limit,
            before_id=self.args.before_id,
            service_user_id=self.args.service_user_id,
            proxied_account=self.args.proxied_account,
            history=self.args.history,
        )
        return _restriction_payloads(decisions), 200, PRIVATE_HEADERS

    put_parser = reqparse.RequestParser()
    _add_moderator_credentials(put_parser)

    @api.expect(put_parser, _restriction_input_model, validate=True)
    @api.marshal_with(_restriction_model, code=200, description="The recorded decision")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Account Not Found", models.response_model_error)
    def put(self) -> tuple[dict[str, Any], int, dict[str, str]]:
        """Flag, block or clear one user of a service. Every decision is kept, and the newest applies."""
        moderator = check_for_mod(self.put_parser.parse_args().apikey, "PUT OperationsProxiedAccounts")
        service_user_id, proxied_account = api.payload["service_user_id"], api.payload["proxied_account"]
        level = RestrictionLevel(api.payload["level"])
        _assert_note(api.payload["reason"], field="reason", maximum=MAX_RESTRICTION_REASON_CHARACTERS)
        check_proxied_account(proxied_account)
        _find_user_or_raise(service_user_id)
        decision = proxied_accounts.restrict_proxied_account(
            service_user_id=service_user_id,
            proxied_account=proxied_account,
            level=level,
            reason=api.payload["reason"],
            moderator_id=moderator.id,
        )
        if level is RestrictionLevel.NONE:
            CounterMeasures.delete_timeout(proxied_account_timeout_key(service_user_id, proxied_account))
        return _restriction_payloads([decision])[0], 200, PRIVATE_HEADERS
