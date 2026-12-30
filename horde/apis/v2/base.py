# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import os
import random
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import logfire
import redis
import regex as re
from flask import Response, render_template, request
from flask_restx import Namespace, Resource, inputs, marshal_with, reqparse
from flask_restx.reqparse import ParseResult
from markdownify import markdownify
from opentelemetry import trace
from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.orm.exc import StaleDataError

import horde.apis.limiter_api as lim
import horde.classes.base.stats as stats
from horde import exceptions as e
from horde import metrics, r2
from horde.access_control import (
    SHAREDKEY_LOOKUP_CLEARED_ROLES,
    CredentialType,
    RequestPrincipal,
    SharedKeyLimits,
    SharedKeyPolicyInput,
    SharedKeyRefusal,
    SharedKeyStatus,
    check_owner_policy,
    check_sharedkey_access,
    default_sharedkey_roles,
    parse_policy_input,
    record_sharedkey_refusal,
    refuse_sharedkey_request,
    resolve_sharedkey_workers,
)
from horde.account_links import (
    AccountLinkPolicy,
    assess_linked_transfer,
    record_account_link,
    report_linked_transfer,
)
from horde.apis.generation_parameters import GenerationParameters
from horde.apis.models.v2 import Models, Parsers
from horde.apis.request_utils import get_current_passkey_owner, get_remoteaddr
from horde.argparser import args
from horde.classes.base import settings
from horde.classes.base.custom_sponsors import CustomSponsor, get_custom_sponsors
from horde.classes.base.detection import Filter
from horde.classes.base.kudos import StyleReward
from horde.classes.base.news import News
from horde.classes.base.style import Style, StyleCollection
from horde.classes.base.style_application import (
    merge_client_parameters,
    resolve_style_models,
    resolve_template_field_values,
    template_fields_fit,
)
from horde.classes.base.style_contract import (
    StyleContractVocabulary,
    load_parameter_policy,
    load_template_fields,
)
from horde.classes.base.team import Team, find_team_by_id, find_team_by_name, get_all_teams
from horde.classes.base.user import User, UserSharedKey, get_apikey_lookup_cache_name
from horde.classes.base.waiting_prompt import (
    MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS,
    WaitingPrompt,
    read_active_upfront_hold_ids,
    upfront_hold_id,
)
from horde.classes.base.worker import (
    MAX_WORKER_NAME_CHARACTERS,
    EligibilitySkipReason,
    StoredWorkerDeclaration,
    Worker,
    WorkerMessage,
    WorkerTemplate,
)
from horde.consts import HORDE_VERSION, PEER_INSTANCE_CONTRACT_VERSION
from horde.countermeasures import REJECTION_WINDOW, CounterMeasures
from horde.database import functions as database
from horde.database import prompt_moderation
from horde.database import text_functions as text_database
from horde.database.kudos_retention import AccountingRetentionDisclosure
from horde.database.prompt_moderation import PromptEvidence, PromptModerationReason, record_prompt_evidence
from horde.database.proxied_accounts import find_restriction
from horde.database.sharedkeys import apply_policy_update, count_sharedkey_waiting, report_sharedkey_filtered_prompt
from horde.detection import prompt_checker
from horde.discord import describe_moderation_event, send_problem_user_notification
from horde.end_user import EndUser
from horde.enums import KudosEntryType
from horde.flask import cache, db
from horde.horde_redis import horde_redis as hr
from horde.image import ensure_source_image_uploaded
from horde.limiter import limiter
from horde.logger import logger
from horde.metrics import (
    generate_activate_wp_duration,
    generate_duration,
    generate_initiate_wp_duration,
    generate_validate_duration,
    generate_validate_find_user_duration,
    generate_validate_prompt_filter_duration,
    generate_validate_wp_count_duration,
    moderation_countermeasures,
    pop_candidates,
    pop_check_in_duration,
    pop_claim_misses,
    pop_duration,
    pop_eval_duration,
    pop_pre_eval_duration,
    pop_returned_jobs,
    pop_skipped,
    pop_start_gen_duration,
    pop_validate_duration,
    submit_duration,
    submit_find_user_duration,
    submit_get_progen_duration,
    submit_kudos,
    submit_outcomes,
    submit_set_gen_duration,
    waitress_metrics,
)
from horde.r2 import upload_prompt
from horde.supporters import get_supporter_credits
from horde.suspicions import Suspicions
from horde.telemetry import pyroscope_tag
from horde.utils import hash_api_key, hash_dictionary, is_profane, sanitize_string
from horde.vars import horde_contact_email, horde_repository, horde_title, horde_url
from horde.worker_pages import (
    DEFAULT_WORKER_LIST_SORT,
    InvalidWorkerCursorError,
    WorkerListSort,
    WorkerPageCursor,
    WorkerPageFilters,
    WorkerPageLimits,
    page_is_missing_too_many_rows,
)
from horde.worker_rows import WorkerListView, mark_worker_rows_dirty, read_active_worker_ids, read_worker_rows

# Not used yet
authorizations = {"apikey": {"type": "apiKey", "in": "header", "name": "apikey"}}

api = Namespace("v2", "API Version 2")

models = Models(api)
parsers = Parsers()

STYLE_OWNER_REWARD = 2
"""Kudos a request under someone else's style pays on top of its quote, and its style's author receives."""

UNDECLARED_STYLE_DECLARATION = "undeclared"
"""The policy label for a style that declares no ``parameter_policy``, in logs and metric attributes."""


def assert_submitting_key(apikey: str, wp: WaitingPrompt) -> None:
    """Refuse to expose a stored request unless ``apikey`` is the key that submitted it.

    The request ID alone is deliberately enough for the status endpoints, so the key check is what keeps
    the submitted prompt and parameters private. A shared key only reads the requests it submitted itself.
    A user key reads the requests submitted with it directly and those submitted through the user's own
    shared keys, which are charged to that user. The anonymous key is public and identifies nobody, so it
    is refused outright.

    Args:
        apikey: Submitted personal or shared API key.
        wp: Request whose original submission is being requested.

    Raises:
        e.InvalidAPIKey: The key does not identify a user.
        e.AnonForbidden: The key is the public anonymous key.
        e.NotRequestOwner: The key is not authorized for this request.
    """
    sharedkey = database.find_sharedkey(apikey)
    if sharedkey:
        if str(wp.sharedkey_id) != str(sharedkey.id):
            raise e.NotRequestOwner(wp.id)
        return
    user = database.find_user_by_api_key(apikey)
    if not user:
        raise e.InvalidAPIKey("request parameters")
    if user.is_anon():
        raise e.AnonForbidden()
    if user.id != wp.user_id:
        raise e.NotRequestOwner(wp.id)


handle_bad_request = api.errorhandler(e.BadRequest)(e.handle_bad_requests)
handle_forbidden = api.errorhandler(e.Forbidden)(e.handle_bad_requests)
handle_missing_prompts = api.errorhandler(e.MissingPrompt)(e.handle_bad_requests)
handle_corrupt_prompt = api.errorhandler(e.CorruptPrompt)(e.handle_bad_requests)
handle_kudos_validation_error = api.errorhandler(e.KudosValidationError)(e.handle_bad_requests)
handle_invalid_size = api.errorhandler(e.InvalidSize)(e.handle_bad_requests)
handle_invalid_prompt_size = api.errorhandler(e.InvalidPromptSize)(e.handle_bad_requests)
handle_too_many_steps = api.errorhandler(e.TooManySteps)(e.handle_bad_requests)
handle_profanity = api.errorhandler(e.Profanity)(e.handle_bad_requests)
handle_too_long = api.errorhandler(e.TooLong)(e.handle_bad_requests)
handle_name_conflict = api.errorhandler(e.NameAlreadyExists)(e.handle_bad_requests)
handle_polymorphic_name_conflict = api.errorhandler(e.PolymorphicNameConflict)(e.handle_bad_requests)
handle_invalid_api = api.errorhandler(e.InvalidAPIKey)(e.handle_bad_requests)
handle_image_validation_failed = api.errorhandler(e.ImageValidationFailed)(e.handle_bad_requests)
handle_source_mask_unnecessary = api.errorhandler(e.SourceMaskUnnecessary)(e.handle_bad_requests)
handle_unsupported_sampler = api.errorhandler(e.UnsupportedSampler)(e.handle_bad_requests)
handle_unsupported_model = api.errorhandler(e.UnsupportedModel)(e.handle_bad_requests)
handle_invalid_aesthetic_attempt = api.errorhandler(e.InvalidAestheticAttempt)(e.handle_bad_requests)
handle_procgen_not_found = api.errorhandler(e.ProcGenNotFound)(e.handle_bad_requests)
handle_wrong_credentials = api.errorhandler(e.WrongCredentials)(e.handle_bad_requests)
handle_not_admin = api.errorhandler(e.NotAdmin)(e.handle_bad_requests)
handle_not_mod = api.errorhandler(e.NotModerator)(e.handle_bad_requests)
handle_not_owner = api.errorhandler(e.NotOwner)(e.handle_bad_requests)
handle_not_request_owner = api.errorhandler(e.NotRequestOwner)(e.handle_bad_requests)
handle_not_privileged = api.errorhandler(e.NotPrivileged)(e.handle_bad_requests)
handle_anon_forbidden = api.errorhandler(e.AnonForbidden)(e.handle_bad_requests)
handle_not_trusted = api.errorhandler(e.NotTrusted)(e.handle_bad_requests)
handle_worker_maintenance = api.errorhandler(e.WorkerMaintenance)(e.handle_bad_requests)
handle_too_many_same_ips = api.errorhandler(e.TooManySameIPs)(e.handle_bad_requests)
handle_worker_invite_only = api.errorhandler(e.WorkerInviteOnly)(e.handle_bad_requests)
handle_unsafe_ip = api.errorhandler(e.UnsafeIP)(e.handle_bad_requests)
handle_timeout_ip = api.errorhandler(e.TimeoutIP)(e.handle_bad_requests)
handle_too_many_new_ips = api.errorhandler(e.TooManyNewIPs)(e.handle_bad_requests)
handle_kudos_upfront = api.errorhandler(e.KudosUpfront)(e.handle_bad_requests)
handle_no_eligible_worker = api.errorhandler(e.NoEligibleWorker)(e.handle_bad_requests)
handle_invalid_procgen = api.errorhandler(e.InvalidJobID)(e.handle_bad_requests)
handle_request_not_found = api.errorhandler(e.RequestNotFound)(e.handle_bad_requests)
handle_worker_not_found = api.errorhandler(e.WorkerNotFound)(e.handle_bad_requests)
handle_team_not_found = api.errorhandler(e.TeamNotFound)(e.handle_bad_requests)
handle_thing_not_found = api.errorhandler(e.ThingNotFound)(e.handle_bad_requests)
handle_moderation_event_not_found = api.errorhandler(e.ModerationEventNotFound)(e.handle_bad_requests)
handle_unknown_chat_model = api.errorhandler(e.UnknownChatModel)(e.handle_bad_requests)
handle_chat_kudos_cap_exceeded = api.errorhandler(e.ChatKudosCapExceeded)(e.handle_bad_requests)
handle_request_too_large = api.errorhandler(e.RequestTooLarge)(e.handle_bad_requests)
handle_user_not_found = api.errorhandler(e.UserNotFound)(e.handle_bad_requests)
handle_duplicate_gen = api.errorhandler(e.DuplicateGen)(e.handle_bad_requests)
handle_aborted_gen = api.errorhandler(e.AbortedGen)(e.handle_bad_requests)
handle_request_expired = api.errorhandler(e.RequestExpired)(e.handle_bad_requests)
handle_too_many_prompts = api.errorhandler(e.TooManyPrompts)(e.handle_bad_requests)
handle_no_valid_workers = api.errorhandler(e.NoValidWorkers)(e.handle_bad_requests)
handle_no_valid_actions = api.errorhandler(e.NoValidActions)(e.handle_bad_requests)
handle_maintenance_mode = api.errorhandler(e.MaintenanceMode)(e.handle_bad_requests)
handle_service_unavailable = api.errorhandler(e.ServiceUnavailable)(e.handle_bad_requests)
handle_worker_list_unavailable = api.errorhandler(e.WorkerListUnavailable)(e.handle_worker_list_unavailable)
handle_not_found = api.errorhandler(e.NotFound)(e.handle_bad_requests)
locked = api.errorhandler(e.Locked)(e.handle_bad_requests)


def handle_value_error(error):
    """Reactively translate the bare ``ValueError`` psycopg2 raises for a NUL
    (0x00) byte in a flushed string into a clean 400, rolling back the poisoned
    session first. Any other ``ValueError`` keeps flask-restx's default 500 (a
    JSON ``{"message": "Internal Server Error"}``) so unrelated failures are
    unchanged. See ``horde.exceptions.is_nul_byte_value_error`` for why this is
    detected here rather than scanned up front."""
    if e.is_nul_byte_value_error(error):
        db.session.rollback()
        location = e.find_nul_byte_location(request.get_json(silent=True))
        logger.warning(f"NulByteInPayload: rejected payload carrying a NUL byte (at {location})")
        return e.nul_byte_error_response()
    logger.exception("Unhandled ValueError during API request")
    return {"message": "Internal Server Error"}, 500


handle_nul_byte_payload = api.errorhandler(ValueError)(handle_value_error)


def check_for_mod(api_key, operation, whitelisted_users=None):
    mod = database.find_user_by_api_key(api_key)
    if not mod:
        raise e.InvalidAPIKey("User action: " + operation)
    if not mod.moderator and not args.insecure:
        if whitelisted_users and mod.get_unique_alias() in whitelisted_users:
            return mod
        raise e.NotModerator(mod.get_unique_alias(), operation)
    return mod


def is_admin(user: User) -> bool:
    """Return True when the user is listed in the `ADMINS` environment variable.

    `ADMINS` is a JSON list of `name#id` aliases. An unset variable or empty list denies access to everyone,
    even in insecure mode.

    Args:
        user: The user to check.
    """
    listed_admins = os.getenv("ADMINS")
    if not listed_admins:
        return False
    return user.get_unique_alias() in json.loads(listed_admins)


def check_for_admin(*, api_key: str, operation: str) -> User:
    """Return the admin account associated with the API key.

    Insecure mode does not bypass this check, unlike `check_for_mod`.

    Args:
        api_key: The key sent with the request.
        operation: The method and resource, for the log.

    Returns:
        The admin.

    Raises:
        e.InvalidAPIKey: The key does not belong to a user.
        e.NotAdmin: The user is not an admin.
    """
    admin = database.find_user_by_api_key(api_key)
    if not admin:
        raise e.InvalidAPIKey("Admin action: " + operation)
    if not is_admin(admin):
        raise e.NotAdmin(admin.get_unique_alias(), operation)
    return admin


# I have to put it outside the class as I can't figure out how to extend the argparser
# and also pass it to the @api.expect decorator inside the class
def _check_policy_workers_exist(policy: SharedKeyPolicyInput) -> None:
    """Refuse a shared key policy whose worker allowlist lists a worker that does not exist.

    Args:
        policy: The policy fields sent by the owner.

    Raises:
        e.WorkerNotFound: A listed worker does not exist.
    """
    if not policy.allowed_workers:
        return
    missing_worker_ids = database.workers_exist(policy.allowed_workers)
    for worker_id in policy.allowed_workers:
        if worker_id in missing_worker_ids:
            raise e.WorkerNotFound(worker_id)


def _is_storable_text(value: str) -> bool:
    """Return whether ``value`` can be encoded as UTF-8; JSON may carry unpaired surrogates the database rejects."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def check_proxied_account(proxied_account: str) -> None:
    """Refuse a ``proxied_account`` that cannot be stored.

    Raises:
        e.BadRequest: The value is longer than its column or cannot be encoded.
    """
    if len(proxied_account) > MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS:
        raise e.BadRequest(
            f"proxied_account can have at most {MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS} characters.",
            rc="TooLongProxiedAccount",
        )
    if not _is_storable_text(proxied_account):
        raise e.BadRequest(
            "proxied_account contains characters that cannot be encoded (unpaired UTF-16 surrogates).",
            rc="InvalidProxiedAccountEncoding",
        )


def commit_request_cancellation(wp) -> bool:
    """Commit a request's cancellation; return False when the request vanished meanwhile.

    A client can cancel at the same instant the request completes or expires and its row is
    removed. The ORM then reports the pending UPDATE matched no row. That is not an error for
    the caller: the request is gone either way, and the status computed before the commit is
    still the right answer.
    """
    request_id = wp.id
    try:
        db.session.commit()
    except StaleDataError:
        db.session.rollback()
        logger.info(f"Request with ID {request_id} was removed while being cancelled; treating it as already finished.")
        return False
    return True


class GenerateTemplate(Resource):
    args: ParseResult
    generation_parameters: GenerationParameters
    gentype = "template"
    is_chat_request: bool = False
    """Whether the request arrived through the chat endpoint, which metrics record apart from native requests of the
    same gentype."""
    submitted_prompt: str | None = None
    proxied_request = False
    service_user_id: int | None = None
    """The service account that sent ``proxied_account``, when another account pays through a style's shared key."""
    style_chose_models: bool = False
    """True when a style supplied the request's models, False when the request did or no style is used."""

    def post(self):
        t0 = time.monotonic()
        with (
            pyroscope_tag(endpoint="generate", gentype=self.gentype),
            logfire.span(
                "horde.generate",
                gentype=self.gentype,
                dry_run=getattr(self.args, "dry_run", False),
            ),
        ):
            try:
                self._post_inner()
            finally:
                generate_duration.record(time.monotonic() - t0, self.get_generate_metric_attributes())

    def get_generate_metric_attributes(self):
        """Return the attributes recorded on the end-to-end generate duration.

        Subclasses extend this with gentype-specific dimensions. Any addition must stay
        low-cardinality: the returned values become metric series labels.
        """
        return {"horde.gentype": self.gentype}

    def _post_inner(self):
        # Capture once, before subclass validate() applies styles or moderation.
        self.submitted_prompt = self.args.prompt
        # Cache keys and style ceilings must see the same integer values as the worker.
        self.params = self.generation_parameters.normalize(self.args.params or {})
        self.warnings = set()
        self.style_kudos = False
        self.style_parameter_policy = None
        self.style_chose_models = False
        # validate() sets these again once the style has been applied. A dry run answered from the
        # kudos cache never reaches it, and reports the request as it arrived.
        self.prompt = self.args.prompt
        self.existing_style = None
        self.style_collection = None
        self.resolved_template_fields = None
        self.literal_template_fields = 0
        self.models = []
        if self.args.models:
            self.models = self.args.models.copy()
        self.style_chose_models = False
        self.sharedkey_supplied_models = False
        params_hash = self.get_hashed_params_dict()
        cached_payload_kudos_calc = hr.horde_r_get(f"payload_kudos_{params_hash}")
        if self.args.dry_run and self.answer_dry_run_from_cache(cached_payload_kudos_calc):
            return
        self.workers = []
        if self.args.workers:
            self.workers = self.args.workers
        self.worker_blacklist = bool(self.args.worker_blacklist)
        self.user = None
        self.apikey = None
        self.sharedkey = None
        self.user_ip = get_remoteaddr()
        if request.remote_addr != self.user_ip:
            self.proxied_request = True
        # For now this is checked on validate()
        self.safe_ip = True
        with logfire.span("horde.generate.validate", gentype=self.gentype):
            tv = time.monotonic()
            try:
                self.validate()
            except e.Forbidden as refusal:
                # Counted here, where the refusal reaches the client. When a style's key refuses a request, the
                # caller's key pays and the request goes on, so that refusal is not counted.
                record_sharedkey_refusal(refusal)
                raise
            finally:
                generate_validate_duration.record(time.monotonic() - tv, {"horde.gentype": self.gentype})
        self._record_generation_link()
        self.downgrade_wp_priority = False
        self.wp = None
        try:
            with logfire.span("horde.generate.initiate_wp", gentype=self.gentype):
                ti = time.monotonic()
                try:
                    self.initiate_waiting_prompt()
                finally:
                    generate_initiate_wp_duration.record(time.monotonic() - ti, {"horde.gentype": self.gentype})
            logfire.info(
                "horde.generate.initiated",
                wp_id=str(self.wp.id),
                models=self.models,
                n=getattr(self.wp, "n", None),
            )
            if self.args.dry_run:
                self.kudos = self.extrapolate_dry_run_kudos()
                self.wp.delete()
                return
            with logfire.span("horde.generate.activate_wp", wp_id=str(self.wp.id)):
                ta = time.monotonic()
                try:
                    self.activate_waiting_prompt()
                finally:
                    generate_activate_wp_duration.record(time.monotonic() - ta, {"horde.gentype": self.gentype})
        except Exception:
            try:
                self.delete_unactivated_waiting_prompt()
            except Exception:
                # The client receives the admission's failure. A row that could not be deleted here is removed by the
                # stale-request cleanup after it expires.
                logger.exception("Could not delete the waiting prompt of a failed admission.")
            raise
        self.report_linked_style_surcharge()
        # We use the wp.kudos to avoid calling the model twice.
        self.kudos = self.wp.kudos

    def delete_unactivated_waiting_prompt(self) -> None:
        """Delete this request's waiting prompt when its admission failed before activating it.

        ``initiate_waiting_prompt`` commits the inactive row before the uploads, the kudos checks and activation. A
        row left behind by a failed admission would keep its upfront kudos hold and stay in the table until it
        expired. A row already deleted by its refusal is skipped, and an activated row is kept.
        """
        if self.wp is None or self.wp.id is None:
            return
        waiting_prompt_id = self.wp.id
        # The failure may have left the session's transaction unusable, and the admission does not have uncommitted
        # work to keep, so the cleanup starts from a fresh transaction.
        db.session.rollback()
        unactivated_waiting_prompt = (
            db.session.query(WaitingPrompt).filter(WaitingPrompt.id == waiting_prompt_id, WaitingPrompt.active.is_(False)).first()
        )
        if unactivated_waiting_prompt is not None:
            unactivated_waiting_prompt.delete()

    def dry_run_quote_unknown(self) -> metrics.DryRunQuoteUnknown:
        """Return why the quote cache key of this dry run is not known at the cache lookup.

        A style or template fields change the resolved request after the lookup, so the quote is computed for params
        other than the ones the key was built from.

        Returns:
            The first reason found, or ``NONE`` when the params as sent are the params the quote is computed from.

        Subclass Integration:
            Override to add the reasons of a request type, returning the base reason first.
        """
        if self.args.get("style") is not None or self.get_supplied_template_fields():
            return metrics.DryRunQuoteUnknown.STYLE
        return metrics.DryRunQuoteUnknown.NONE

    def dry_run_admission_dependent(self) -> metrics.DryRunAdmissionDependent:
        """Return why this dry run's answer can depend on more than its quote.

        Returns:
            The first reason found, or ``NONE`` when admission depends only on what the quote covers.

        Subclass Integration:
            Override to add the reasons of a request type, returning the base reason first.
        """
        return metrics.DryRunAdmissionDependent.NONE

    def answer_dry_run_from_cache(self, cached_quote: str | bytes | None) -> bool:
        """Set this dry run's quote from the cache when the cached quote is the whole answer, and count the lookup.

        Both reasons are evaluated for every lookup, so the counter records each one whether or not the other applies.

        Args:
            cached_quote: The quote cached under this request's params hash, or None when none is cached.

        Returns:
            Whether the cached quote answered the dry run. When False, the quote is computed on the full path.
        """
        quote_unknown = self.dry_run_quote_unknown()
        admission_dependent = self.dry_run_admission_dependent()
        cache_is_usable = quote_unknown is metrics.DryRunQuoteUnknown.NONE and admission_dependent is metrics.DryRunAdmissionDependent.NONE
        if not cache_is_usable:
            outcome = metrics.DryRunCacheOutcome.BYPASSED
        elif not cached_quote:
            outcome = metrics.DryRunCacheOutcome.MISS
        else:
            outcome = metrics.DryRunCacheOutcome.HIT
        metrics.dry_run_cache_lookups.add(
            1,
            {
                "horde.gentype": self.gentype,
                "horde.chat": self.is_chat_request,
                "horde.outcome": outcome.value,
                "horde.quote_unknown": quote_unknown.value,
                "horde.admission_dependent": admission_dependent.value,
            },
        )
        if outcome is not metrics.DryRunCacheOutcome.HIT:
            return False
        self.kudos = float(cached_quote)
        self.check_kudos_cap(self.kudos)
        return True

    def check_kudos_cap(self, kudos: float) -> None:
        """Raise when ``kudos`` exceeds a cap set by the client on the request's kudos estimate.

        A request type without a client cap does not raise.

        Args:
            kudos: The request's quote.

        Subclass Integration:
            Override where a request type accepts a client cap on its kudos estimate.
        """

    def get_resolved_request(self):
        """Return the request as the horde resolved it, for the dry run response.

        Extend this where a gentype resolves something the other does not.

        Returns:
            dict: The prompt after templating, the params, the models, and the style that was applied.
        """
        resolved_style = None
        if self.existing_style is not None:
            resolved_style = {"id": str(self.existing_style.id), "name": self.existing_style.name}
        return {
            "prompt": self.prompt,
            "params": self.params,
            "models": self.models,
            "style": resolved_style,
        }

    # Extend if extra payload information needs to be sent
    def extrapolate_dry_run_kudos(self):
        kudos = self.quote_kudos()
        # The cache key does not include the shared key. A quote for the shared key's models is not stored, because
        # it would be returned for other requests without models.
        if not self.sharedkey_supplied_models:
            params_hash = self.get_hashed_params_dict()
            hr.horde_r_setex(f"payload_kudos_{params_hash}", timedelta(days=2), kudos)
        return kudos

    def quote_kudos(self) -> float:
        """Return the request's kudos quote, the cost a dry run returns, computed from its waiting prompt.

        Returns:
            float: The worker estimate with its burn for every generation, plus the horde tax activation charges.
        """
        return self.wp.extrapolate_dry_run_kudos(
            extra_source_images_count=self.get_extra_source_images_count(),
            kudos_adjustment=STYLE_OWNER_REWARD if self.style_kudos is True else 0,
        )

    def get_extra_source_images_count(self):
        if not self.args.extra_source_images:
            return 0
        return len(self.args.extra_source_images)

    # Override if extra payload information needs to be sent
    def get_hashed_params_dict(self):
        """We create a simulacra dictionary of the WP payload to cache in redis with the expected kudos cache
        This avoids us having to create a WP object just to get the parameters dict.
        This is needed because some parameters are injected into the dict for the model, during runtime.
        So we need the logic of each GenerateTemplate class to be able to override this class to adjust the params dict accordingly.
        """
        gen_payload = self.params.copy()
        gen_payload["models"] = self.models
        # The quote includes the per-extra-source-image tax, so payloads which differ only
        # in how many they carry must not share a cached kudos calculation.
        gen_payload["extra_source_images"] = self.get_extra_source_images_count()
        # The style surcharge is in the quote too, and whether a style applied is not visible in
        # the params themselves. The hash runs both at the pre-validate cache lookup and at the
        # post-validate store, so it reads the request arg; style_kudos is still False at lookup
        # time.
        gen_payload["styled"] = self.args.style is not None
        params_hash = hash_dictionary(gen_payload)
        return params_hash

    # We split this into its own function, so that it may be overriden and extended
    def validate(self):
        if settings.mode_maintenance():
            raise e.MaintenanceMode("Generate")
        if self.args.webhook and not self.args.webhook.startswith("https://"):
            raise e.BadRequest("webhooks need to point to an https endpoint.")
        if self.get_supplied_template_fields() and self.args.get("style") is None:
            raise e.BadRequest(
                "'template_fields' can only be used together with a style, since a style declares them.",
                rc="TemplateFieldsRequireStyle",
            )
        find_user_t0 = time.monotonic()
        # If this is set, it means we've already found an active shared key through an applied style.
        self.sharedkey_via_style = self.sharedkey is not None
        if self.sharedkey_via_style and not self._style_sharedkey_admits_request():
            # When the style's key does not allow the request, the request runs on the caller's key.
            self.sharedkey = None
            self.sharedkey_via_style = False
        if self.sharedkey:
            self.user = self.sharedkey.user
            logger.debug(f"Using style-specified shared key {self.sharedkey.id} from user #{self.user.id}")
        elif self.apikey:
            self.sharedkey = database.find_sharedkey(self.apikey)
            if self.sharedkey:
                is_valid, error_msg, rc = self.sharedkey.is_valid()
                if not is_valid:
                    if rc == "SharedKeyEmpty" and self.args.allow_downgrade:
                        self.apikey = "0000000000"
                        self.downgrade_wp_priority = True
                        self.user = database.find_user_by_api_key(self.apikey)
                    else:
                        raise e.Forbidden(message=error_msg, rc=rc)
                else:
                    self.user = self.sharedkey.user
                if not self.sharedkey.is_adhoc():
                    raise e.Forbidden(
                        message="This shared key cannot be used as it has been assigned to specific styles only",
                        rc="SharedKeyAssignedStyles",
                    )
                if self.sharedkey.user_id == self.user.id:
                    self._check_sharedkey_access(via_style=False)
            if not self.user:
                self.user = database.find_user_by_api_key(self.apikey)
        # logger.warning(datetime.utcnow())
        # Recorded before the rejection so requests with an unusable key are attributed too.
        generate_validate_find_user_duration.record(time.monotonic() - find_user_t0, {"horde.gentype": self.gentype})
        if not self.user:
            raise e.InvalidAPIKey("generation")
        acting_sharedkey = self._get_acting_sharedkey()
        self.principal = RequestPrincipal(user=self.user, sharedkey=acting_sharedkey)
        self.sender, self.sender_principal, sender_sharedkey = self._find_sender()
        # Reading a role runs a query, so an account that both sends and pays is listed once.
        restricting_accounts = [self.user] if self.sender.id == self.user.id else [self.user, self.sender]
        proxied_account = self.args["proxied_account"]
        if proxied_account:
            if not self.sender_principal.service:
                raise e.BadRequest(message="Only service accounts can provide a proxied_account value.", rc="OnlyServiceAccountProxy")
            check_proxied_account(proxied_account)
            if self.sender.id != self.user.id:
                self.service_user_id = self.sender.id
        # The service is the sender when the request has a proxied_account. Otherwise it is the owner of the passkey used to
        # forward the address.
        service_account_id = None
        if proxied_account:
            service_account_id = self.sender.id
        elif self.proxied_request:
            service_account_id = get_current_passkey_owner()
        self.end_user = EndUser(
            address=self.user_ip,
            forwarded=self.proxied_request,
            service_account_id=service_account_id,
            proxied_account=proxied_account or None,
            sharedkey_owner_id=sender_sharedkey.user_id if sender_sharedkey is not None else None,
            restriction=find_restriction(self.sender.id, proxied_account) if proxied_account else None,
        )
        if any(account.deleted for account in restricting_accounts):
            raise e.Forbidden(message="This account has been scheduled for deletion and is disabled.", rc="DeletedUser")
        self.end_user.check_block()
        if self.args.extra_source_images is not None and len(self.args.extra_source_images) > 0:
            if len(self.args.extra_source_images) > 5:
                raise e.BadRequest("You can send a maximum of 5 extra source images.", rc="TooManyExtraSourceImages")
            if len(self.args.extra_source_images) > 1 and not self.principal.is_trustworthy:
                raise e.BadRequest(
                    "Sending more than one extra source image requires trusted or supporter permissions.",
                    rc="MoreThanMinExtraSourceImage",
                )
        # The submit limits belong to the account that sends the requests, whichever account pays for them.
        if self.sender_principal.education or self.sender_principal.trusted or self.sender_principal.service:
            if not self.proxied_request:
                lim.dynamic_ip_whitelist.add(self.user_ip)
            elif self.sender_principal.service:
                # The forwarded address belongs to an end user and keeps the ordinary limits. The service's key gets the higher limit.
                lim.service_apikey_whitelist.add(hash_api_key(self.args.apikey))
        self.username = self.user.get_unique_alias()
        # logger.warning(datetime.utcnow())
        if not _is_storable_text(self.args["prompt"]):
            raise e.BadRequest(
                "Prompt contains characters that cannot be encoded (unpaired UTF-16 surrogates).",
                rc="InvalidPromptEncoding",
            )
        if self.args["prompt"] == "":
            raise e.MissingPrompt(self.username)
        wp_count_t0 = time.monotonic()
        if self.user.is_anon():
            wp_count = database.count_waiting_requests(
                user=self.user,
                models=self.args["models"],
                request_type=self.gentype,
            )
            # logger.warning(datetime.utcnow())
        else:
            wp_count = database.count_waiting_requests(
                user=self.user,
                request_type=self.gentype,
            )
            # logger.warning(datetime.utcnow())
        generate_validate_wp_count_duration.record(time.monotonic() - wp_count_t0, {"horde.gentype": self.gentype})
        # Worker IDs from the shared key allowlist have already been checked.
        sharedkey_chose_workers = acting_sharedkey is not None and acting_sharedkey.get_allowed_workers() is not None
        if len(self.workers) and not sharedkey_chose_workers:
            missing_workers = database.workers_exist(self.workers)
            if missing_workers:
                raise e.WorkerNotFound(missing_workers.pop())
        # logger.warning(datetime.utcnow())
        n = self.params.get("n", 1)
        if n > 1 and self.args["disable_batching"] is True and not self.principal.is_trustworthy:
            raise e.BadRequest(message="Disabling batching requires trusted or supporter permissions.", rc="RequiresTrust")
        user_limit = self.user.concurrency
        # logger.warning(datetime.utcnow())
        if wp_count + n > user_limit:
            if self.user.is_anon():
                raise e.TooManyPrompts(
                    self.username,
                    wp_count + n,
                    user_limit,
                    msg=(
                        f"Too many anonymous requests on using the {horde_title} currently "
                        f"({wp_count + n}/{user_limit}). Please consider getting a personal API key at https://aihorde.net/register "
                        "which will also provide higher priority."
                    ),
                )
            else:
                raise e.TooManyPrompts(self.username, wp_count + n, user_limit)
        self._enforce_sharedkey_concurrency(n)
        self._enforce_proxied_concurrency(n)
        self.end_user.check_timeout()
        # logger.warning(datetime.utcnow())
        # The Horde has no filter for text or chat prompts. The prompt checker and the replacement filter below are made
        # for image prompts. The filter removes punctuation and line breaks and appends a negative prompt, and the model
        # check skips everything after the first "###", which starts many instruction formats. A text filter needs an
        # explicit path here, so that a mark such as NSFW on a text model cannot apply the image filter by accident.
        if self.gentype == "text":
            return
        moderation_prompt = self.prompt
        prompt_filter_t0 = time.monotonic()
        prompt_suspicion, _ = prompt_checker(self.prompt)
        generate_validate_prompt_filter_duration.record(time.monotonic() - prompt_filter_t0, {"horde.gentype": self.gentype})
        # logger.warning(datetime.utcnow())
        prompt_replaced = False
        if prompt_suspicion >= 2:
            # if replacement filter mode is enabled AND prompt is short enough, do that instead
            if self.args.replacement_filter or self.principal.education:
                if not prompt_checker.check_prompt_replacement_length(self.prompt):
                    self._handle_prompt_rejection(moderation_prompt, PromptModerationReason.FILTER_REJECTION)
                    raise e.BadRequest("Prompt has to be below 7000 chars when replacement filter is on")
                self.prompt = prompt_checker.apply_replacement_filter(self.prompt)
                # If it returns None, it means it replaced everything with an empty string
                if self.prompt is not None:
                    prompt_replaced = True
            if not prompt_replaced:
                self._handle_prompt_rejection(moderation_prompt, PromptModerationReason.FILTER_REJECTION)
                # Moderators do not get ip blocked to allow for experiments. Requests through a moderator's shared key are blocked.
                if not self.sender_principal.moderator:
                    prompt_dict = {
                        "prompt": self.prompt,
                        "user": self.username,
                        "type": "regex",
                    }
                    upload_prompt(prompt_dict)
                    # The sender wrote the prompt, and a style's key only pays for it. A shared key does not identify
                    # its holder, so the prompt is reported for the sender's key and the owner does not get a suspicion.
                    if sender_sharedkey is not None:
                        report_sharedkey_filtered_prompt(sender_sharedkey)
                    elif not proxied_account:
                        # A service's user wrote this prompt, so the service does not get a suspicion. The evidence event records the user.
                        self.sender.report_suspicion(1, Suspicions.CORRUPT_PROMPT)
                    self._time_out_end_user()
                if self.proxied_request:
                    raise e.CorruptPrompt(self.username, self.user_ip, self.prompt, proxy_service_ip=request.remote_addr)
                else:
                    raise e.CorruptPrompt(self.username, self.user_ip, self.prompt)
        if_nsfw_model = prompt_checker.check_nsfw_model_block(self.prompt, self.models)
        if if_nsfw_model or self.end_user.is_flagged or any(account.flagged for account in restricting_accounts):
            # For NSFW models and flagged users, we always do replacements
            # This is to avoid someone using the NSFW models to figure out the regex since they don't have an IP timeout
            self.prompt = prompt_checker.nsfw_model_prompt_replace(
                self.prompt,
                self.models,
                already_replaced=prompt_replaced,
            )
            if self.prompt is None:
                prompt_replaced = False
            elif prompt_replaced is False:
                prompt_replaced = True
            # This will only trigger if the prompt after replacements is an empty string
            if not prompt_replaced:
                self._handle_prompt_rejection(moderation_prompt, PromptModerationReason.MODEL_REJECTION)
                msg = (
                    "To prevent generation of unethical images, we cannot allow this prompt with NSFW models. "
                    "Please select another model and try again."
                )
                if not if_nsfw_model:
                    msg = "To prevent generation of unethical images, we cannot allow this prompt."
                if self.proxied_request:
                    raise e.CorruptPrompt(self.username, self.user_ip, self.prompt, message=msg, proxy_service_ip=request.remote_addr)
                else:
                    raise e.CorruptPrompt(self.username, self.user_ip, self.prompt, message=msg)
        # Disabling as this is handled by the worker-csam-filter now
        # If I re-enable it, also make it use the prompt replacement
        # if not prompt_replaced:
        #     csam_trigger_check = prompt_checker.check_csam_triggers(self.prompt)
        #     if csam_trigger_check is not False and self.gentype != "text":
        #         raise e.CorruptPrompt(
        #             self.username,
        #             self.user_ip,
        #             self.prompt,
        #             message = (f"The trigger '{csam_trigger_check}' has been detected to generate "
        #                       "unethical images on its own and as such has had to be prevented from use. "
        #                        "Thank you for understanding.")

    def _find_sender(self) -> tuple[User, RequestPrincipal, UserSharedKey | None]:
        """Return the account that sent the request, its effective roles, and the shared key that it used.

        This is the paying account except when a style's shared key pays. The holder of the caller's key then sent the
        request, and the holder's submit limits apply. The paying account's kudos, concurrency and generation allowances
        apply. A deletion or a flag on either account applies to the request.

        Returns:
            The sender, the sender's effective roles, and the shared key used to send the request, if any. A sender that used
            a shared key has that key's roles.

        Raises:
            e.InvalidAPIKey: The caller's key does not belong to an account.
            e.Forbidden: The caller's shared key is suspended. An empty or expired key does not pay here, so it is accepted.
        """
        if not self.sharedkey_via_style:
            return self.user, self.principal, self._get_acting_sharedkey()
        caller_sharedkey = database.find_sharedkey(self.apikey)
        if caller_sharedkey is not None:
            _, refusal_message, refusal_code = caller_sharedkey.is_valid()
            if refusal_code == SharedKeyRefusal.SUSPENDED:
                raise e.Forbidden(message=refusal_message, rc=refusal_code)
        sender = caller_sharedkey.user if caller_sharedkey is not None else database.find_user_by_api_key(self.apikey)
        if sender is None:
            raise e.InvalidAPIKey("generation")
        return sender, RequestPrincipal(user=sender, sharedkey=caller_sharedkey), caller_sharedkey

    def _time_out_end_user(self) -> None:
        logger.info(f"{self.end_user.timeout_key} from user {self.username} going into timeout!")
        CounterMeasures.report_suspicion(self.end_user.timeout_key)

    def _record_generation_link(self) -> None:
        """Record the account on the request's network, for the linked-account policies.

        Write the link in the same transaction as the inactive waiting prompt. Skip dry runs and
        shared key requests. With a shared key, the address may belong to someone other than the owner.
        """
        if self.args.dry_run or self.sharedkey is not None:
            return
        record_account_link(self.user, self.user_ip, throttle=True)

    def _style_sharedkey_admits_request(self) -> bool:
        """Return whether the style's shared key allows this request.

        The per-key concurrency limit does not apply. The model allowlist also does not apply when the
        style supplies the models. The key's status was checked when the style was applied.

        Returns:
            True when the key funds the request.
        """
        try:
            self._check_sharedkey_access(via_style=True)
        except e.Forbidden:
            logger.debug(f"Style shared key {self.sharedkey.id} does not fund this request")
            return False
        return True

    def _check_sharedkey_access(self, *, via_style: bool) -> None:
        """Refuse a request that the shared key's policy does not allow, and apply the key's worker allowlist.

        Args:
            via_style: Whether the key was supplied by the request's style.

        Raises:
            e.Forbidden: The key's policy refuses the request.
        """
        check_sharedkey_access(
            self.sharedkey,
            gentype=self.gentype,
            models=self.models,
            style_chose_models=self.style_chose_models,
            ip_subject=CounterMeasures.ip_subject(self.user_ip),
            via_style=via_style,
        )
        self._apply_sharedkey_workers()
        self._apply_sharedkey_models()

    def _apply_sharedkey_models(self) -> None:
        """Give a request without models the models of the shared key's model allowlist.

        A request without models may run on any model, so it could run on models outside the allowlist. The key's
        models replace the empty list, and the request then runs on any of them. This runs after the other checks, so
        the request's models do not change when a style's key refuses the request.
        """
        allowed_models = self.sharedkey.get_allowed_models()
        if allowed_models is None or self.models:
            return
        self.models = allowed_models
        self.sharedkey_supplied_models = True

    def _apply_sharedkey_workers(self) -> None:
        """Mutate the request's worker list into the allowlist permitted by the shared key's worker allowlist.

        Check which workers on the key's allowlist still exist. That query is sufficient because the
        request can only narrow the list. Update the worker list and clear the denylist flag after
        validation succeeds, so a fallback to the caller's key uses the original settings.

        Raises:
            e.Forbidden: With ``SharedKeyWorkerDenied``, from
                [`resolve_sharedkey_workers`][horde.access_control.resolve_sharedkey_workers].
        """
        allowed_worker_ids = self.sharedkey.get_allowed_workers()
        if allowed_worker_ids is None:
            return
        missing_worker_ids = database.workers_exist(allowed_worker_ids)
        available_worker_ids = [worker_id for worker_id in allowed_worker_ids if worker_id not in missing_worker_ids]
        self.workers = resolve_sharedkey_workers(
            available_worker_ids,
            requested_worker_ids=list(self.args.workers or []),
            worker_blacklist=bool(self.args.worker_blacklist),
        )
        self.worker_blacklist = False

    def _get_acting_sharedkey(self) -> UserSharedKey | None:
        """Return the shared key used for the request, or None when the request uses the account's personal key.

        A key that ran out of kudos and was downgraded leaves the request on the anonymous account. That account is not the
        key's owner, so the key is not used for the request.
        """
        if self.sharedkey is None or self.sharedkey.user_id != self.user.id:
            return None
        return self.sharedkey

    def _enforce_sharedkey_concurrency(self, requested_generations: int) -> None:
        """Refuse a request that would put more generations under the caller's shared key than its limit.

        A style's key is not limited, as with the per-job size limits, because its holders are the style's users.

        Args:
            requested_generations: The generations this request adds.

        Raises:
            e.Forbidden: The key's concurrency limit would be exceeded.
        """
        sharedkey = self._get_acting_sharedkey()
        if sharedkey is None or self.sharedkey_via_style:
            return
        if sharedkey.max_concurrency == SharedKeyLimits.UNLIMITED:
            return
        key_waiting = count_sharedkey_waiting(str(sharedkey.id))
        requested_total = key_waiting + requested_generations
        if requested_total > sharedkey.max_concurrency:
            raise refuse_sharedkey_request(
                f"This shared key is limited to {sharedkey.max_concurrency} waiting generations. "
                f"This request would bring the total to {requested_total}.",
                SharedKeyRefusal.CONCURRENCY_EXCEEDED,
            )

    def _enforce_proxied_concurrency(self, requested_generations: int) -> None:
        """Refuse a request that would put one proxied account over the service's ``proxied_concurrency``.

        The limit is off by default and applies only to requests paid for by the service.
        """
        proxied_account = self.args["proxied_account"]
        proxied_limit = self.user.proxied_concurrency
        if not proxied_account or proxied_limit is None or self.service_user_id is not None:
            return
        waiting = database.count_waiting_requests(user=self.user, request_type=self.gentype, proxied_account=proxied_account)
        requested_total = waiting + requested_generations
        if requested_total > proxied_limit:
            raise e.TooManyPrompts(
                self.username,
                requested_total,
                proxied_limit,
                msg=(
                    f"Parallel requests ({requested_total}) of this proxied_account exceeded the service's limit per user "
                    f"({proxied_limit})."
                ),
                rc="TooManyProxiedPrompts",
            )

    def _handle_prompt_rejection(self, moderation_prompt: str, reason: PromptModerationReason) -> None:
        """Record a prompt rejection's evidence, count it for the notices to moderators and apply the timeout for model rejections.

        A model rejection past ``MODEL_REJECTION_TIMEOUT_THRESHOLD`` in the window, or any model rejection in raid mode,
        times out the end user. The caller applies the timeout of a filter rejection, and a moderator's rejections are
        exempt. The first timeout in the window sends moderators one notice, unless ``EndUser`` sends the notices
        about the person.

        Args:
            moderation_prompt: The moderation input that was rejected.
            reason: Why the prompt was rejected.
        """
        event_id = self._record_prompt_rejection(moderation_prompt, reason)
        self.end_user.report_rejection(event_id)
        if reason is not PromptModerationReason.MODEL_REJECTION or self.principal.moderator:
            return
        rejection_count = CounterMeasures.count_model_rejection(self.end_user.timeout_key)
        timeout_threshold = prompt_moderation.MODEL_REJECTION_TIMEOUT_THRESHOLD
        # In raid mode every model rejection causes a timeout, as every filter rejection does. Reading the flag costs one
        # single-row query, and the request is already being refused.
        if settings.mode_raid():
            timeout_threshold = 0
        if rejection_count <= timeout_threshold:
            return
        self._time_out_end_user()
        if CounterMeasures.claim_model_rejection_notice(self.end_user.timeout_key):
            moderation_countermeasures.add(1, {"horde.action": "timeout"})
            if not self.end_user.has_rejection_notices:
                self._notify_model_rejection_timeout(rejection_count, timeout_threshold, event_id)

    def _notify_model_rejection_timeout(self, rejection_count: int, timeout_threshold: int, event_id: int | None) -> None:
        """Send moderators the notice that the request's IP subject was timed out for model rejections.

        Args:
            rejection_count: The subject's model rejections in the window.
            timeout_threshold: Model rejections the subject was allowed before the timeout.
            event_id: The evidence event of the latest rejection, or None when its write failed.
        """
        # A Discord message outlives evidence retention and cannot be redacted, so the notice carries no prompt or
        # address. The pseudonym prefix matches the subject's events in the moderation listing.
        subject_key = CounterMeasures.ip_subject_key(CounterMeasures.ip_subject(self.user_ip))
        subject = f"IP subject {subject_key[:12]}" if subject_key else "one IP subject"
        lines = [
            f"Prompt rejection countermeasures: {subject}",
            f"{rejection_count} model rejection{'' if rejection_count == 1 else 's'} in the past hour.",
        ]
        if timeout_threshold == 0:
            lines.append("IP timeout: every model rejection times out the address (raid mode).")
        else:
            lines.append(f"IP timeout: model rejections past {timeout_threshold} per hour time out the address.")
        # The notice shows only a prefix of the pseudonym. The event has the full pseudonym, so a moderator can use the
        # review link to list the subject's events.
        lines.extend(describe_moderation_event(event_id))
        mute_minutes = int(REJECTION_WINDOW.total_seconds() // 60)
        lines.append(f"Muted for this subject for {mute_minutes} minutes.")
        send_problem_user_notification("\n".join(lines))

    def _record_prompt_rejection(
        self,
        moderation_prompt: str,
        reason: PromptModerationReason,
    ) -> int | None:
        # The effective prompt is text a worker would receive. Every rejection in validate() happens
        # either before any replacement ran or after a replacement emptied the prompt, so a rejection
        # never has one; self.prompt at this point is either the moderation input or None.
        return record_prompt_evidence(
            PromptEvidence(
                user_id=self.user.id,
                reason=reason,
                submitted_prompt=self.submitted_prompt,
                moderation_prompt=moderation_prompt,
                effective_prompt=None,
                proxied_account=self.args.get("proxied_account"),
                service_user_id=self.service_user_id,
                ipaddr=self.user_ip,
                models=self.models,
            ),
        )

    def get_size_too_big_message(self):
        return (
            "Warning: No available workers can fulfill this request. "
            "It will expire in 20 minutes. Please confider reducing its size of the request."
        )

    # We split this into its own function, so that it may be overriden
    def initiate_waiting_prompt(self):
        """Create and commit the request's inactive waiting prompt, then run the steps that come before activation.

        Subclass Integration:
            Commit the constructed waiting prompt before any other step. The constructor does not commit, and this
            commit writes the row, its model and worker rows and its payload together. Uploads use the row's id in
            their storage keys and run outside any transaction. A later refusal deletes the committed row, and a
            deadlock retry in activation rolls back to it.
        """
        from horde.telemetry import get_traceparent

        self.wp = WaitingPrompt(
            worker_ids=self.workers,
            models=self.models,
            prompt=self.args["prompt"],
            submitted_prompt=self.submitted_prompt,
            user_id=self.user.id,
            params=self.params,
            nsfw=self.args.nsfw,
            censor_nsfw=self.args.censor_nsfw,
            trusted_workers=self.args.trusted_workers,
            validated_backends=self.args.validated_backends,
            worker_blacklist=self.worker_blacklist,
            ipaddr=self.user_ip,
            sharedkey_id=self.args.apikey if self.sharedkey else None,
            webhook=self.args.webhook,
            traceparent=get_traceparent(),
        )
        db.session.commit()
        self.upload_source_images()

    def upload_source_images(self):
        """Upload the request's source images to object storage and replace them in the args with their references.

        Runs at the end of ``initiate_waiting_prompt``, before any kudos reservation: the uploads are network I/O
        that must not happen while the payer's advisory lock and the request's transaction are held. Dry runs
        do not upload anything. A request that fails after this point leaves its uploads behind.

        Raises:
            Exception: Whatever the upload raised (a URL refusal, an unreadable or oversized image, or a storage
                error). The admission's cleanup,
                [`delete_unactivated_waiting_prompt`][horde.apis.v2.base.GenerateTemplate.delete_unactivated_waiting_prompt],
                then deletes the request's row.
        """
        if self.args.dry_run:
            return
        if self.args.extra_source_images:
            for iiter, eimg in enumerate(self.args.extra_source_images):
                (
                    eimg["image"],
                    _,
                    _,
                ) = ensure_source_image_uploaded(eimg["image"], f"{self.wp.id}_exra_src_{iiter}", force_r2=True)

    # We split this into its own function, so that it may be overriden and extended
    def activate_waiting_prompt(self):
        self.wp.activate(
            self.downgrade_wp_priority,
            extra_source_images=self.args.extra_source_images,
            kudos_adjustment=self.get_activation_kudos_adjustment(),
            style_reward=self.style_reward(),
            lowest_priority=self.end_user.is_flagged,
        )

    def get_activation_kudos_adjustment(self) -> float:
        """Return the charge activation adds to the request's horde tax, beyond the base tax and extra source images.

        Subclass Integration:
            Extend where a gentype charges at activation for something the extra source images do not carry.

        Returns:
            The style surcharge when one applies, otherwise 0.
        """
        return STYLE_OWNER_REWARD if self.style_kudos is True else 0

    def apply_style(self):
        # If it reaches this method, we've already made sure  self.args.style isn't empty.
        self.existing_style = database.get_style_by_uuid(self.args.style)
        if not self.existing_style:
            self.existing_style = database.get_style_by_name(self.args.style)
        if not self.existing_style:
            raise e.ThingNotFound("Style", self.args.style)
        if isinstance(self.existing_style, StyleCollection):
            self.style_collection = self.existing_style
            self.existing_style = self.draw_collection_style(self.existing_style)
        # If there's an attached shared key to the style, and it's not empty or expired, we use it.
        if self.existing_style.sharedkey and self.existing_style.sharedkey.is_valid()[0] is True:
            self.sharedkey = self.existing_style.sharedkey

    def draw_collection_style(self, collection: StyleCollection) -> Style:
        """Return a style drawn at random from a collection, and count the collection's use.

        A collection has no prompt, params or shared key of its own, so the request runs under the drawn
        style from here on, and each gentype checks that style against the request type. The draw is
        only among the styles that accept the request's template fields: a collection's styles can
        declare different fields, and drawing from all of them would make the same request succeed or
        fail by chance.

        Args:
            collection: The collection the request specified.

        Returns:
            One of the collection's styles that accepts the request's template fields.

        Raises:
            horde.exceptions.BadRequest: If every style the collection held has been deleted, or with the
                ``TemplateFieldsMatchNoCollectionStyle`` return code if none of its styles accepts the
                request's template fields.
        """
        if not collection.styles:
            raise e.BadRequest(f"Collection '{collection.name}' holds no styles.")
        supplied_fields = self.get_supplied_template_fields()
        if supplied_fields is None:
            supplied_fields = {}
        if not isinstance(supplied_fields, Mapping):
            # A malformed object is refused once a style is drawn, by the same check a single style uses.
            fitting_styles = list(collection.styles)
        else:
            fitting_styles = [style for style in collection.styles if self._accepts_template_fields(style, supplied_fields)]
        if not fitting_styles:
            raise e.BadRequest(
                f"No style in collection '{collection.name}' accepts the template fields this request supplies. "
                "Each style's template_fields lists the fields it declares and which are required.",
                rc="TemplateFieldsMatchNoCollectionStyle",
            )
        collection.use_count += 1
        return random.choice(fitting_styles)

    @staticmethod
    def _accepts_template_fields(style: Style, supplied_fields: Mapping[str, object]) -> bool:
        """Report whether a collection's style accepts the template fields a request supplies.

        A style whose stored declaration no longer validates accepts nothing, so it is left out of the draw
        rather than failing the request when drawn.

        Args:
            style: One of the collection's styles.
            supplied_fields: The ``template_fields`` object from the request body.

        Returns:
            True when the request could run under the style as far as its template fields go.
        """
        try:
            declared_fields = load_template_fields(style.template_fields, style_name=style.name)
        except e.BadRequest:
            logger.info(f"Style {style.id} '{style.name}' left out of a collection draw: its stored template_fields no longer validate")
            return False
        return template_fields_fit(declared_fields=declared_fields, supplied_field_names=supplied_fields.keys())

    def decide_style_surcharge(self) -> None:
        """Mutate the request so it pays the style surcharge when it runs under someone else's style.

        A request under a style its requester authored pays nothing extra. The comparison needs both the
        style and the user, and ``apply_style`` runs before the shared validation resolves the user, so each
        gentype calls this after ``super().validate()``. The two are compared by id, since the shared
        validation resolves the user inside a separate app context and the two rows can be separate
        instances.
        """
        if self.existing_style is None:
            return
        if self.existing_style.user_id == self.user.id:
            return
        self.style_kudos = True

    def report_style_application(self) -> None:
        """Log and count the style this request runs under, once the requesting user is known.

        A queued request is logged at info and a dry run at debug, since clients preview a styled
        request repeatedly while its inputs change. Both are counted. The style, its owner and the
        requester go to the log line and the span; the counter carries only bounded labels.

        Side Effects:
            Writes a log line, adds to ``horde.style.applications`` and sets style attributes on the
            current span.
        """
        if self.existing_style is None:
            return
        style = self.existing_style
        policy_mode = UNDECLARED_STYLE_DECLARATION
        if self.style_parameter_policy is not None:
            policy_mode = self.style_parameter_policy.override.value
        declared_field_count = 0
        supplied_field_count = 0
        if self.resolved_template_fields is not None:
            declared_field_count = len(self.resolved_template_fields.declared_names)
            supplied_field_count = len(self.resolved_template_fields.values)
        collection_id = str(self.style_collection.id) if self.style_collection is not None else None
        dry_run = bool(self.args.dry_run)
        owner_alias = style.user.get_unique_alias()
        log_line = (
            f"Style applied: style {style.id} '{style.name}' type {style.style_type} owner {owner_alias} "
            f"requester {self.user.get_unique_alias()} agent '{self.args['Client-Agent']}' "
            f"collection {collection_id or 'none'} policy '{policy_mode}' "
            f"template_fields={supplied_field_count}/{declared_field_count} "
            f"literal_template_fields={self.literal_template_fields} surcharge={self.style_kudos} dry_run={dry_run}"
        )
        if dry_run:
            logger.debug(log_line)
        else:
            logger.info(log_line)
        metrics.style_applications.add(
            1,
            {
                "horde.gentype": self.gentype,
                "horde.style.source": "collection" if collection_id is not None else "style",
                "horde.style.policy": policy_mode,
                "horde.style.template_fields": "declared" if declared_field_count else "none",
                "horde.style.surcharged": str(self.style_kudos).lower(),
                "horde.dry_run": str(dry_run).lower(),
            },
        )
        trace.get_current_span().set_attributes(
            {
                "horde.style.id": str(style.id),
                "horde.style.owner_id": style.user_id,
                "horde.style.collection_id": collection_id or "",
                "horde.style.policy": policy_mode,
                "horde.style.surcharged": self.style_kudos,
            },
        )

    def style_reward(self) -> StyleReward | None:
        """Return the style surcharge this request's activation debit includes, and its author.

        The reward rides the activation debit, so a dry run or a request refused before activation credits
        nobody. The author is credited from the debit only what it collected: the minimum-balance floor can
        forgive the surcharge, and a forgiven surcharge is not credited.

        Returns:
            The reward, or None when the request pays no surcharge.
        """
        if not self.style_kudos:
            return None
        return StyleReward(
            author_id=self.existing_style.user_id,
            amount=Decimal(STYLE_OWNER_REWARD),
            style_type=self.existing_style.style_type,
        )

    def report_linked_style_surcharge(self) -> None:
        """Report a style surcharge paid to a style author who shares a network with the requester.

        Use the linked-transfer event for surcharges. Generation proceeds normally.

        Performance:
            One query on the account links for an activated request with a surcharge, and none for other requests.
        """
        if not self.style_kudos or self.existing_style is None:
            return
        author = self.existing_style.user
        assessment = assess_linked_transfer(self.user, author)
        report_linked_transfer(
            assessment,
            self.user,
            author,
            policy=AccountLinkPolicy.STYLE_SURCHARGE,
            amount=float(STYLE_OWNER_REWARD),
        )

    def get_supplied_template_fields(self):
        """Return the template field values this request carried.

        Returns:
            dict: The values keyed by field name, or None when the request carried none.
        """
        return self.args.get("template_fields")

    def style_contract_vocabulary(self) -> StyleContractVocabulary:
        """Return what a style of this gentype lets its parameter policy talk about.

        Returns:
            The vocabulary a stored policy is validated against when the style is applied.

        Raises:
            NotImplementedError: If the gentype did not supply one.
        """
        raise NotImplementedError("A gentype applying a style's parameter policy has to supply its vocabulary.")

    def apply_style_contract(self, style):
        """Merge the request's params and models into a style's and check the template fields it supplied.

        Writes the merged params back to ``self.params`` and the request's resulting models to
        ``self.models``, and records in ``self.style_chose_models`` whether those models are the
        style's. Keeps the style's parameter policy on ``self.style_parameter_policy``, which a gentype
        uses to tell a style that declares one from a style that does not.

        Args:
            style: The style being applied.

        Returns:
            horde.classes.base.style_application.ResolvedTemplateFields: The style's placeholders and
                the values to fill them with.

        Raises:
            horde.exceptions.BadRequest: If the style's stored declarations no longer pass validation,
                the request chose a model the style does not allow, set a param above a ceiling, or
                supplied a template field the style does not declare.
        """
        vocabulary = self.style_contract_vocabulary()
        self.style_parameter_policy = load_parameter_policy(
            style.parameter_policy,
            vocabulary=vocabulary,
            style_name=style.name,
        )
        resolved_models = resolve_style_models(
            style_models=style.get_model_names(),
            client_models=self.args.models or [],
            policy=self.style_parameter_policy,
            resolve_model_baseline=vocabulary.resolve_model_baseline,
        )
        self.models = resolved_models.models
        self.style_chose_models = resolved_models.style_chose_models
        resolved_template_fields = resolve_template_field_values(
            declared_fields=load_template_fields(style.template_fields, style_name=style.name),
            supplied_fields=self.get_supplied_template_fields(),
        )
        self.resolved_template_fields = resolved_template_fields
        self.params = merge_client_parameters(
            style_parameters=self.generation_parameters.prepare_style(style.params, self.api, stored_style_name=style.name),
            client_parameters=self.params,
            policy=self.style_parameter_policy,
        )
        return resolved_template_fields


class JobPopTemplate(Resource):
    worker_class = Worker
    args: ParseResult
    gentype = "template"
    stored_declaration: StoredWorkerDeclaration | None = None
    """The models and softprompts stored for the pop's worker, selected with its row, or None when the pop reads
    them from the caches. See [`StoredWorkerDeclaration`][horde.classes.base.worker.StoredWorkerDeclaration]."""
    scan_page_sizes: tuple[int, ...] = database.POP_SCAN_PAGE_SIZES
    """How many requests each page of the pop's queue scan reads, in page order. The last size repeats."""
    supporter_membership: database.SupporterMembership | None = None
    """The supporter membership read once for the pop of a worker that requires upfront kudos, or None for a worker
    that does not. The scan's upfront kudos prefilter and the eligibility rule both use it."""

    def post(self):
        t0 = time.monotonic()
        with pyroscope_tag(endpoint="job_pop"), logfire.span("horde.job_pop"):
            try:
                return self._post_inner()
            finally:
                pop_duration.record(time.monotonic() - t0, {"horde.gentype": self.gentype})

    def _post_inner(self):
        pre_eval_t0 = time.monotonic()
        # I have to extract and store them this way, because if I use the defaults
        # It causes them to be a shared object from the parsers class
        self.priority_usernames = []
        if self.args.priority_usernames:
            self.priority_usernames = self.args.priority_usernames
            if any("#" not in user_id for user_id in self.priority_usernames):
                raise e.BadRequest(
                    message="Priority usernames need to be provided in the form of 'alias#number'. Example: 'db0#1'",
                    rc="InvalidPriorityUsername",
                )
        self.models = []
        if self.args.models:
            self.models = self.args.models
        self.worker_ip = request.remote_addr
        validate_t0 = time.monotonic()
        with logfire.span("horde.pop.validate"):
            self.validate()
        pop_validate_duration.record(time.monotonic() - validate_t0, {"horde.gentype": self.gentype})
        check_in_t0 = time.monotonic()
        with logfire.span("horde.pop.check_in", worker_name=getattr(self.worker, "name", None)):
            self.check_in()
            # Commit the check-in bookkeeping now rather than with the rest of
            # the pop: the worker-row UPDATE would otherwise stay uncommitted
            # through queue evaluation and job assignment, and the kudos
            # applier's worker fold (which locks the same rows) queues behind
            # it, in turn queueing every later check_in behind the fold.
            # set_models already commits inside check_in when the model list
            # changes, so worker state has never been atomic with assignment.
            db.session.commit()
        pop_check_in_duration.record(time.monotonic() - check_in_t0, {"horde.gentype": self.gentype})
        # This ensures that the priority requested by the bridge is respected
        self.prioritized_wp = []
        # self.priority_users = [self.user]
        ## Start prioritize by bridge request ##
        requested_priority_user_ids = [username.split("#")[-1] for username in self.priority_usernames]
        if any((user_id == "" or not user_id.isdigit()) for user_id in requested_priority_user_ids):
            raise e.BadRequest(
                message="Priority usernames need to be provided in the form of 'alias#number'. Example: 'db0#1'",
                rc="InvalidPriorityUsername",
            )
        self.priority_user_ids = [self.user.id]
        # TODO move to database class
        if requested_priority_user_ids:
            priority_users = db.session.query(User.id).filter(User.id.in_(requested_priority_user_ids)).all()
            self.priority_user_ids.extend(priority_user.id for priority_user in priority_users)

        # for priority_username in self.priority_usernames:
        #     priority_user = database.find_user_by_username(priority_username)
        #     if priority_user:
        #        self.priority_users.append(priority_user)
        # The check-in has applied the worker's upfront kudos flag. Without the flag, the pop does not read the supporter
        # caches for the rule.
        if self.worker.require_upfront_kudos:
            self.supporter_membership = database.read_supporter_membership()
        # The worker-side inputs do not change during the pop, so they are read once and every candidate is judged
        # with them. The check-in left the stored declaration current, so a pop that selected it with the worker row
        # judges with it instead of reading the caches.
        if self.stored_declaration is None:
            self.worker_eligibility_inputs = self.worker.read_eligibility_inputs(maintenance_user_ids=self.priority_user_ids)
        else:
            self.worker_eligibility_inputs = self.worker.get_eligibility_inputs_from_stored_declaration(
                self.stored_declaration,
                maintenance_user_ids=self.priority_user_ids,
            )
        if self.supporter_membership is not None:
            self.worker_eligibility_inputs = replace(self.worker_eligibility_inputs, supporter_ids=self.supporter_membership.user_ids)
        worker_only_eligibility = self.worker.can_generate_any(self.worker_eligibility_inputs)
        self.wp_page = 0
        self.priority_wp_ids = set()
        self.read_wp_ids = set()
        priority_wps: list[Any] = []
        queue_exhausted = True
        if worker_only_eligibility.eligible:
            self.prepare_queue_scan()
            with logfire.span("horde.pop.get_sorted_wp", priority=True, page=0):
                priority_wps = self.get_sorted_wp(self.priority_user_ids)
            self.priority_wp_ids = {wp.id for wp in priority_wps}
            self.read_wp_ids.update(self.priority_wp_ids)
            ## End prioritize by bridge request ##
            # The general scan leaves out the priority requests already read, so a request is not evaluated twice.
            with logfire.span("horde.pop.get_sorted_wp", priority=False, page=0):
                queue_exhausted = self.read_next_scan_page()
        else:
            # Every candidate would be refused for this reason, so we record it once and skip further evaluation
            self.record_skipped_reason(worker_only_eligibility.skip_reason)
        # logger.warning(datetime.utcnow())
        self.candidates_evaluated = 0
        pop_pre_eval_duration.record(time.monotonic() - pre_eval_t0, {"horde.gentype": self.gentype})
        eval_t0 = time.monotonic()
        with logfire.span("horde.pop.evaluate_candidates") as eval_span:
            # The priority requests are evaluated and claimed apart from the general scan. The claim takes the first free
            # request in queue order, so a batch holding both would assign a general request with a higher
            # extra_priority ahead of the requests of the worker's priority users.
            worker_ret = self.assign_from_candidates(priority_wps)
            while worker_ret is None and len(self.prioritized_wp) > 0:
                worker_ret = self.assign_from_candidates(self.prioritized_wp)
                if worker_ret is not None or queue_exhausted:
                    break
                self.wp_page += 1
                self.prioritized_wp = []
                with logfire.span("horde.pop.get_sorted_wp", priority=False, page=self.wp_page):
                    queue_exhausted = self.read_next_scan_page()
                logger.debug(f"Couldn't find WP. Checking next page: {self.wp_page}")
            eval_span.set_attribute("horde.candidates_evaluated", self.candidates_evaluated)
            pop_candidates.record(self.candidates_evaluated, {"horde.gentype": self.gentype})
            if worker_ret is not None:
                pop_eval_duration.record(time.monotonic() - eval_t0, {"horde.outcome": "match", "horde.gentype": self.gentype})
                worker_ret["messages"] = database.get_all_active_worker_messages(self.worker.id)
                pop_returned_jobs.record(
                    len(worker_ret.get("ids", []) or [worker_ret.get("id")]) if isinstance(worker_ret, dict) else 0,
                    {"horde.outcome": "match", "horde.gentype": self.gentype},
                )
                return worker_ret, 200
            pop_eval_duration.record(time.monotonic() - eval_t0, {"horde.outcome": "no_match", "horde.gentype": self.gentype})
            pop_returned_jobs.record(0, {"horde.outcome": "no_match", "horde.gentype": self.gentype})
        # We report maintenance exception only if we couldn't find any jobs
        if self.worker.maintenance:
            raise e.WorkerMaintenance(self.worker.maintenance_msg)
        # logger.debug(self.skipped)
        return {"id": None, "ids": [], "skipped": self.skipped, "messages": database.get_all_active_worker_messages(self.worker.id)}, 200

    def record_skipped_reason(self, skipped_reason: EligibilitySkipReason | None) -> None:
        """Count one refused candidate against its reason in the pop response and the skip metric.

        Args:
            skipped_reason: The reason the worker was refused, or None for a refusal without a reported reason.
        """
        # We don't report on secret skipped reasons
        # as they're typically countermeasures to raids
        if skipped_reason == EligibilitySkipReason.SECRET:
            return
        # The response and the metric use the plain wire string.
        reason_key = None if skipped_reason is None else skipped_reason.value
        self.skipped[reason_key] = self.skipped.get(reason_key, 0) + 1
        # skipped_reason can be None (e.g. stale/maintenance
        # workers). OTLP attribute values cannot be None, so
        # only attach the label when there is one; the
        # counter still increments either way.
        if reason_key is None:
            pop_skipped.add(1, {"horde.gentype": self.gentype})
        else:
            pop_skipped.add(1, {"horde.skip_reason": reason_key, "horde.gentype": self.gentype})

    def read_next_scan_page(self) -> bool:
        """Read page ``wp_page`` of the general queue scan and append its requests to ``prioritized_wp``.

        Returns:
            True when the page was short, which means the worker's queue does not have more requests.
        """
        page_size = database.pop_scan_page_size(self.scan_page_sizes, self.wp_page)
        page_wps = self.get_sorted_wp(page_size=page_size)
        self.read_wp_ids.update(wp.id for wp in page_wps)
        self.prioritized_wp.extend(page_wps)
        return len(page_wps) < page_size

    def prepare_queue_scan(self) -> None:
        """Build the inputs shared by every page of this pop's queue scan. Runs once per pop, before the priority pass.

        Subclass Integration:
            Override when the scan's filter is costly to build and depends only on the worker and its declaration.
            [`get_sorted_wp`][horde.apis.v2.base.JobPopTemplate.get_sorted_wp] then reads each page with the filter
            built here.
        """

    def get_sorted_wp(self, priority_user_ids: Collection[int] | None = None, *, page_size: int | None = None) -> list[WaitingPrompt]:
        """Extendable class to retrieve the sorted WP list for this worker.

        The requests in ``read_wp_ids`` are left out. Without ``page_size``, the first page size of
        ``scan_page_sizes`` applies.
        """
        return database.get_sorted_wp_filtered_to_worker(
            self.worker,
            priority_user_ids=priority_user_ids,
            page=self.wp_page,
            excluded_ids=self.read_wp_ids,
            page_size=page_size or self.scan_page_sizes[0],
            supporter_membership=self.supporter_membership,
        )

    def assign_from_candidates(self, candidates: Sequence[WaitingPrompt]) -> dict[str, Any] | None:
        """Evaluate ``candidates`` in queue order and assign the first eligible request that this pop can claim.

        The eligible requests are claimed in batches of
        [`POP_CLAIM_BATCH_SIZE`][horde.database.functions.POP_CLAIM_BATCH_SIZE], so requests that other transactions
        took or hold cost one claim statement per batch, not one each.

        Args:
            candidates: Requests from one scan page or from the priority pass, in queue order.

        Returns:
            The job payload for the worker, or None when the pop did not assign a candidate.
        """
        hold_evidence = self.read_upfront_hold_evidence(candidates)
        eligible_batch: list[WaitingPrompt] = []
        for wp in candidates:
            self.candidates_evaluated += 1
            request_inputs = wp.get_eligibility_inputs()
            if wp.id in hold_evidence:
                request_inputs = replace(request_inputs, holds_upfront_kudos=hold_evidence[wp.id])
            check_gen = self.worker.can_generate_with_eligibility_inputs(
                wp,
                request_inputs,
                self.worker_eligibility_inputs,
            )
            if not check_gen.eligible:
                self.record_skipped_reason(check_gen.skip_reason)
                continue
            eligible_batch.append(wp)
            if len(eligible_batch) == database.POP_CLAIM_BATCH_SIZE:
                worker_ret = self.assign_from_batch(eligible_batch)
                if worker_ret is not None:
                    return worker_ret
                eligible_batch = []
        return self.assign_from_batch(eligible_batch)

    def read_upfront_hold_evidence(self, candidates: Sequence[WaitingPrompt]) -> dict[uuid.UUID, bool]:
        """Return whether each candidate that depends on its upfront kudos hold has an active hold, read in one statement.

        A candidate depends on its hold when the worker requires upfront kudos, the requester's spendable kudos do not
        cover the request, and the requester is not exempt. Without this read, the upfront kudos rule would look up
        each such candidate's hold with its own statement. The result covers one page and is not kept after it, so a
        later page or pop reads the holds again.

        Args:
            candidates: Requests from one scan page or from the priority pass.

        Returns:
            For each candidate that depends on its hold, its id and whether the hold is active. Empty when the worker
            does not require upfront kudos or when every candidate is covered by its balance or exempt, and in that
            case the method does not send a statement.
        """
        if not self.worker.require_upfront_kudos:
            return {}
        supporter_ids = self.worker_eligibility_inputs.supporter_ids
        hold_dependent_ids = [wp.id for wp in candidates if self.worker.needs_upfront_hold_check(wp, supporter_ids=supporter_ids)]
        if not hold_dependent_ids:
            return {}
        active_hold_ids = read_active_upfront_hold_ids(hold_dependent_ids)
        return {wp_id: upfront_hold_id(wp_id) in active_hold_ids for wp_id in hold_dependent_ids}

    def assign_from_batch(self, eligible_batch: Sequence[WaitingPrompt]) -> dict[str, Any] | None:
        """Claim the first free request of ``eligible_batch`` and start its generation for this worker.

        Args:
            eligible_batch: Requests that passed the eligibility rules, in queue order.

        Returns:
            The job payload for the worker, or None when this pop could not claim and start any request of the batch.
        """
        unclaimed = list(eligible_batch)
        while unclaimed:
            # The scan read the requests without a lock. The claim locks the first one that is free and still waits
            # for a worker, so requests taken, cancelled, faulted or expired since the scan, or locked by another
            # transaction, are passed over.
            with logfire.span("horde.pop.claim", candidates=len(unclaimed)):
                claimed_wp = self.claim_first_wp(unclaimed)
            # Concurrent pops read the same queue head without locks, so a rising count here means pops are evaluating
            # requests that other pops or the priority thread hold or took first.
            if claimed_wp is None:
                pop_claim_misses.add(len(unclaimed), {"horde.gentype": self.gentype})
                return None
            claimed_position = unclaimed.index(claimed_wp)
            if claimed_position > 0:
                pop_claim_misses.add(claimed_position, {"horde.gentype": self.gentype})
            # The requests ahead of the claimed one were passed over by the claim. A later claim from this batch
            # starts after the claimed request.
            unclaimed = unclaimed[claimed_position + 1 :]
            if not claimed_wp.needs_gen():  # this says if < 1
                db.session.commit()
                continue
            sg_t0 = time.monotonic()
            with logfire.span("horde.pop.start_generation", wp_id=str(claimed_wp.id)):
                worker_ret = self.start_worker(
                    claimed_wp,
                    selected_from_priority_queue=claimed_wp.id in self.priority_wp_ids,
                )
            pop_start_gen_duration.record(time.monotonic() - sg_t0, {"horde.gentype": self.gentype})
            if worker_ret is None:
                # start_generation and fake_generation commit before they return. The commit releases the claimed
                # row's lock if an override returns without committing.
                db.session.commit()
                continue
            return worker_ret
        return None

    def claim_first_wp(self, candidates: Sequence[WaitingPrompt]) -> WaitingPrompt | None:
        """Return the first of ``candidates`` that this pop locked for assignment, or None when it could not lock any.

        See [`claim_first_waiting_prompt`][horde.database.functions.claim_first_waiting_prompt].
        """
        return database.claim_first_waiting_prompt(candidates, worker_id=self.worker.id)

    # Making it into its own function to allow extension
    def start_worker(self, wp, *, selected_from_priority_queue: bool = False):
        # Paused worker gives a fake prompt
        # Unless the owner of the worker is the owner of the prompt
        # Then we allow them to fulfil their own request
        if self.worker.paused and wp.user != self.worker.user:
            ret = wp.fake_generation(self.worker)
        else:
            # ``self.models`` is the model list the pop SQL matched this WP
            # against, so the recorded model is chosen from what the worker
            # declared it would run rather than from later-read worker state.
            ret = wp.start_generation(
                self.worker,
                self.args.amount,
                declared_models=self.models,
                declared_softprompts=getattr(self, "softprompts", None),
                selected_from_priority_queue=selected_from_priority_queue,
                priority_user_ids=self.priority_user_ids,
            )
        return ret

    # We split this to its own function so that it can be extended with the specific vars needed to check in
    # You typically never want to use this template's function without extending it
    def check_in(self):
        self.worker.check_in(
            nsfw=self.args["nsfw"],
            require_upfront_kudos=self.args["require_upfront_kudos"],
            blacklist=self.args["blacklist"],
            safe_ip=self.safe_ip,
            ipaddr=self.worker_ip,
        )

    # We split this into its own function, so that it may be overriden and extended
    def validate(self):
        self.skipped = {}
        self.user = database.find_user_by_api_key(self.args["apikey"])
        if not self.user:
            raise e.InvalidAPIKey("prompt pop")
        if self.user.deleted:
            raise e.Forbidden(message="This account has been scheduled for deletion and is disabled.", rc="DeletedUser")
        if self.user.flagged:
            raise e.WorkerMaintenance(
                "Your user has been flagged by our community for suspicious activity. Please contact us on discord: https://discord.gg/3DxrhksKzn",
                rc="WorkerFlaggedMaintenance",
            )
        if self.user.is_anon():
            raise e.AnonForbidden(rc="AnonForbiddenWorker")
        self.worker_name = sanitize_string(self.args["name"])
        # The stored name is cut to the column width, so a longer name never matches its own row.
        if len(self.worker_name) > MAX_WORKER_NAME_CHARACTERS:
            raise e.TooLong(
                self.user.get_unique_alias(),
                len(self.worker_name),
                MAX_WORKER_NAME_CHARACTERS,
                "worker name",
                rc="TooLongWorkerName",
            )
        found_worker = self.find_worker_by_name()
        if found_worker is None and database.worker_name_exists(self.worker_name):
            raise e.PolymorphicNameConflict(self.worker_name)
        self.check_ip()
        if found_worker is None:
            colab_search = re.compile(r"colab|tpu|google", re.IGNORECASE)
            cs = colab_search.search(self.worker_name)
            if cs:
                raise e.BadRequest(
                    f"To avoid unwanted attention, please do not use '{cs.group()}' in your worker names.",
                )
            self.check_worker_limits()
            # The profanity checks run a model prediction, so they come after the cheap refusals: a user at a worker
            # limit who keeps popping with new names does not cost a prediction per pop.
            if is_profane(self.worker_name):
                raise e.Profanity(self.user.get_unique_alias(), self.worker_name, "worker name", rc="ProfaneWorkerName")
            if is_profane(self.args.bridge_agent):
                raise e.Profanity(self.user.get_unique_alias(), self.args.bridge_agent, "bridge agent", rc="ProfaneBridgeAgent")
            self.worker = self.register_worker()
            # The registration can return a worker that a concurrent pop registered with its declaration, so the
            # stored declaration of a new worker is read from the caches.
            self.stored_declaration = None
        else:
            self.worker, self.stored_declaration = found_worker
        if self.user != self.worker.user:
            raise e.WrongCredentials(self.user.get_unique_alias(), self.worker_name)

    def find_worker_by_name(self) -> tuple[WorkerTemplate, StoredWorkerDeclaration | None] | None:
        """Return the worker with the pop's name and its stored declaration, or None when no worker has the name.

        This finds the worker alone and returns no stored declaration, so the pop reads it from the caches. A pop whose
        worker type has a stored declaration overrides this to select it with the worker row.
        """
        worker = database.find_worker_by_name(self.worker_name, worker_class=self.worker_class)
        if worker is None:
            return None
        return worker, None

    def check_worker_limits(self):
        """Refuse a new worker when the user is at the invite, worker-count or same-IP limit."""
        worker_count = self.user.count_workers()
        if settings.mode_invite_only() and worker_count >= self.user.worker_invited:
            raise e.WorkerInviteOnly(worker_count)
        # Untrusted users can only have 3 workers
        if not self.user.trusted and worker_count > 3:
            raise e.Forbidden(
                "To avoid abuse, untrusted users can only have up to 3 distinct workers.",
                rc="TooManyWorkers",
            )
        # Trusted users can have up to 20 workers by default unless overriden
        if worker_count > 20 and worker_count > self.user.worker_invited:
            raise e.Forbidden(
                "To avoid abuse, tou cannot onboard more than 20 workers as a trusted user. Please contact us on Discord to adjust.",
                rc="TooManyWorkersTrusted",
            )
        if self.user.exceeding_ipaddr_restrictions(self.worker_ip):
            raise e.TooManySameIPs(self.user.username)

    def register_worker(self):
        """Create the worker for this pop or return the row a concurrent pop created under the same name.

        Clients that run several threads under one worker name could send their first pops together. The per-user lock
        serializes those pops and any other new-worker registrations by the same user, so the limits checked under it
        count every worker the user registered first. Pops by different users take different locks, so their inserts
        can still collide on the unique worker name. The losing pop then gets the response a pop sent after the
        winner's commit would get.
        """
        database.acquire_worker_registration_lock(self.user.id)
        # Looked up again before the limits, so a pop that lost to its own sibling thread is not refused for the
        # worker that sibling just registered.
        worker = database.find_worker_by_name(self.worker_name, worker_class=self.worker_class)
        if worker:
            return worker
        if database.worker_name_exists(self.worker_name):
            raise e.PolymorphicNameConflict(self.worker_name)
        # The collection was loaded before the lock and does not include workers committed since.
        db.session.refresh(self.user, attribute_names=["workers"])
        self.check_worker_limits()
        worker = self.worker_class(
            user_id=self.user.id,
            name=self.worker_name,
        )
        try:
            worker.create()
        except IntegrityError:
            db.session.rollback()
            concurrent_worker = database.find_worker_by_name(self.worker_name, worker_class=self.worker_class)
            if concurrent_worker:
                return concurrent_worker
            if database.worker_name_exists(self.worker_name):
                raise e.PolymorphicNameConflict(self.worker_name) from None
            raise
        return worker

    def check_ip(self):
        ip_timeout = CounterMeasures.retrieve_timeout(self.worker_ip)
        if ip_timeout:
            raise e.TimeoutIP(self.worker_ip, ip_timeout, connect_type="Worker")
        self.safe_ip = True
        if not self.user.is_trustworthy() and not self.user.vpn:
            # is_ip_safe() can make a blocking HTTP call to the external IP checker
            # (up to a 2s timeout) on a cache miss. The preceding lookups
            # (find_user_by_api_key / find_worker_by_name) have opened a read-only
            # transaction, so without this commit the pooled DB connection would be
            # held for the whole HTTP round-trip. On the very hot pop endpoint that
            # is a primary cause of pool exhaustion when the checker slows down.
            # These were reads only and expire_on_commit=False keeps self.user /
            # self.worker usable, so releasing the connection here is safe.
            db.session.commit()
            self.safe_ip = CounterMeasures.is_ip_safe(self.worker_ip)
            if self.safe_ip is None:
                raise e.TooManyNewIPs(self.worker_ip)
            if self.safe_ip is False:
                # Outside of a raid, we allow 1 worker in unsafe IPs from untrusted users.
                # They will have to explicitly request it via discord
                # EDIT # Below line commented for now, which means we do not allow
                # any untrusted workers at all from untrusted users
                # if not raid.active and database.count_workers_in_ipaddr(self.worker_ip) == 0:
                #     self.safe_ip = True
                # if a raid is ongoing, we do not inform the suspicious IPs we detected them
                if not self.safe_ip and not settings.mode_raid():
                    raise e.UnsafeIP(self.worker_ip)


class JobSubmitTemplate(Resource):
    gentype = "template"

    def post(self):
        t0 = time.monotonic()
        outcome = "accepted"
        with pyroscope_tag(endpoint="job_submit"), logfire.span("horde.job_submit"):
            try:
                self.validate()
            except e.DuplicateGen:
                outcome = "already_submitted"
                raise
            except e.AbortedGen:
                outcome = "faulted"
                raise
            except Exception:
                outcome = "error"
                raise
            finally:
                submit_duration.record(time.monotonic() - t0, {"horde.outcome": outcome, "horde.gentype": self.gentype})
            if getattr(self.args, "state", None) == "censored":
                outcome = "censored"
            elif getattr(self.args, "state", None) == "faulted":
                outcome = "faulted"
            submit_kudos.record(self.kudos, {"horde.outcome": outcome, "horde.gentype": self.gentype})
            submit_outcomes.add(1, {"horde.outcome": outcome, "horde.gentype": self.gentype})
            logfire.info(
                "horde.job_submit.done",
                procgen_id=str(self.procgen.id),
                kudos_reward=self.kudos,
                outcome=outcome,
                **self.get_submission_log_details(),
            )
        return ({"reward": self.kudos}, 200)

    def get_progen(self):
        """Set to its own function to it can be overwritten depending on the class"""
        return database.get_progen_by_id(self.args["id"])

    def set_generation(self):
        """Set to its own function to it can be overwritten depending on the class"""
        submitted_things = self.get_submitted_things_count()
        gen_metadata = getattr(self.args, "gen_metadata", None)
        kwargs: dict[str, object] = {
            "generation": self.args["generation"],
            "things_per_sec": stats.calculate_things_per_sec(things=submitted_things, start_time=self.procgen.start_time),
            "submitted_things": submitted_things,
            "seed": self.args.seed,
            "state": self.args.state,
        }
        if gen_metadata is not None:
            kwargs["gen_metadata"] = gen_metadata
        kwargs.update(self.get_submission_details())
        self.kudos = self.procgen.set_generation(**kwargs)

    def get_submission_log_details(self) -> dict[str, object]:
        """Return what a gentype adds to the submit's ``horde.job_submit.done`` log record.

        Returns:
            dict: Extra log attributes; none by default.
        """
        return {}

    def get_submitted_things_count(self) -> int:
        """Return the things count of the submitted generation, which is the worker's speed sample.

        Returns:
            int: The generation's count of the submitted ``generation``.
        """
        things_count: int = self.procgen.get_things_count(self.args["generation"])
        return things_count

    def get_submission_details(self):
        """Return what a gentype's submission carries beyond the shared fields, passed on to ``set_generation``.

        Returns:
            dict: Extra keyword arguments for the generation's ``set_generation``; none by default.
        """
        return {}

    def validate(self):
        t = time.monotonic()
        with logfire.span("horde.submit.get_progen"):
            self.procgen = self.get_progen()
        submit_get_progen_duration.record(time.monotonic() - t, {"horde.gentype": self.gentype})
        if not self.procgen:
            raise e.InvalidJobID(self.args["id"])
        t = time.monotonic()
        self.user = database.find_user_by_api_key(self.args["apikey"])
        submit_find_user_duration.record(time.monotonic() - t, {"horde.gentype": self.gentype})
        if not self.user:
            raise e.InvalidAPIKey("worker submit:" + self.args["name"])
        if self.user != self.procgen.worker.user:
            raise e.WrongCredentials(self.user.get_unique_alias(), self.procgen.worker.name)
        t = time.monotonic()
        with logfire.span("horde.submit.set_generation", procgen_id=str(self.procgen.id)):
            self.set_generation()
        submit_set_gen_duration.record(time.monotonic() - t, {"horde.gentype": self.gentype})
        if self.kudos == 0 and not self.procgen.worker.maintenance:
            raise e.DuplicateGen(self.procgen.worker.name, self.args["id"])
        if self.kudos == -1:
            # We don't want to report an error when they sent a faulted request themselves
            if self.args.state == "faulted":
                self.kudos = 0
            else:
                raise e.AbortedGen(self.procgen.worker.name, self.args["id"], self.procgen.job_ttl)
        if self.args.gen_metadata and len(self.args.gen_metadata) > 50:
            raise e.BadRequest("Too many metadata fields. Max is 50.")


class TransferKudos(Resource):
    parser = reqparse.RequestParser()
    parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The sending user's API key.",
        location="headers",
    )
    parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    parser.add_argument(
        "username",
        type=str,
        required=True,
        help="The user or shared key ID which will receive the kudos.",
        location="json",
    )
    parser.add_argument(
        "amount",
        type=int,
        required=False,
        default=100,
        help="The amount of kudos to transfer.",
        location="json",
    )
    parser.add_argument(
        "Idempotency-Key",
        type=str,
        required=False,
        location="headers",
        help="Optional retry key. Repeated successful transfers with the same key are applied once. "
        "A key is honored for the online retention window (30 days by default); a retry after that creates a new transfer.",
    )

    decorators = [
        limiter.limit("1/second", key_func=lim.get_request_api_key),
        limiter.limit(
            limit_value=lim.get_request_90hour_limit_per_ip,
            key_func=lim.get_request_api_key,
        ),
    ]

    @api.expect(parser)
    @api.marshal_with(models.response_model_kudos_transfer, code=200, description="Kudos Transferred")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    def post(self):
        """Transfer Kudos to another registed user"""
        self.args = self.parser.parse_args()
        user = database.find_user_by_api_key(self.args["apikey"])
        if not user:
            raise e.InvalidAPIKey("kudos transfer to: " + self.args["username"])
        record_account_link(user, get_remoteaddr(), commit=True)
        ret = database.transfer_kudos_from_apikey_to_username(
            self.args["apikey"],
            self.args["username"],
            self.args["amount"],
            idempotency_key=self.args["Idempotency-Key"],
        )
        kudos = ret[0]
        error = ret[1]
        if error != "OK":
            raise e.KudosValidationError(user.get_unique_alias(), error, rc=ret[2])
        return ({"transferred": kudos}, 200)


class AwardKudos(Resource):
    parser = reqparse.RequestParser()
    parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The sending user's API key.",
        location="headers",
    )
    parser.add_argument(
        "username",
        type=str,
        required=True,
        help="The user ID which will receive the kudos.",
        location="json",
    )
    parser.add_argument(
        "amount",
        type=int,
        required=False,
        default=100,
        help="The amount of kudos to award.",
        location="json",
    )

    @api.expect(parser)
    @api.marshal_with(models.response_model_kudos_award, code=200, description="Kudos Awarded")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def post(self):
        """Awards Kudos to registed user.
        This API can only be used through privileged access.
        """
        self.args = self.parser.parse_args()
        user = database.find_user_by_api_key(self.args["apikey"])
        if not user:
            raise e.InvalidAPIKey("kudos transfer to: " + self.args["username"])
        if user.deleted:
            raise e.Forbidden(message="This account has been scheduled for deletion and is disabled.", rc="DeletedUser")
        if user.id not in {1}:
            raise e.NotPrivileged(
                user.get_unique_alias(),
                "Only special people can award kudos. Now you're very special as well, just not the right kind.",
                "AwardKudos",
                rc="NotAllowedAwards",
            )
        dest_user = database.find_user_by_username(self.args["username"])
        if not dest_user:
            raise e.KudosValidationError(user.get_unique_alias(), "Invalid target username.", "award", rc="InvalidAwardUsername")
        if dest_user.is_anon():
            raise e.KudosValidationError(user.get_unique_alias(), "Cannot award anon. No go.", "award", rc="KudosAwardToAnon")
        # if dest_user.is_suspicious():
        #     return([0,'Target user is rejected.'])
        if dest_user.flagged:
            return [0, "Target user is rejected."]
        dest_user.modify_kudos(self.args.amount, "awarded", entry_type=KudosEntryType.AWARD)
        return ({"awarded": self.args.amount}, 200)


def _resolve_worker_list_view(api_key: str | None, *, refuse_unknown_key: bool) -> WorkerListView:
    """Return the moderator view for a moderator's key, and the public view for any other caller.

    Args:
        api_key: The ``apikey`` header, or None when the request does not include one.
        refuse_unknown_key: Whether to refuse a key that does not match any account. The full list accepts such a key
            and returns the public view. The paged list refuses it, so a moderator with a mistyped key gets an error
            instead of the public view.

    Returns:
        The caller's view.

    Raises:
        e.InvalidAPIKey: ``refuse_unknown_key`` is set and the key does not match any account.
    """
    if not api_key:
        return WorkerListView.PUBLIC
    caller = database.find_user_by_api_key(api_key)
    if caller is None:
        if refuse_unknown_key:
            raise e.InvalidAPIKey("GET WorkersPage")
        return WorkerListView.PUBLIC
    if caller.moderator:
        return WorkerListView.MODERATOR
    return WorkerListView.PUBLIC


class WorkerListEndpoint(StrEnum):
    """Represent the worker list endpoints, which are the values of the ``horde.workers.list.endpoint`` metric label."""

    FULL = "full"
    """``GET /v2/workers``, every active worker in one response."""
    PAGE = "page"
    """``GET /v2/workers/page``, one bounded page of the registered workers."""
    MINE = "mine"
    """``GET /v2/workers/mine``, one bounded page of the caller's workers."""


def _record_worker_list_read(
    *,
    endpoint: WorkerListEndpoint,
    view: WorkerListView,
    sort: str,
    filter_names: list[str],
    continued: bool,
    row_count: int,
) -> None:
    """Count one worker list read and record its row count.

    Every label value comes from a fixed set, so the number of metric series stays bounded whatever values a client
    sends.
    """
    metrics.worker_list_reads.add(
        1,
        {
            "horde.workers.list.endpoint": endpoint.value,
            "horde.workers.list.view": view.value,
            "horde.workers.list.sort": sort,
            "horde.workers.list.filters": ",".join(filter_names) or "none",
            "horde.workers.list.continued": str(continued).lower(),
        },
    )
    metrics.worker_list_rows.record(row_count, {"horde.workers.list.endpoint": endpoint.value})


def _worker_list_unavailable_response(
    *,
    endpoint: WorkerListEndpoint,
    view: WorkerListView,
    reason: metrics.WorkerListUnavailableReason,
    detail: str,
) -> Response:
    """Count one refused worker page by endpoint and reason, log it, and return its 503 response with a ``Retry-After``.

    The refusal is returned instead of raised, so Flask-RESTX does not log it as an exception with a traceback (see
    ``e.WorkerListUnavailable``). ``e.handle_worker_list_unavailable`` logs it at debug level and limits the warnings
    to one per reason in each interval.

    Args:
        endpoint: The endpoint that refused the page.
        view: The caller's view, for the log line.
        reason: Why the page was refused.
        detail: What failed, for the log line.
    """
    metrics.worker_list_unavailable.add(
        1,
        {"horde.workers.list.endpoint": endpoint.value, "horde.workers.list.reason": reason.value},
    )
    refusal = e.WorkerListUnavailable(
        f"{reason.value} on the {endpoint.value} worker list in the {view.value} view: {detail}",
        reason=reason,
    )
    return e.worker_list_unavailable_response(refusal)


PRIVATE_WORKER_LIST_CACHE_CONTROL: str = "private, no-store"
"""The ``Cache-Control`` of moderator and owner worker lists.

Their rows include worker IP addresses and contacts, so shared and browser caches must not store them.
"""
PUBLIC_WORKER_PAGE_CACHE_CONTROL: str = "public, max-age=15"
"""The ``Cache-Control`` of a public worker page.

The rows and their order are already seconds to a minute old when they are read, so a cache that keeps a page for 15
seconds adds little staleness. A shared cache in front of the horde stores a page only when it is configured to cache
API responses, so the header does not bound the load on the server. ``WORKER_PAGE_FLEET_RATE_LIMIT`` does.
"""


def _worker_list_response_headers(view: WorkerListView) -> dict[str, str]:
    """Return the response headers of the full worker list in ``view``. The public list does not set a cache policy."""
    if view is WorkerListView.PUBLIC:
        return {}
    return {"Cache-Control": PRIVATE_WORKER_LIST_CACHE_CONTROL}


class Workers(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help="A Moderator API key.",
        location="headers",
    )
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    get_parser.add_argument(
        "type",
        required=False,
        default=None,
        type=str,
        help="Filter the workers by type (image, text or interrogation).",
        location="args",
    )

    get_parser.add_argument(
        "name",
        required=False,
        default=None,
        type=str,
        help="Find a worker by name (case insensitive).",
        location="args",
    )

    @api.expect(get_parser)
    @logger.catch(reraise=True)
    @api.marshal_with(
        models.response_model_worker_details,
        code=200,
        description="Workers List",
        as_list=True,
        skip_none=True,
    )
    def get(self):
        """A List with the details of all active workers

        This list contains only the workers that checked in within the last 5 minutes. To page through every
        registered worker, active or inactive, use /v2/workers/page.
        """
        self.args = self.get_parser.parse_args()
        view = _resolve_worker_list_view(self.args.apikey, refuse_unknown_key=False)
        return (self.retrieve_workers_details(view), 200, _worker_list_response_headers(view))

    @logger.catch(reraise=True)
    def retrieve_workers_details(self, view: WorkerListView) -> list[dict[str, Any]]:
        """Return the details rows of the active workers in ``view``, narrowed by ``name`` or ``type``."""
        workers = self.parse_worker_by_query(database.read_worker_list_snapshot(view))
        applied_filter_names = [filter_name for filter_name in ("name", "type") if self.args.get(filter_name)]
        _record_worker_list_read(
            endpoint=WorkerListEndpoint.FULL,
            view=view,
            sort="none",
            # parse_worker_by_query applies only the first of name and type, so only that filter is counted.
            filter_names=applied_filter_names[:1],
            continued=False,
            row_count=len(workers),
        )
        return workers

    def parse_worker_by_query(self, workers_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return the rows matching ``name`` (case insensitive), or else ``type``, or every row when neither is set."""
        if self.args.name:
            return [worker for worker in workers_list if worker["name"].lower() == self.args.name.lower()]
        if self.args.type:
            return [worker for worker in workers_list if worker["type"] == self.args.type]
        return workers_list


WORKER_PAGE_FLEET_RATE_LIMIT: str = "2000/minute"
"""The most requests that ``GET /v2/workers/page`` and ``GET /v2/workers/mine`` serve together each minute, from all
addresses.

Each page runs one statement against the database and one read of the row store in Redis. The per-address limit does
not bound the total when many addresses send requests, so this limit caps the load that the paged lists can put on the
database and Redis, at about 33 pages a second.
"""
WORKER_PAGE_FLEET_RATE_LIMIT_SCOPE: str = "worker_pages"
"""The scope of the fleet-wide limit, which both paged lists count against."""


def _worker_page_fleet_rate_limit_key() -> str:
    """Return the same rate limit key for every request, so the fleet-wide limit counts every caller together."""
    return WORKER_PAGE_FLEET_RATE_LIMIT_SCOPE


worker_page_fleet_rate_limit = limiter.shared_limit(
    # flask-limiter calls a callable limit on each request. The lambda therefore reads the module constant at request
    # time, so a test can lower the limit by patching the constant.
    lambda: WORKER_PAGE_FLEET_RATE_LIMIT,
    scope=WORKER_PAGE_FLEET_RATE_LIMIT_SCOPE,
    key_func=_worker_page_fleet_rate_limit_key,
)
"""The limit shared by both paged worker lists. A request refused by it receives the limiter's 429."""


def _worker_page_parser() -> reqparse.RequestParser:
    """Create the parser of the arguments shared by every paged worker list."""
    parser = reqparse.RequestParser()
    parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    parser.add_argument(
        "limit",
        type=int,
        default=WorkerPageLimits.DEFAULT_LIMIT,
        required=False,
        help=f"Workers per page (1-{WorkerPageLimits.MAX_LIMIT}). A value outside the range is refused with InvalidWorkerListLimit.",
        location="args",
    )
    parser.add_argument(
        "cursor",
        type=str,
        required=False,
        help=(
            "The next_cursor of the previous page. Omit for the first page. Send it with the same sort and filters as "
            "the page that returned it. A cursor issued for another sort, other filters or another API key is refused "
            "with InvalidWorkerListCursor."
        ),
        location="args",
    )
    parser.add_argument(
        "type",
        choices=["image", "text", "interrogation"],
        required=False,
        help="Only workers of this type.",
        location="args",
    )
    parser.add_argument(
        "model",
        type=str,
        required=False,
        help="Only workers advertising this exact model name.",
        location="args",
    )
    parser.add_argument(
        "team_id",
        type=str,
        required=False,
        help="Only workers in the team with this ID. A value that is not a UUID is refused with InvalidWorkerListFilter.",
        location="args",
    )
    parser.add_argument(
        "name_contains",
        type=str,
        required=False,
        help=f"Only workers whose name contains this text, ignoring case. At most {WorkerPageLimits.MAX_NAME_QUERY_CHARACTERS} characters.",
        location="args",
    )
    parser.add_argument(
        "online",
        type=inputs.boolean,
        required=False,
        help="Only workers that are online (true) or offline (false), as of the last few seconds.",
        location="args",
    )
    parser.add_argument(
        "sort",
        choices=list(WorkerListSort),
        default=DEFAULT_WORKER_LIST_SORT,
        required=False,
        help="Page order. 'name' sorts ascending, and 'uptime', 'requests_fulfilled' and 'kudos_rewards' sort descending.",
        location="args",
    )
    return parser


class WorkerPageResource(Resource):
    """Hold the argument checks and the response body shared by the paged worker lists.

    A page is read without loading any worker. One statement returns the page's worker IDs, the next cursor and the
    total from ``worker_list_entries``, and one ``HMGET`` returns the stored JSON row of each ID in the caller's view.
    The response body joins those bytes without parsing them.

    Subclass Integration:
        A subclass sets ``get_parser`` from ``_worker_page_parser()``, calls ``parse_page_request()`` first, resolves
        the caller's view, and returns the result of ``page_response()``. The cursor is parsed in ``page_response()``,
        because it is tied to the view and the account.
    """

    args: ParseResult

    def parse_page_request(self) -> tuple[WorkerListSort, WorkerPageFilters]:
        """Parse the order and the filters of a page request, and check the limit.

        Returns:
            The order and the filters.

        Raises:
            e.BadRequest: The limit or a filter is not valid.
        """
        sort = WorkerListSort(self.args.sort)
        filters = self._parse_filters()
        if not 1 <= self.args.limit <= WorkerPageLimits.MAX_LIMIT:
            raise e.BadRequest(f"limit must be between 1 and {WorkerPageLimits.MAX_LIMIT}", rc="InvalidWorkerListLimit")
        return sort, filters

    def _parse_cursor(self, sort: WorkerListSort, walk_key: str) -> WorkerPageCursor | None:
        """Parse the ``cursor`` argument, or return None for the first page.

        Raises:
            e.BadRequest: The cursor is malformed, or was issued for another sort order or another walk.
        """
        if not self.args.cursor:
            return None
        try:
            return WorkerPageCursor.decode(self.args.cursor, expected_sort=sort, expected_walk_key=walk_key)
        except InvalidWorkerCursorError as err:
            raise e.BadRequest(str(err), rc="InvalidWorkerListCursor") from err

    def _parse_filters(self) -> WorkerPageFilters:
        """Parse the filter arguments. A blank text filter does not narrow the list.

        Raises:
            e.BadRequest: ``team_id`` is not a UUID, ``owner_id`` is negative or ``name_contains`` is too long.
        """
        team_id = (self.args.team_id or "").strip() or None
        if team_id is not None:
            try:
                team_id = str(uuid.UUID(team_id))
            except ValueError as err:
                raise e.BadRequest("team_id must be a UUID", rc="InvalidWorkerListFilter") from err
        owner_id = self.args.get("owner_id")
        if owner_id is not None and owner_id < 0:
            raise e.BadRequest("owner_id must not be negative", rc="InvalidWorkerListFilter")
        name_contains = (self.args.name_contains or "").strip() or None
        if name_contains is not None and len(name_contains) > WorkerPageLimits.MAX_NAME_QUERY_CHARACTERS:
            raise e.BadRequest(
                f"name_contains must be at most {WorkerPageLimits.MAX_NAME_QUERY_CHARACTERS} characters",
                rc="InvalidWorkerListFilter",
            )
        return WorkerPageFilters(
            worker_type=self.args.type,
            model=(self.args.model or "").strip() or None,
            team_id=team_id,
            owner_id=owner_id,
            name_contains=name_contains,
            online=self.args.get("online"),
        )

    def page_response(
        self,
        *,
        endpoint: WorkerListEndpoint,
        view: WorkerListView,
        sort: WorkerListSort,
        filters: WorkerPageFilters,
        account_id: int | None = None,
    ) -> Response:
        """Return the response of one page of registered workers in ``view`` and count the read.

        A worker ID returned by the page query without a stored row is left out of the page, and ``total`` still
        counts it. A page missing too many of its rows is refused instead (see ``page_is_missing_too_many_rows``).

        When Redis cannot be reached or the row store lacks too many of the page's rows, the response is the 503
        refusal of ``_worker_list_unavailable_response``.

        Args:
            endpoint: The endpoint that serves the page, for the metric label.
            view: The caller's view.
            sort: The order of the page.
            filters: The filters in the request.
            account_id: Only workers of this account, for the owner's list.

        Raises:
            e.BadRequest: The cursor is malformed, or was issued for another sort order or another walk.
        """
        after = self._parse_cursor(sort, filters.walk_key(view.value, account_id))
        if hr.horde_r is None:
            # Without Redis the online filter would not read any active worker IDs and the page would not read any
            # rows, so the page would be wrong rather than incomplete.
            return _worker_list_unavailable_response(
                endpoint=endpoint,
                view=view,
                reason=metrics.WorkerListUnavailableReason.REDIS_NOT_CONNECTED,
                detail="The worker row store is unavailable because Redis is not connected.",
            )
        try:
            active_worker_ids = read_active_worker_ids() if filters.online is not None else None
        except redis.RedisError as err:
            return _worker_list_unavailable_response(
                endpoint=endpoint,
                view=view,
                reason=metrics.WorkerListUnavailableReason.ACTIVE_WORKER_IDS_UNREADABLE,
                detail=f"Reading the active worker IDs failed: {err}",
            )
        registered_page = database.page_registered_workers(
            filters=filters,
            sort=sort,
            limit=self.args.limit,
            after=after,
            view=view,
            account_id=account_id,
            active_worker_ids=active_worker_ids,
        )
        # The rows come from Redis and the body is built from them, so the pooled connection is released before the
        # Redis read.
        db.session.remove()
        try:
            stored_rows = read_worker_rows(view, registered_page.worker_ids)
        except redis.RedisError as err:
            return _worker_list_unavailable_response(
                endpoint=endpoint,
                view=view,
                reason=metrics.WorkerListUnavailableReason.ROWS_UNREADABLE,
                detail=f"Reading the worker rows failed: {err}",
            )
        page_rows = [stored_row for stored_row in stored_rows if stored_row is not None]
        # A worker without a stored row is left out, and the rest of the page is served. A row is missing for a short
        # time when the worker was listed before the worker list job wrote its rows, or after a failed write. When many
        # of the page's rows are missing, the row hash was lost as a whole and is being rebuilt, or the worker list job
        # stopped and the hash expired. A near-empty page would then look like a list with few workers, so the request
        # is refused for a retry (see page_is_missing_too_many_rows).
        missing_row_count = len(registered_page.worker_ids) - len(page_rows)
        if page_is_missing_too_many_rows(len(registered_page.worker_ids), missing_row_count):
            return _worker_list_unavailable_response(
                endpoint=endpoint,
                view=view,
                reason=metrics.WorkerListUnavailableReason.TOO_MANY_ROWS_MISSING,
                detail=f"The row store lacks {missing_row_count} of the {len(registered_page.worker_ids)} rows of the page.",
            )
        _record_worker_list_read(
            endpoint=endpoint,
            view=view,
            sort=sort.value,
            filter_names=filters.applied_names,
            continued=after is not None,
            row_count=len(page_rows),
        )
        next_cursor = registered_page.next_cursor.encode() if registered_page.next_cursor is not None else None
        # The stored rows are already the marshalled JSON of each worker, so they are joined as bytes. The fields are
        # written in the order of response_model_worker_page.
        page_body = b"".join(
            [
                b'{"workers":[',
                b",".join(page_rows),
                b'],"next_cursor":',
                json.dumps(next_cursor).encode(),
                b',"total":',
                str(registered_page.total).encode(),
                b"}",
            ],
        )
        cache_control = PUBLIC_WORKER_PAGE_CACHE_CONTROL if view is WorkerListView.PUBLIC else PRIVATE_WORKER_LIST_CACHE_CONTROL
        return Response(page_body, status=200, mimetype="application/json", headers={"Cache-Control": cache_control})


class WorkersPage(WorkerPageResource):
    """Serve every registered worker, active or inactive, one bounded page at a time.

    Each entry has the same fields as the response of ``GET /v2/workers/{id}`` for that worker, with the same API key.
    """

    decorators = [limiter.limit("90/minute"), worker_page_fleet_rate_limit]

    get_parser = _worker_page_parser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help=(
            "Optional. A moderator's key gets the moderator view, and any other valid key gets the public view. "
            "A key that does not match an account is refused."
        ),
        location="headers",
    )
    get_parser.add_argument(
        "owner_id",
        type=int,
        required=False,
        help=(
            "Only workers owned by this account. A worker is matched only when its owner is visible to the caller. "
            "A negative value is refused with InvalidWorkerListFilter."
        ),
        location="args",
    )

    @api.expect(get_parser)
    @api.response(200, "One page of registered workers", models.response_model_worker_page)
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(429, "Too Many Requests")
    @api.response(503, "Worker List Unavailable", models.response_model_error)
    def get(self) -> Response:
        """One page of every registered worker, active or inactive

        To walk the list, pass each page's next_cursor back with the same sort and filters until next_cursor is null.
        A cursor sent with other filters or another API key is refused with InvalidWorkerListCursor. To change the
        filters, request the first page again. A worker whose sort value changes during a walk, such as an online
        worker gaining uptime, can be skipped or listed twice. Rows and order are read from copies refreshed in the
        background, so a page can be up to a minute old.
        """
        self.args = self.get_parser.parse_args()
        sort, filters = self.parse_page_request()
        view = _resolve_worker_list_view(self.args.apikey, refuse_unknown_key=True)
        return self.page_response(endpoint=WorkerListEndpoint.PAGE, view=view, sort=sort, filters=filters)


class WorkersMine(WorkerPageResource):
    """Serve the caller's workers one bounded page at a time, online or offline, in the owner view."""

    decorators = [limiter.limit("90/minute"), worker_page_fleet_rate_limit]

    get_parser = _worker_page_parser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The API key of the account that owns the workers.",
        location="headers",
    )

    @api.expect(get_parser)
    @api.response(200, "One page of the caller's workers", models.response_model_worker_page)
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(429, "Too Many Requests")
    @api.response(503, "Worker List Unavailable", models.response_model_error)
    def get(self) -> Response:
        """One page of the workers owned by this API key's account, online or offline

        To walk the list, pass each page's next_cursor back with the same sort and filters until next_cursor is null.
        A cursor sent with other filters or another account's key is refused with InvalidWorkerListCursor. A new
        worker, or a worker that changed owner, appears in this list within about a minute.
        """
        self.args = self.get_parser.parse_args()
        sort, filters = self.parse_page_request()
        owner = database.find_user_by_api_key(self.args.apikey)
        if owner is None:
            raise e.InvalidAPIKey("GET WorkersMine")
        return self.page_response(
            endpoint=WorkerListEndpoint.MINE,
            view=WorkerListView.OWNER,
            sort=sort,
            filters=filters,
            account_id=owner.id,
        )


class WorkerSingleBase(Resource):
    DETAILS_CACHE_LIFETIME: timedelta = timedelta(seconds=30)
    """How long Redis keeps a worker's details rows and the ID of its owning account."""

    def get_worker_by_id(self, worker_id):
        cache_exists = True
        details_privilege = 0
        if self.args.apikey:
            admin = database.find_user_by_api_key(self.args["apikey"])
            if admin and admin.moderator:
                details_privilege = 2
            elif admin and self._find_worker_owner_id(worker_id) == admin.id:
                details_privilege = 1
        if not hr.horde_r:
            cache_exists = False
        if details_privilege == 2:
            cache_name = f"cached_worker_{worker_id}_privileged"
            cached_worker = hr.horde_r_get(cache_name)
        elif details_privilege == 1:
            cache_name = f"cached_worker_{worker_id}_owner"
        else:
            cache_name = f"cached_worker_{worker_id}"
        cached_worker = hr.horde_r_get(cache_name)
        if cache_exists and cached_worker:
            worker_details = json.loads(cached_worker)
            for msg in worker_details.get("messages", []):
                msg["created"] = datetime.strptime(msg["created"], "%a, %d %b %Y %H:%M:%S %z")
                msg["expiry"] = datetime.strptime(msg["expiry"], "%a, %d %b %Y %H:%M:%S %z")
        else:
            worker = database.find_worker_by_id(worker_id)
            if not worker:
                raise e.WorkerNotFound(worker_id)
            worker_details = worker.get_details(details_privilege)
            hr.horde_r_setex_json(cache_name, self.DETAILS_CACHE_LIFETIME, worker_details)
        return worker_details

    def _find_worker_owner_id(self, worker_id: str) -> int | None:
        """Return the ID of the account that owns the worker, from Redis when cached.

        A cached details row does not identify its owner, so ownership has its own cache entry. A miss reads the
        single ``user_id`` column instead of loading the worker. An unknown worker is not cached, and the details
        lookup that follows raises ``WorkerNotFound`` for it.

        Args:
            worker_id: The worker's UUID as a string.

        Returns:
            The owning account's ID, or None when no worker has this ID.
        """
        cache_name = f"cached_worker_owner_id_{worker_id}"
        cached_owner_id = hr.horde_r_get(cache_name)
        if cached_owner_id is not None:
            return int(cached_owner_id)
        owner_id = database.find_worker_owner_id(worker_id)
        if owner_id is not None:
            hr.horde_r_setex(cache_name, self.DETAILS_CACHE_LIFETIME, owner_id)
        return owner_id


class WorkerSingleName(WorkerSingleBase):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help=(
            "An API key. The worker owner's key adds owner, messages, ipaddr and contact. "
            "A moderator's key adds those and also paused and suspicious."
        ),
        location="headers",
    )
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_worker_details,
        code=200,
        description="Worker Details",
        skip_none=True,
    )
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Worker Not Found", models.response_model_error)
    def get(self, worker_name=""):
        """Details of a registered worker
        Can retrieve the details of a worker even if inactive
        (A worker is considered inactive if it has not checked in for 5 minutes)
        """
        self.args = self.get_parser.parse_args()
        worker = database.find_worker_id_by_name(worker_name)
        if not worker:
            raise e.WorkerNotFound(worker_name)
        return self.get_worker_by_id(str(worker.id)), 200


class WorkerSingle(WorkerSingleBase):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help=(
            "An API key. The worker owner's key adds owner, messages, ipaddr and contact. "
            "A moderator's key adds those and also paused and suspicious."
        ),
        location="headers",
    )
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_worker_details,
        code=200,
        description="Worker Details",
        skip_none=True,
    )
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Worker Not Found", models.response_model_error)
    def get(self, worker_id=""):
        """Details of a registered worker
        Can retrieve the details of a worker even if inactive
        (A worker is considered inactive if it has not checked in for 5 minutes)
        """
        self.args = self.get_parser.parse_args()
        return self.get_worker_by_id(worker_id), 200

    put_parser = reqparse.RequestParser()
    put_parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The Moderator or Owner API key.",
        location="headers",
    )
    put_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    put_parser.add_argument(
        "maintenance",
        type=bool,
        required=False,
        help="Set to true to put this worker into maintenance.",
        location="json",
    )
    put_parser.add_argument(
        "maintenance_msg",
        type=str,
        required=False,
        help=(
            "if maintenance is True, You can optionally provide a message to be used instead of the default maintenance message, "
            "so that the owner is informed."
        ),
        location="json",
    )
    put_parser.add_argument(
        "paused",
        type=bool,
        required=False,
        help="Set to true to pause this worker.",
        location="json",
    )
    put_parser.add_argument(
        "info",
        type=str,
        required=False,
        help="You can optionally provide a server note which will be seen in the server details. No profanity allowed!",
        location="json",
    )
    put_parser.add_argument(
        "name",
        type=str,
        required=False,
        help="When this is set, it will change the worker's name. No profanity allowed!",
        location="json",
    )
    put_parser.add_argument(
        "team",
        type=str,
        required=False,
        help="The team ID towards which this worker contributes kudos.",
        location="json",
    )

    decorators = [limiter.limit("30/minute", key_func=lim.get_request_path)]

    @api.expect(put_parser, models.input_model_worker_modify, validate=True)
    @api.marshal_with(
        models.response_model_worker_modify,
        code=200,
        description="Modify Worker",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Worker Not Found", models.response_model_error)
    def put(self, worker_id=""):
        f"""Put the worker into maintenance or pause mode
        Maintenance can be set by the owner of the serve or an admin.
        When in maintenance, the worker will receive a 503 request when trying to retrieve new requests.
        Use this to avoid disconnecting your worker in the middle of a generation
        Paused can be set only by the admins of this {horde_title}.
        When in paused mode, the worker will not be given any requests to generate.
        """
        worker = database.find_worker_by_id(worker_id)
        if not worker:
            raise e.WorkerNotFound(worker_id)
        self.args = self.put_parser.parse_args()
        admin = database.find_user_by_api_key(self.args["apikey"])
        if not admin:
            raise e.InvalidAPIKey("User action: " + "PUT WorkerSingle")
        ret_dict = {}
        # Both mods and owners can set the worker to maintenance
        if self.args.maintenance is not None:
            if not admin.moderator and admin != worker.user:
                raise e.NotOwner(admin.get_unique_alias(), worker.name)
            worker.toggle_maintenance(self.args.maintenance, self.args.maintenance_msg)
            ret_dict["maintenance"] = worker.maintenance
        # Only owners can set info notes
        if self.args.info is not None:
            if not admin.moderator and admin != worker.user:
                raise e.NotOwner(admin.get_unique_alias(), worker.name)
            if admin.is_anon():
                raise e.AnonForbidden(rc="AnonForbiddenWorker")
            ret = worker.set_info(self.args.info)
            if ret == "Profanity":
                raise e.Profanity(admin.get_unique_alias(), self.args.info, "worker info", rc="ProfaneWorkerInfo")
            if ret == "Too Long":
                raise e.TooLong(admin.get_unique_alias(), len(self.args.info), 1000, "worker info", rc="TooLongWorkerName")
            ret_dict["info"] = worker.info
        # Only mods can set a worker as paused
        if self.args.paused is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT WorkerSingle")
            worker.toggle_paused(self.args.paused)
            ret_dict["paused"] = worker.paused
        if self.args.name is not None:
            if not admin.moderator and admin != worker.user:
                raise e.NotModerator(admin.get_unique_alias(), "PUT WorkerSingle")
            if admin.is_anon():
                raise e.AnonForbidden(rc="AnonForbiddenWorker")
            ret = worker.set_name(self.args.name)
            if ret == "Profanity":
                raise e.Profanity(self.user.get_unique_alias(), self.args.name, "worker name", rc="ProfaneWorkerName")
            if ret == "Too Long":
                raise e.TooLong(admin.get_unique_alias(), len(self.args.name), 100, "worker name", rc="TooLongWorkerName")
            if ret == "Already Exists":
                raise e.NameAlreadyExists(admin.get_unique_alias(), worker.name, self.args.name, rc="WorkerNameAlreadyExists")
            ret_dict["name"] = worker.name
        if self.args.team is not None:
            if not admin.moderator and admin != worker.user:
                raise e.NotModerator(admin.get_unique_alias(), "PUT WorkerSingle")
            if admin.is_anon():
                raise e.AnonForbidden(rc="AnonForbiddenWorker")
            if self.args.team == "":
                worker.set_team(None)
                ret_dict["team"] = "None"
            else:
                team = find_team_by_id(self.args.team)
                if not team:
                    raise e.TeamNotFound(self.args.team)
                ret = worker.set_team(team)
                ret_dict["team"] = team.name
        if not len(ret_dict):
            raise e.NoValidActions("No worker modification selected!", rc="NoWorkerModSelected")
        mark_worker_rows_dirty([str(worker.id)])
        return (ret_dict, 200)

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help="The Moderator or Owner API key.",
        location="headers",
    )
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(delete_parser)
    @api.marshal_with(models.response_model_deleted_worker, code=200, description="Delete Worker")
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Worker Not Found", models.response_model_error)
    def delete(self, worker_id=""):
        """Delete the worker entry
        This will delete the worker and their statistics. Will not affect the kudos generated by that worker for their owner.
        Only the worker's owner and an admin can use this endpoint.
        This action is unrecoverable!
        """
        worker = database.find_worker_by_id(worker_id)
        if not worker:
            raise e.WorkerNotFound(worker_id)
        self.args = self.delete_parser.parse_args()
        admin = database.find_user_by_api_key(self.args["apikey"])
        if not admin:
            raise e.InvalidAPIKey("User action: " + "PUT WorkerSingle")
        if not admin.moderator and admin != worker.user:
            raise e.NotModerator(admin.get_unique_alias(), "DELETE WorkerSingle")
        if admin.is_anon():
            raise e.AnonForbidden(rc="AnonForbiddenWorker")
        logger.warning(f"{admin.get_unique_alias()} deleted worker: {worker.name}")
        ret_dict = {
            "deleted_id": worker.id,
            "deleted_name": worker.name,
        }
        try:
            worker.delete()
        except (IntegrityError, InvalidRequestError):
            raise e.Locked(
                "Could not delete the worker at this point as it's referenced by a job it completed. Please try again after 20 mins.",
            )
        return (ret_dict, 200)


class Users(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    get_parser.add_argument(
        "page",
        required=False,
        default=1,
        type=int,
        help="Which page of results to return. Each page has 25 users.",
        location="args",
    )
    get_parser.add_argument(
        "sort",
        required=False,
        default="kudos",
        type=str,
        help="How to sort the returned list.",
        location="args",
    )

    decorators = [limiter.limit("90/minute")]

    @cache.cached(timeout=10, query_string=True)
    @api.expect(get_parser)
    @api.marshal_with(models.response_model_user_details, code=200, description="Users List")
    def get(self):  # TODO - Should this be exposed?
        """A List with the details and statistic of all registered users"""
        self.args = self.get_parser.parse_args()
        return (self.retrieve_users_details(), 200)

    @logger.catch(reraise=True)
    def retrieve_users_details(self):
        sort = self.args.sort
        page = self.args.page
        # I don't have 250K users, so might as well return immediately.
        # TODO: Adjust is I ever get more than 250K users >_<
        if page > 10000:
            return []
        if not hr.horde_r:
            return self.get_user_list(sort=sort, page=page)
        cache_name = f"users_cache_{sort}_{page}"
        cached_users = hr.horde_r_get(cache_name)
        if cached_users is None:
            logger.debug(f"No user cache found for sort: {sort} page:{page}")
            users = self.get_user_list(sort=sort, page=page)
            hr.horde_r_setex_json(cache_name, timedelta(seconds=300), users)
            return users
        return json.loads(cached_users)

    def get_user_list(self, sort="kudos", page=1):
        users_ret = []
        if sort not in ["kudos", "age"]:
            sort = "kudos"
        if page < 1:
            page = 1
        for user in database.get_all_users(sort=sort, offset=(page - 1) * 25):
            users_ret.append(user.get_details())
        return users_ret


class UserSingle(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help="The Admin, Mod or Owner API key.",
        location="headers",
    )
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    decorators = [limiter.limit("60/minute", key_func=lim.get_request_path)]

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_user_details,
        code=200,
        description="User Details",
        skip_none=True,
    )
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(404, "User Not Found", models.response_model_error)
    def get(self, user_id=""):
        """Details and statistics about a specific user"""
        if not user_id.isdigit():
            raise e.UserNotFound("Please use only the numerical part of the userID. E.g. the '1' in 'db0#1'")
        self.args = self.get_parser.parse_args()
        details_privilege = 0
        if self.args.apikey:
            resolved_user = database.find_user_by_api_key(self.args["apikey"])
            if not resolved_user:
                raise e.InvalidAPIKey("User action: " + "GET UserSingle")
            if resolved_user.moderator:
                details_privilege = 2
            elif str(resolved_user.id) == str(user_id):
                details_privilege = 1
        cached_user = None
        cache_name = f"cached_user_id_v2_{user_id}_privilege_{details_privilege}"
        if hr.horde_r:
            cached_user = hr.horde_r_get(cache_name)
        if cached_user:
            user_details = json.loads(cached_user)
            if isinstance(user_details.get("monthly_kudos", {}).get("last_received"), str):
                user_details["monthly_kudos"]["last_received"] = datetime.fromisoformat(
                    user_details["monthly_kudos"]["last_received"],
                )
        else:
            user = database.find_user_by_id(user_id)
            if not user:
                raise e.UserNotFound(user_id)
            user_details = user.get_details(details_privilege)
            if hr.horde_r:
                cached_details = user_details.copy()
                if "monthly_kudos" in cached_details:
                    cached_details["monthly_kudos"] = cached_details["monthly_kudos"].copy()
                if user_details.get("monthly_kudos", {}).get("last_received"):
                    cached_details["monthly_kudos"]["last_received"] = cached_details["monthly_kudos"]["last_received"].isoformat()
                hr.horde_r_setex_json(cache_name, timedelta(seconds=30), cached_details)
        return user_details, 200

    parser = reqparse.RequestParser()
    parser.add_argument("apikey", type=str, required=True, help="The Admin API .", location="headers")
    parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    parser.add_argument(
        "kudos",
        type=int,
        required=False,
        help="The amount of kudos to modify (can be negative).",
        location="json",
    )
    parser.add_argument(
        "concurrency",
        type=int,
        required=False,
        help="The amount of concurrent request this user can have.",
        location="json",
    )
    parser.add_argument(
        "usage_multiplier",
        type=float,
        required=False,
        help="The amount by which to multiply the users kudos consumption.",
        location="json",
    )
    parser.add_argument(
        "worker_invited",
        type=int,
        required=False,
        help="Set to the amount of workers this user is allowed to join to the horde when in worker invite-only mode.",
        location="json",
    )
    parser.add_argument(
        "moderator",
        type=bool,
        required=False,
        help="Set to true to Make this user a horde moderator.",
        location="json",
    )
    parser.add_argument(
        "public_workers",
        type=bool,
        required=False,
        help="Set to true to Make this user a display their worker IDs.",
        location="json",
    )
    parser.add_argument(
        "username",
        type=str,
        required=False,
        help="When specified, will change the username. No profanity allowed!",
        location="json",
    )
    parser.add_argument(
        "monthly_kudos",
        type=int,
        required=False,
        help="When specified, will start assigning the user monthly kudos, starting now!",
        location="json",
    )
    parser.add_argument(
        "trusted",
        type=bool,
        required=False,
        help="When set to true,the user and their servers will not be affected by suspicion.",
        location="json",
    )
    parser.add_argument(
        "flagged",
        type=bool,
        required=False,
        help="When set to true, the user cannot tranfer kudos and all their workers are put into permanent maintenance.",
        location="json",
    )
    parser.add_argument(
        "customizer",
        type=bool,
        required=False,
        help=(
            "When set to true, the user will be able to serve custom Stable Diffusion models "
            f"which do not exist in the Official {horde_title} Model Reference."
        ),
        location="json",
    )
    parser.add_argument(
        "vpn",
        type=bool,
        required=False,
        help=(
            "When set to true, the user will be able to onboard workers behind a VPN. "
            "This should be used as a temporary solution until the user is trusted."
        ),
        location="json",
    )
    parser.add_argument("service", type=bool, required=False, location="json")
    parser.add_argument("education", type=bool, required=False, location="json")
    parser.add_argument(
        "special",
        type=bool,
        required=False,
        help="When set to true, the user will be marked as special.",
        location="json",
    )
    parser.add_argument("undelete", type=bool, required=False, location="json")
    parser.add_argument("contact", type=str, required=False, location="json")
    parser.add_argument("admin_comment", type=str, required=False, location="json")
    parser.add_argument("reset_suspicion", type=bool, required=False, location="json")
    parser.add_argument("generate_proxy_passkey", type=bool, required=False, location="json")
    parser.add_argument("proxied_concurrency", type=int, required=False, location="json")

    decorators = [limiter.limit("60/minute", key_func=lim.get_request_path)]  # FIXME: required? #noqa PIE794

    @api.expect(parser, models.input_model_user_details, validate=True)
    @api.marshal_with(
        models.response_model_user_modify,
        code=200,
        description="Modify User",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Worker Not Found", models.response_model_error)
    def put(self, user_id=""):
        """Endpoint for horde admins to perform operations on users"""
        user = database.find_user_by_id(user_id)
        if not user:
            raise e.UserNotFound(user_id)
        self.args = self.parser.parse_args()
        admin = database.find_user_by_api_key(self.args["apikey"])
        if not admin:
            raise e.InvalidAPIKey("Admin action: " + "PUT UserSingle")
        ret_dict = {}
        # Admin Access
        if self.args.kudos is not None:
            if not is_admin(admin):
                raise e.NotAdmin(admin.get_unique_alias(), "PUT UserSingle")
            user.modify_kudos(self.args.kudos, "admin", entry_type=KudosEntryType.ADMIN_ADJUSTMENT)
            from horde.database.kudos_reservations import effective_kudos

            ret_dict["new_kudos"] = float(effective_kudos(user))
        if self.args.monthly_kudos is not None:
            if not is_admin(admin):
                raise e.NotAdmin(admin.get_unique_alias(), "PUT UserSingle")
            user.modify_monthly_kudos(self.args.monthly_kudos)
            ret_dict["monthly_kudos"] = user.monthly_kudos
        if self.args.usage_multiplier is not None:
            if not is_admin(admin):
                raise e.NotAdmin(admin.get_unique_alias(), "PUT UserSingle")
            user.usage_multiplier = self.args.usage_multiplier
            db.session.commit()
            ret_dict["usage_multiplier"] = user.usage_multiplier
        if self.args.moderator is not None:
            if not is_admin(admin):
                raise e.NotAdmin(admin.get_unique_alias(), "PUT UserSingle")
            user.set_moderator(self.args.moderator)
            ret_dict["moderator"] = user.moderator
        # Moderator Access
        if self.args.concurrency is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            user.concurrency = self.args.concurrency
            db.session.commit()
            ret_dict["concurrency"] = user.concurrency
        if self.args.proxied_concurrency is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            # 0 turns the limit off.
            user.proxied_concurrency = self.args.proxied_concurrency or None
            db.session.commit()
            ret_dict["proxied_concurrency"] = self.args.proxied_concurrency
        if self.args.worker_invited is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            user.worker_invited = self.args.worker_invited
            db.session.commit()
            ret_dict["worker_invited"] = user.worker_invited
        if self.args.trusted is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            user.set_trusted(self.args.trusted)
            ret_dict["trusted"] = user.trusted
        if self.args.flagged is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            user.set_flagged(self.args.flagged)
            ret_dict["flagged"] = user.flagged
        if self.args.customizer is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            user.set_customizer(self.args.customizer)
            ret_dict["customizer"] = user.customizer
        if self.args.vpn is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            user.set_vpn(self.args.vpn)
            ret_dict["vpn"] = user.vpn
        if self.args.service is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            user.set_service(self.args.service)
            ret_dict["service"] = user.service
        if self.args.education is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            if self.args.concurrency is None and self.args.education is True and user.concurrency < 200:
                user.concurrency = 200
                ret_dict["concurrency"] = user.concurrency
                # The commit() will happen in set_education()
            if self.args.concurrency is None and self.args.education is False and user.concurrency == 200:
                user.concurrency = 30
                ret_dict["concurrency"] = user.concurrency
                # The commit() will happen in set_education()
            user.set_education(self.args.education)
            ret_dict["education"] = user.education
        if self.args.special is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            user.set_special(self.args.special)
            ret_dict["special"] = user.special
        if self.args.reset_suspicion is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            user.reset_suspicion()
            ret_dict["new_suspicion"] = user.get_suspicion()
        if self.args.admin_comment is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            if admin.is_anon():
                raise e.AnonForbidden(rc="AnonForbiddenUserMod")
            ret = user.set_admin_comment(self.args.admin_comment)
            if ret == "Profanity":
                raise e.Profanity(
                    admin.get_unique_alias(),
                    self.args.admin_comment,
                    "user admin_comment",
                    rc="ProfaneAdminComment",
                )
            ret_dict["admin_comment"] = user.admin_comment
        # User Access
        if self.args.public_workers is not None:
            if not admin.moderator and admin != user:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            if admin.is_anon():
                raise e.AnonForbidden(rc="AnonForbiddenUserMod")
            user.set_public_workers(self.args.public_workers)
            ret_dict["public_workers"] = user.public_workers
        if self.args.username is not None:
            if not admin.moderator and admin != user:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            if admin.is_anon():
                raise e.AnonForbidden(rc="AnonForbiddenUserMod")
            ret = user.set_username(self.args.username)
            if ret == "Profanity":
                raise e.Profanity(admin.get_unique_alias(), self.args.username, "username", rc="ProfaneUserName")
            if ret == "Too Long":
                raise e.TooLong(admin.get_unique_alias(), len(self.args.username), 30, "username", rc="TooLongUserName")
            ret_dict["username"] = user.username
        if self.args.contact is not None:
            if not admin.moderator and admin != user:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            if admin.is_anon():
                raise e.AnonForbidden(rc="AnonForbiddenUserMod")
            ret = user.set_contact(self.args.contact)
            if ret == "Profanity":
                raise e.Profanity(admin.get_unique_alias(), self.args.contact, "user contact", rc="ProfaneUserContact")
            ret_dict["contact"] = user.contact
        # A replaced passkey cannot be recovered, so an explicit false leaves it in place.
        if self.args.generate_proxy_passkey:
            if not admin.moderator and admin != user:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            if not user.service:
                raise e.Forbidden("Only Service Accounts can have a proxy passkey", rc="NonServiceForbidden")
            user.generate_proxy_passkey()
            ret_dict["proxy_passkey"] = user.proxy_passkey
        if self.args.undelete is not None:
            if not admin.moderator and admin != user:
                raise e.NotModerator(admin.get_unique_alias(), "PUT UserSingle")
            if not user.deleted:
                raise e.BadRequest("User is not deleted, cannot undelete!", rc="UserNotDeleted")
            user.set_deleted(False)
            ret_dict["undeleted"] = True
        if not len(ret_dict):
            raise e.NoValidActions("No usermod operations selected!", rc="NoUserModSelected")
        user.refresh_cache()
        # Several user fields appear in each worker's details row (trusted, flagged, owner alias, contact, public
        # workers), so every worker of the user is rewritten.
        mark_worker_rows_dirty(database.get_worker_ids_of_user(user.id))
        return (ret_dict, 200)

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    delete_parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The Moderator or User API key.",
        location="headers",
    )

    @api.expect(delete_parser)
    @api.marshal_with(models.response_model_simple_response, code=200, description="Delete Team")
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "User Not Found", models.response_model_error)
    def delete(self, user_id=""):
        """Delete the user entry
        Only the user or a horde moderator can use this endpoint.
        A deleted user will initially be hidden and cannot be used anymore
        After a month of being set as deleted, the same request will wipe the user permanently this action is then irreversible!
        """
        if not user_id.isdigit():
            raise e.UserNotFound("Please use only the numerical part of the userID. E.g. the '1' in 'db0#1'")
        self.args = self.get_parser.parse_args()
        if self.args.apikey:
            requesting_user = database.find_user_by_api_key(self.args["apikey"])
            if not requesting_user:
                raise e.InvalidAPIKey("User action: " + "DELETE UserSingle")
        user = database.find_user_by_id(user_id)
        if not user:
            raise e.UserNotFound(user_id)
        if requesting_user.is_anon():
            raise e.AnonForbidden(rc="AnonForbiddenUserMod")
        if user.moderator:
            raise e.Forbidden(
                "You cannot delete a user that is a moderator. Please contact an admin.",
                rc="CannotDeleteMod",
            )
        if not requesting_user.moderator and requesting_user.id != user.id:
            raise e.Forbidden("Only the user themselves or a moderator can delete a user", rc="NotUserOrMod")
        if user.deleted:
            if user.last_active > datetime.now() - timedelta(days=30):
                raise e.Forbidden(
                    "You cannot permanently wipe a user that was active in the last 30 days. "
                    f"Try again after {user.last_active + timedelta(days=30)}",
                    rc="CannotWipeActiveUser",
                )
            # If the user is already deleted, we will delete them permanently
            logger.warning(f"{requesting_user.get_unique_alias()} permanently wiped user: {user.get_unique_alias()}")
            user.wipe()
            return ({"message": "OK"}, 200)
        else:
            logger.warning(f"{requesting_user.get_unique_alias()} marked user as deleted: {user.get_unique_alias()}")
            user.set_deleted(True)
            return ({"message": "OK"}, 200)


REDACTED_API_KEY = "(redacted)"
"""The text used in place of the supplied key in the not-found error of the lookup by API key.

The error's message and log line quote the value they are given. A suspended shared key can be reactivated, so the
key itself is kept out of both, and every refused key gets the same response.
"""


class FindUser(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help="User API key we're looking for.",
        location="headers",
    )
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_user_details,
        code=200,
        description="Worker Details",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(404, "User Not Found", models.response_model_error)
    def get(self):
        """Lookup user details based on their API key
        This can be used to verify a user exists
        """
        self.args = self.get_parser.parse_args()
        if not self.args.apikey:
            raise e.InvalidAPIKey("GET FindUser")
        cached_user = None
        cache_name = get_apikey_lookup_cache_name(hash_api_key(self.args.apikey))
        if hr.horde_r:
            cached_user = hr.horde_r_get(cache_name)
        if cached_user:
            return (json.loads(cached_user), 200)
        sharedkey = database.find_sharedkey(self.args.apikey)
        if sharedkey is not None:
            # A lookup with a shared key is not cached, so a key that is suspended or expires stops resolving at once.
            return (self.get_sharedkey_lookup_details(sharedkey), 200)
        user = database.find_user_by_api_key(self.args.apikey)
        if not user:
            raise e.UserNotFound(REDACTED_API_KEY, "api_key")
        user_details = user.get_details(1)
        user_details["credential_type"] = CredentialType.API_KEY.value
        if hr.horde_r:
            hr.horde_r_setex_json(cache_name, timedelta(seconds=30), user_details)
        return (user_details, 200)

    def get_sharedkey_lookup_details(self, sharedkey: UserSharedKey) -> dict[str, Any]:
        """Return the account details shown for a lookup made with a shared key.

        The details are the public details of the key's owner. The owner's roles are reported as not held, so a
        client that authorizes a caller from these details does not give the key's holder the owner's standing.

        Args:
            sharedkey: The shared key used for the lookup.

        Returns:
            The owner's public details, marked as a shared key lookup.

        Raises:
            UserNotFound: The key is suspended or has expired. A key without kudos is still found, because it can be
                refilled.
        """
        key_is_in_service = sharedkey.get_status() is SharedKeyStatus.ACTIVE and not sharedkey.is_expired()
        if not key_is_in_service:
            raise e.UserNotFound(REDACTED_API_KEY, "api_key")
        user_details = sharedkey.user.get_details(0)
        for cleared_role in SHAREDKEY_LOOKUP_CLEARED_ROLES:
            user_details[cleared_role.value] = False
        sharedkey_label = "Shared Key" if sharedkey.name is None else f"Shared Key: {sharedkey.name}"
        user_details["username"] = f"{user_details['username']} ({sharedkey_label})"
        user_details["credential_type"] = CredentialType.SHARED_KEY.value
        return user_details


class Models(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    # TODO: Remove the default "image" once all UIs have updated
    get_parser.add_argument(
        "type",
        required=False,
        default="image",
        type=str,
        help="Filter the models by type (image or text).",
        location="args",
    )
    get_parser.add_argument(
        "min_count",
        required=False,
        default=None,
        type=int,
        help="Filter only models that have at least this amount of threads serving.",
        location="args",
    )
    get_parser.add_argument(
        "max_count",
        required=False,
        default=None,
        type=int,
        help="Filter the models that have at most this amount of threads serving.",
        location="args",
    )
    get_parser.add_argument(
        "model_state",
        required=False,
        default="all",
        type=str,
        help=(
            "If 'known', only show stats for known models in the model reference. "
            "If 'custom' only show stats for custom models. "
            "If 'all' shows stats for all models."
        ),
        location="args",
    )
    get_parser.add_argument(
        "chat",
        required=False,
        default=False,
        type=inputs.boolean,
        help=(
            "With type=text, only list models at least one online worker serves chat jobs with, each with a 'chat' "
            "object holding what those workers declare."
        ),
        location="args",
    )

    @cache.cached(timeout=2, query_string=True)
    @api.expect(get_parser)
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(200, "List All Active Models", [models.response_model_active_model_chat])
    def get(self):
        """Returns a list of models active currently in this horde.
        With type=text and chat=true, only the text models that at least one online worker serves chat jobs with
        are listed, each with a 'chat' object; without chat=true no entry carries that key.
        """
        self.args = self.get_parser.parse_args()
        if self.args.model_state not in ["known", "custom", "all"]:
            raise e.BadRequest("'model_state' needs to be one of ['known', 'custom', 'all']")
        if self.args.chat and self.args.type != "text":
            raise e.BadRequest("'chat' can only be set together with type=text.")
        models_ret = database.retrieve_available_models(
            model_type=self.args.type,
            min_count=self.args.min_count,
            max_count=self.args.max_count,
            model_state=self.args.model_state,
        )
        response_model = models.response_model_active_model
        if self.args.chat:
            models_ret = self.add_chat_offers(models_ret)
            response_model = models.response_model_active_model_chat
        # marshal_with marshals each entry of a list it is given, so the list needs no flag of its own.
        return marshal_with(response_model)(lambda: (models_ret, 200))()

    @staticmethod
    def add_chat_offers(models_ret):
        """Return the text models that online chat workers serve, each with what those workers declare.

        Args:
            models_ret (list[dict]): The text model entries, after the request's filters.

        Returns:
            list[dict]: The entries of the models at least one online chat worker serves, each with a ``chat`` key.
        """
        chat_model_offers = text_database.get_chat_model_offers()
        chat_models_ret = []
        for model_entry in models_ret:
            chat_model_offer = chat_model_offers.get(model_entry["name"])
            if chat_model_offer is None:
                continue
            created = None
            if chat_model_offer.created is not None:
                created = int(chat_model_offer.created.replace(tzinfo=UTC).timestamp())
            chat_models_ret.append(
                {
                    **model_entry,
                    "chat": {
                        "workers": chat_model_offer.worker_count,
                        "max_context_length": chat_model_offer.max_context_length,
                        "max_length": chat_model_offer.max_length,
                        "features": list(chat_model_offer.features),
                        "created": created,
                    },
                },
            )
        return chat_models_ret


class ModelSingle(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @logger.catch(reraise=True)
    @cache.cached(timeout=1)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_active_model,
        code=200,
        description="Lists specific model stats",
        as_list=True,
    )
    def get(self, model_name="stable_diffusion"):
        """Returns all the statistics of a specific model in this horde"""
        self.args = self.get_parser.parse_args()
        models_ret = database.get_available_models(model_name)
        return (models_ret, 200)


class HordeLoad(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @logger.catch(reraise=True)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_horde_performance,
        code=200,
        description=f"{horde_title} Performance",
    )
    def get(self):
        """Details about the current performance of this Horde"""
        load_dict = database.retrieve_totals()
        image_worker_count = database.get_active_worker_count("image")
        interrogation_worker_count = database.get_active_worker_count("interrogation")
        text_worker_count = database.get_active_worker_count("text")
        # TODO: Rename this to image_worker_count in apiv3
        load_dict["worker_count"] = image_worker_count.workers
        load_dict["thread_count"] = image_worker_count.threads
        load_dict["interrogator_count"] = interrogation_worker_count.workers
        load_dict["interrogator_thread_count"] = interrogation_worker_count.threads
        load_dict["text_worker_count"] = text_worker_count.workers
        load_dict["text_thread_count"] = text_worker_count.threads
        load_dict["past_minute_megapixelsteps"] = stats.get_things_per_min("image")
        load_dict["past_minute_tokens"] = stats.get_things_per_min("text")
        # Each group of figures has a separate time. A timed job counts the queue totals, each worker count is taken
        # when its cached value lapses, and this request reads the past-minute figures.
        load_dict["observed_at"] = {
            "queue": database.get_totals_observation_time(load_dict),
            "image_workers": image_worker_count.observed_at,
            "interrogation_workers": interrogation_worker_count.observed_at,
            "text_workers": text_worker_count.observed_at,
            "throughput": datetime.now(UTC),
        }
        return (load_dict, 200)


class HordeNews(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @logger.catch(reraise=True)
    @cache.cached(timeout=300)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_newspiece,
        code=200,
        description=f"{horde_title} News",
        as_list=True,
    )
    def get(self):
        """Read the latest happenings on the horde"""
        news = News()
        # logger.debug(news.sorted_news())
        return (news.sorted_news(), 200)


class HordeModes(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help="The Admin or Owner API key.",
        location="headers",
    )

    @api.expect(get_parser)
    @cache.cached(timeout=50)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_horde_modes,
        code=200,
        description=f"{horde_title} Maintenance",
        skip_none=True,
    )
    def get(self):
        """Horde Maintenance Mode Status
        Use this endpoint to quicky determine if this horde is in maintenance, invite_only or raid mode.
        """
        cfg = settings.get_settings()
        ret_dict = {
            "maintenance_mode": cfg.maintenance,
            "invite_only_mode": cfg.invite_only,
        }
        self.args = self.get_parser.parse_args()
        if self.args.apikey:
            admin = database.find_user_by_api_key(self.args["apikey"])
            if not admin:
                raise e.InvalidAPIKey("admin worker details")
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "ModeratorWorkerDetails")
            ret_dict["raid_mode"] = cfg.raid
        return (ret_dict, 200)

    parser = reqparse.RequestParser()
    parser.add_argument("apikey", type=str, required=True, help="The Admin API key.", location="headers")
    parser.add_argument(
        "maintenance_mode",
        type=bool,
        required=False,
        help="Start or stop maintenance mode.",
        location="json",
    )
    parser.add_argument(
        "invite_only_mode",
        type=bool,
        required=False,
        help="Start or stop worker invite-only mode.",
        location="json",
    )
    parser.add_argument(
        "raid_mode",
        type=bool,
        required=False,
        help="Start or stop raid mode.",
        location="json",
    )

    decorators = [limiter.limit("30/minute")]

    @api.expect(parser)
    @api.marshal_with(
        models.response_model_horde_modes,
        code=200,
        description="Maintenance Mode Set",
        skip_none=True,
    )
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def put(self):
        """Change Horde Modes
        Endpoint for admins to (un)set the horde into maintenance, invite_only or raid modes.
        """
        self.args = self.parser.parse_args()
        admin = database.find_user_by_api_key(self.args["apikey"])
        if not admin:
            raise e.InvalidAPIKey("Admin action: " + "PUT HordeModes")
        ret_dict = {}
        cfg = settings.get_settings()
        if self.args.maintenance_mode is not None:
            if not is_admin(admin):
                raise e.NotAdmin(admin.get_unique_alias(), "PUT HordeModes")
            cfg.maintenance = self.args.maintenance_mode
            if cfg.maintenance:
                logger.critical(f"{horde_title} entered maintenance mode")
                for wp in database.get_all_active_wps():
                    wp.abort_for_maintenance()
            ret_dict["maintenance_mode"] = cfg.maintenance
        # TODO: Replace this with a node-offline call
        # if self.args.shutdown is not None:
        #     if not os.getenv("ADMINS") or admin.get_unique_alias() not in json.loads(os.getenv("ADMINS")):
        #         raise e.NotAdmin(admin.get_unique_alias(), 'PUT HordeModes')
        #     settings.maintenance = True
        #     for wp in database.get_all_wps():
        #         wp.abort_for_maintenance()
        #     database.shutdown(self.args.shutdown)
        #     ret_dict["maintenance_mode"] = settings.maintenance
        if self.args.invite_only_mode is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT HordeModes")
            cfg.invite_only = self.args.invite_only_mode
            ret_dict["invite_only_mode"] = cfg.invite_only
        if self.args.raid_mode is not None:
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "PUT HordeModes")
            cfg.raid = self.args.raid_mode
            ret_dict["raid_mode"] = cfg.raid
        if not len(ret_dict):
            raise e.NoValidActions("No mod change selected!", rc="NoHordeModSelected")
        else:
            db.session.commit()
        return (ret_dict, 200)


class Teams(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    # decorators = [limiter.limit("20/minute")]
    @logger.catch(reraise=True)
    @cache.cached(timeout=10)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_team_details,
        code=200,
        description="Teams List",
        as_list=True,
        skip_none=True,
    )
    def get(self):
        """A List with the details of all teams"""
        teams_ret = []
        # I could do this with a comprehension, but this is clearer to understand
        for team in get_all_teams():
            teams_ret.append(team.get_details())
        return (teams_ret, 200)

    post_parser = reqparse.RequestParser()
    post_parser.add_argument("apikey", type=str, required=True, help="A User API key.", location="headers")
    post_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    post_parser.add_argument("name", type=str, required=True, location="json")
    post_parser.add_argument("info", type=str, required=False, location="json")

    decorators = [limiter.limit("30/minute", key_func=lim.get_request_path)]

    @api.expect(post_parser, models.input_model_team_create, validate=True)
    @api.marshal_with(
        models.response_model_team_modify,
        code=200,
        description="Create Team",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def post(self, team_id=""):
        """Create a new team.
        Only trusted users can create new teams.
        """
        self.args = self.post_parser.parse_args()
        self.user = database.find_user_by_api_key(self.args["apikey"])
        if not self.user:
            raise e.InvalidAPIKey("User action: " + "PUT Teams")
        if self.user.is_anon():
            raise e.AnonForbidden
        if not self.user.trusted:
            raise e.NotTrusted(rc="UntrustedTeamCreation")
        ret_dict = {}

        self.team_name = sanitize_string(self.args.name)
        self.team = find_team_by_name(self.team_name)
        self.team_info = self.args.info
        if self.team_info is not None:
            self.team_info = sanitize_string(self.team_info)

        if self.team:
            raise e.NameAlreadyExists(self.user.get_unique_alias(), self.team_name, self.args.name, "team", rc="TeamNameAlreadyExists")
        if is_profane(self.team_name):
            raise e.Profanity(self.user.get_unique_alias(), self.team_name, "team name", rc="ProfaneTeamName")
        if self.team_info and is_profane(self.team_info):
            raise e.Profanity(self.user.get_unique_alias(), self.team_info, "team info", rc="ProfaneTeamInfo")
        team = Team(
            owner_id=self.user.id,
            name=self.team_name,
            info=self.team_info,
        )
        team.create()
        ret_dict["name"] = self.team_name
        ret_dict["info"] = self.team_info
        ret_dict["id"] = team.id
        return (ret_dict, 200)


class TeamSingle(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help="The Moderator or Owner API key.",
        location="headers",
    )
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(get_parser)
    @cache.cached(timeout=3)
    @api.marshal_with(
        models.response_model_team_details,
        code=200,
        description="Team Details",
        skip_none=True,
    )
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Team Not Found", models.response_model_error)
    def get(self, team_id=""):
        """Details of a worker Team"""
        team = find_team_by_id(team_id)
        if not team:
            raise e.TeamNotFound(team_id)
        details_privilege = 0
        self.args = self.get_parser.parse_args()
        if self.args.apikey:
            admin = database.find_user_by_api_key(self.args["apikey"])
            if not admin:
                raise e.InvalidAPIKey("admin team details")
            if not admin.moderator:
                raise e.NotModerator(admin.get_unique_alias(), "ModeratorTeamDetails")
            details_privilege = 2
        return (team.get_details(details_privilege), 200)

    patch_parser = reqparse.RequestParser()
    patch_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help="The Moderator or Creator API key.",
        location="headers",
    )
    patch_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    patch_parser.add_argument("name", type=str, required=False, location="json")
    patch_parser.add_argument("info", type=str, required=False, location="json")

    decorators = [limiter.limit("30/minute", key_func=lim.get_request_path)]

    @api.expect(patch_parser, models.input_model_team_modify, validate=True)
    @api.marshal_with(
        models.response_model_team_modify,
        code=200,
        description="Modify Team",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Team Not Found", models.response_model_error)
    def patch(self, team_id=""):
        """Update a Team's information"""
        team = find_team_by_id(team_id)
        if not team:
            raise e.TeamNotFound(team_id)
        self.args = self.patch_parser.parse_args()
        admin = database.find_user_by_api_key(self.args["apikey"])
        if not admin:
            raise e.InvalidAPIKey("User action: " + "PATCH TeamSingle")
        ret_dict = {}
        # Only creators can set info notes
        if self.args.info is not None:
            if not admin.moderator and admin != team.owner:
                raise e.NotOwner(admin.get_unique_alias(), team.name)
            ret = team.set_info(self.args.info)
            if ret == "Profanity":
                raise e.Profanity(admin.get_unique_alias(), self.args.info, "team info", rc="ProfaneTeamInfo")
            ret_dict["info"] = team.info
        if self.args.name is not None:
            if not admin.moderator and admin != team.owner:
                raise e.NotModerator(admin.get_unique_alias(), "PATCH TeamSingle")
            ret = team.set_name(self.args.name)
            if ret == "Profanity":
                raise e.Profanity(self.user.get_unique_alias(), self.args.name, "team name", rc="ProfaneTeamName")
            if ret == "Already Exists":
                raise e.NameAlreadyExists(self.user.get_unique_alias(), team.name, self.args.name, "team", rc="TeamNameAlreadyExists")
            ret_dict["name"] = team.name
        if not len(ret_dict):
            raise e.NoValidActions("No team modification selected!", rc="NoTeamModSelected")
        return (ret_dict, 200)

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    delete_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        help="The Moderator or Owner API key.",
        location="headers",
    )

    @api.expect(delete_parser)
    @api.marshal_with(models.response_model_deleted_team, code=200, description="Delete Team")
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Team Not Found", models.response_model_error)
    def delete(self, team_id=""):
        """Delete the team entry
        Only the team's creator or a horde moderator can use this endpoint.
        This action is unrecoverable!
        """
        team = find_team_by_id(team_id)
        if not team:
            raise e.TeamNotFound(team_id)
        self.args = self.delete_parser.parse_args()
        admin = database.find_user_by_api_key(self.args["apikey"])
        if not admin:
            raise e.InvalidAPIKey("User action: " + "DELETE TeamSingle")
        if not admin.moderator and admin != team.owner:
            raise e.NotModerator(admin.get_unique_alias(), "DELETE TeamSingle")
        logger.warning(f"{admin.get_unique_alias()} deleted team: {team.name}")
        ret_dict = {
            "deleted_id": team.id,
            "deleted_name": team.name,
        }
        team.delete()
        return (ret_dict, 200)


class OperationsIP(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_ip_timeout,
        code=200,
        description="An IP timeout entry",
        as_list=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self):
        """Return all existing IP Block timeouts."""
        self.args = self.get_parser.parse_args()
        check_for_mod(self.args.apikey, "GET OperationsIP")
        return (CounterMeasures.get_block_timeouts(), 200)

    post_parser = reqparse.RequestParser()
    post_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    post_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    post_parser.add_argument("ipaddr", type=str, required=True, location="json")
    post_parser.add_argument("hours", type=int, required=True, location="json")

    @api.expect(post_parser, models.input_model_add_ip_timeout, validate=True)
    @api.marshal_with(
        models.response_model_simple_response,
        code=200,
        description="Operation Completed",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def post(self):
        """Add an IP or CIDR to timeout.
        Only usable by horde moderators
        """
        self.args = self.post_parser.parse_args()
        if not CounterMeasures.is_valid_ip(self.args.ipaddr):
            raise e.BadRequest("Invalid IP Address")
        check_for_mod(self.args.apikey, "POST OperationsIP")
        if len(self.args.ipaddr.split("/")) == 2:
            CounterMeasures.set_block_timeout(self.args.ipaddr, self.args.hours * 60)
        else:
            CounterMeasures.set_timeout(self.args.ipaddr, self.args.hours * 60)
        return ({"message": "OK"}, 200)

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    delete_parser.add_argument("ipaddr", type=str, required=True, location="json")

    @api.expect(delete_parser, models.input_model_delete_ip_timeout, validate=True)
    @api.marshal_with(
        models.response_model_simple_response,
        code=200,
        description="Operation Completed",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def delete(self):
        """Remove an IP from timeout.
        Only usable by horde moderators
        """
        self.args = self.delete_parser.parse_args()
        if not CounterMeasures.is_valid_ip(self.args.ipaddr):
            raise e.BadRequest("Invalid IP Address")
        check_for_mod(self.args.apikey, "DELETE OperationsIP")
        if len(self.args.ipaddr.split("/")) == 2:
            CounterMeasures.delete_block_timeout(self.args.ipaddr)
        else:
            CounterMeasures.delete_timeout(self.args.ipaddr)
        return ({"message": "OK"}, 200)


class OperationsIPSingle(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_ip_timeout,
        code=200,
        description="IP timeout entries that match IP",
        as_list=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self, ipaddr):
        """Check if an IP or CIDR is in timeout."""
        self.args = self.get_parser.parse_args()
        if not CounterMeasures.is_valid_ip(ipaddr):
            raise e.BadRequest("Invalid IP Address")
        check_for_mod(self.args.apikey, "GET OperationsIPSingle")
        timeouts = CounterMeasures.get_block_timeouts_matching_ip(ipaddr)
        direct_timeout = CounterMeasures.retrieve_timeout(ipaddr, True)
        if direct_timeout:
            timeouts.append(
                {
                    "ipaddr": ipaddr,
                    "seconds": direct_timeout,
                },
            )
        return timeouts, 200


class OperationsBlockWorkerIP(Resource):
    put_parser = reqparse.RequestParser()
    put_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    put_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    put_parser.add_argument("days", type=int, required=True, location="json")

    @api.expect(put_parser, models.input_model_add_worker_timeout, validate=True)
    @api.marshal_with(
        models.response_model_simple_response,
        code=200,
        description="Operation Completed",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def put(self, worker_id):
        """Block worker's from a specific IP for 24 hours.
        Only usable by horde moderators
        """
        self.args = self.put_parser.parse_args()
        mod = check_for_mod(self.args.apikey, "PUT OperationsBlockWorkerIP")
        self.worker = database.find_worker_by_id(worker_id)
        if self.worker is None:
            raise e.WorkerNotFound(worker_id)
        blocked_ip = CounterMeasures.ip_subject(self.worker.ipaddr)
        if blocked_ip is None:
            # The origin comes from the proxy's forwarding header, which nothing validates as an address.
            logger.warning(f"Worker {worker_id} has no IP subject ({self.worker.ipaddr!r}), so no IP timeout was set")
            return ({"message": "Worker has no IP address to block"}, 200)
        if CounterMeasures.is_ipv6(blocked_ip):
            CounterMeasures.set_block_timeout(blocked_ip, minutes=60 * 24 * self.args.days)
        else:
            CounterMeasures.set_timeout(blocked_ip, minutes=60 * 24 * self.args.days)
        logger.info(
            f"Worker {worker_id} with IP {blocked_ip} set into {self.args.days} days IP timeout by {mod.get_unique_alias()} ",
        )
        return ({"message": "OK"}, 200)

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(delete_parser)
    @api.marshal_with(
        models.response_model_simple_response,
        code=200,
        description="Operation Completed",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def delete(self, worker_id):
        """Remove a worker's IP block.
        Only usable by horde moderators
        """
        self.args = self.delete_parser.parse_args()
        mod = check_for_mod(self.args.apikey, "DELETE OperationsBlockWorkerIP")
        self.worker = database.find_worker_by_id(worker_id)
        if self.worker is None:
            raise e.WorkerNotFound(worker_id)
        blocked_ip = CounterMeasures.ip_subject(self.worker.ipaddr)
        if blocked_ip is None:
            logger.warning(f"Worker {worker_id} has no IP subject ({self.worker.ipaddr!r}), so no IP timeout was removed")
            return ({"message": "Worker has no IP address to unblock"}, 200)
        if CounterMeasures.is_ipv6(blocked_ip):
            CounterMeasures.delete_block_timeout(blocked_ip)
        CounterMeasures.delete_timeout(blocked_ip)
        logger.info(f"Worker {worker_id} with IP {blocked_ip} removed from IP timeout by {mod.get_unique_alias()} ")
        return ({"message": "OK"}, 200)


class Filters(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    get_parser.add_argument(
        "filter_type",
        type=int,
        required=False,
        help="The filter type.",
        location="args",
    )
    get_parser.add_argument(
        "contains",
        type=str,
        default=None,
        required=False,
        help="Only return filter containing this word.",
        location="args",
    )

    # decorators = [limiter.limit("20/minute")]
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_filter_details,
        code=200,
        description="Filters List",
        as_list=True,
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self):
        """Moderator Only: A List all filters, or filtered by the query"""
        self.args = self.get_parser.parse_args()
        check_for_mod(self.args.apikey, "GET Filter")
        filters = Filter.query
        if self.args.contains:
            filters = filters.filter(
                or_(
                    Filter.regex.contains(self.args.contains),
                    Filter.description.contains(self.args.contains),
                ),
            )
        if self.args.filter_type:
            filters = filters.filter(Filter.filter_type == self.args.filter_type)
        return ([f.get_details() for f in filters.all()], 200)

    put_parser = reqparse.RequestParser()
    put_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    put_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    put_parser.add_argument("regex", type=str, required=True, help="The filter regex.", location="json")
    put_parser.add_argument("filter_type", type=int, required=True, help="The filter type.", location="json")
    put_parser.add_argument(
        "description",
        type=str,
        required=False,
        help="Optional description about this filter.",
        location="json",
    )
    put_parser.add_argument(
        "replacement",
        type=str,
        default="",
        required=False,
        help="Replacement string to use for this regex.",
        location="json",
    )

    # decorators = [limiter.limit("20/minute")]
    @api.expect(put_parser, models.input_model_filter_put, validate=True)
    @api.marshal_with(models.response_model_filter_details, code=201, description="New Filter details")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def put(self):
        """Moderator Only: Add a new regex filter"""
        self.args = self.put_parser.parse_args()
        mod = check_for_mod(self.args.apikey, "PUT Filter")
        new_filter = Filter.query.filter_by(regex=self.args.regex, filter_type=self.args.filter_type).first()
        if not new_filter:
            new_filter = Filter(
                regex=self.args.regex,
                filter_type=self.args.filter_type,
                description=self.args.description,
                replacement=self.args.replacement,
                user_id=mod.id,
            )
            db.session.add(new_filter)
            db.session.commit()
            logger.info(f"Mod {mod.get_unique_alias()} added new filter {new_filter.id}")
        return (new_filter.get_details(), 200)

    post_parser = reqparse.RequestParser()
    post_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    post_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    post_parser.add_argument("prompt", type=str, required=True, help="The prompt to check.", location="json")
    post_parser.add_argument(
        "filter_type",
        type=int,
        default=None,
        required=False,
        help="Only check if it matches a specific type.",
        location="json",
    )

    # decorators = [limiter.limit("20/minute")]
    @api.expect(post_parser)
    @api.marshal_with(
        models.response_model_prompt_suspicion,
        code=200,
        description="Returns the suspicion of the provided prompt. A suspicion of 2 or more means it would be blocked.",
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def post(self):
        """Moderator Only: Check The suspicion of the provided prompt"""
        self.args = self.post_parser.parse_args()
        mod = check_for_mod(
            api_key=self.args.apikey,
            operation="POST Filter",
            whitelisted_users=[
                "Webhead#1193",
            ],
        )
        suspicion, matches = prompt_checker(self.args.prompt, self.args.filter_type)
        logger.info(f"Mod {mod.get_unique_alias()} checked prompt {self.args.prompt}")
        return ({"suspicion": suspicion, "matches": matches}, 200)


class FilterRegex(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    get_parser.add_argument(
        "filter_type",
        type=int,
        required=False,
        help="The filter type.",
        location="args",
    )

    # decorators = [limiter.limit("20/minute")]
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_filter_regex,
        code=200,
        description="Filters Regex",
        as_list=True,
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self):
        """Moderator Only: A List all filters, or filtered by the query"""
        self.args = self.get_parser.parse_args()
        check_for_mod(
            api_key=self.args.apikey,
            operation="GET FilterRegex",
            whitelisted_users=[],
        )
        return_list = []
        for id in prompt_checker.known_ids:
            filter_id = f"filter_{id}"
            if self.args.filter_type and id != self.args.filter_type:
                continue
            return_list.append(
                {
                    "filter_type": id,
                    "regex": prompt_checker.regex[filter_id],
                },
            )
        return (return_list, 200)


class FilterSingle(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    # decorators = [limiter.limit("20/minute")]
    @cache.cached(timeout=10)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_filter_details,
        code=200,
        description="Filters List",
        as_list=True,
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def get(self, filter_id):
        """Moderator Only: Display a single filter"""
        if not filter_id.isdigit():
            raise e.ThingNotFound("Filter", filter_id)
        self.args = self.get_parser.parse_args()
        check_for_mod(
            api_key=self.args.apikey,
            operation="GET FilterSingle",
            whitelisted_users=[],
        )
        filter = Filter.query.filter_by(id=filter_id).first()
        if not filter:
            raise e.ThingNotFound("Filter", filter_id)
        return (filter.get_details(), 200)

    patch_parser = reqparse.RequestParser()
    patch_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    patch_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    patch_parser.add_argument("regex", type=str, required=False, help="The filter regex.", location="json")
    patch_parser.add_argument(
        "filter_type",
        type=int,
        required=False,
        help="The filter type.",
        location="json",
    )
    patch_parser.add_argument(
        "description",
        type=str,
        required=False,
        help="Optional description about this filter.",
        location="json",
    )
    patch_parser.add_argument(
        "replacement",
        type=str,
        default="",
        required=False,
        help="Replacement string to use for this regex.",
        location="json",
    )

    # decorators = [limiter.limit("20/minute")]
    @api.expect(patch_parser, models.input_model_filter_patch, validate=True)
    @api.marshal_with(
        models.response_model_filter_details,
        code=200,
        description="Patched Filter details",
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def patch(self, filter_id):
        """Moderator Only: Modify an existing regex filter"""
        self.args = self.patch_parser.parse_args()
        mod = check_for_mod(self.args.apikey, "PATCH FilterSingle")
        filter = Filter.query.filter_by(id=filter_id).first()
        if not filter:
            raise e.ThingNotFound("Filter", filter_id)
        if not self.args.filter_type and not self.args.regex and not self.args.description and not self.args.replacement:
            raise e.NoValidActions("No filter patching selected!", rc="NoFilterModSelected")
        filter.user_id = (mod.id,)
        if self.args.filter_type:
            filter.filter_type = self.args.filter_type
        if self.args.regex:
            filter.regex = self.args.regex
        if self.args.description:
            filter.description = self.args.description
        if self.args.replacement:
            filter.replacement = self.args.replacement
        db.session.commit()
        logger.info(f"Mod {mod.get_unique_alias()} modified filter {filter.id}")
        return (filter.get_details(), 200)

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    # decorators = [limiter.limit("20/minute")]
    @api.expect(delete_parser)
    @api.marshal_with(models.response_model_simple_response, code=200, description="Filter Deleted")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def delete(self, filter_id):
        """Moderator Only: Delete a regex filter"""
        self.args = self.delete_parser.parse_args()
        mod = check_for_mod(self.args.apikey, "DELETE FilterSingle")
        filter = Filter.query.filter_by(id=filter_id).first()
        if not filter:
            raise e.ThingNotFound("Filter", filter_id)
        logger.info(f"Mod {mod.get_unique_alias()} deleted filter {filter.id}")
        db.session.delete(filter)
        db.session.commit()
        return ({"message": "OK"}, 200)


class Heartbeat(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    decorators = [limiter.exempt]

    @api.expect(get_parser)
    def get(self):
        """If this loads, this node is available
        Includes some other metrics to gauge the health of this node"""
        # This endpoint backs the load balancer's per-node health checks, so it
        # must report only node-local state (own DB connectivity, own thread
        # pool). Any signal derived from shared database state flips on every
        # node at once and takes the whole fleet out of rotation together;
        # fleet-wide accounting health (e.g. kudos applier lag) is recorded on
        # the quorum node's telemetry instead.
        health = "OK"
        db_conn = True
        try:
            db.session.execute(text("SELECT 1"))
        except Exception:
            db_conn = False
            health = "DOWN"
        if waitress_metrics.queue > 0:
            health = "OVERLOADED"
        return {
            "message": health,
            "version": HORDE_VERSION,
            "peer_instance_contract_version": PEER_INSTANCE_CONTRACT_VERSION,
            "queue": waitress_metrics.queue,
            "threads": waitress_metrics.threads,
            "active_count": waitress_metrics.active_count,
            "db_connection": db_conn,
        }, 200


class SharedKey(Resource):
    put_parser = reqparse.RequestParser()
    put_parser.add_argument("apikey", type=str, required=True, help="User API key.", location="headers")
    put_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    put_parser.add_argument(
        "kudos",
        type=int,
        required=False,
        default=5000,
        help="Kudos budget for this shared key.",
        location="json",
    )
    put_parser.add_argument(
        "expiry",
        type=int,
        required=False,
        default=-1,
        help="Days until this shared key expires. Use -1 for a key without an expiry date.",
        location="json",
    )
    put_parser.add_argument(
        "name",
        type=str,
        required=False,
        help="A descriptive name for this key.",
        location="json",
    )
    put_parser.add_argument(
        "max_image_pixels",
        type=int,
        required=False,
        default=-1,
        help="The maximum number of pixels this key can generate per job.",
        location="json",
    )
    put_parser.add_argument(
        "max_image_steps",
        type=int,
        required=False,
        default=-1,
        help="The maximum number of steps this key can use per job.",
        location="json",
    )
    put_parser.add_argument(
        "max_text_tokens",
        type=int,
        required=False,
        default=-1,
        help="The maximum number of tokens this key can generate per job.",
        location="json",
    )

    decorators = [limiter.limit("5/minute", key_func=lim.get_request_path)]

    @api.expect(put_parser, models.input_model_sharedkey)
    @api.marshal_with(
        models.response_model_sharedkey_details,
        code=200,
        description="SharedKey Details",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Shared Key Not Found", models.response_model_error)
    def put(self):
        """Create a new SharedKey for this user"""
        self.args = self.put_parser.parse_args()
        user = database.find_user_by_api_key(self.args.apikey)
        if not user:
            raise e.InvalidAPIKey("get sharedkey")
        if user.is_anon():
            raise e.AnonForbidden
        if user.count_sharedkeys() >= user.max_sharedkeys():
            raise e.Forbidden(f"You cannot have more than {user.max_sharedkeys()} shared keys.")
        policy = parse_policy_input(request.get_json(silent=True))
        check_owner_policy(policy, owner=user, current_status=None)
        _check_policy_workers_exist(policy)
        expiry = None
        if self.args.expiry and self.args.expiry != -1:
            expiry = datetime.utcnow() + timedelta(days=self.args.expiry)

        new_key = UserSharedKey(
            user_id=user.id,
            kudos=self.args.kudos,
            expiry=expiry,
            name=self.args.name,
            max_image_pixels=self.args.max_image_pixels,
            max_image_steps=self.args.max_image_steps,
            max_text_tokens=self.args.max_text_tokens,
            max_concurrency=SharedKeyLimits.UNLIMITED,
            # A role list sent with the request replaces this default in apply_policy_update.
            roles=[role.value for role in default_sharedkey_roles(user)],
            # A key created with a status starts with it, so its creation is not reported as a status change.
            status=(policy.status or SharedKeyStatus.ACTIVE).value,
        )
        db.session.add(new_key)
        apply_policy_update(new_key, policy, actor_user_id=user.id)
        db.session.commit()
        user.refresh_cache()
        return new_key.get_details(include_private_policy=True), 200


class SharedKeySingle(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=False,
        location="headers",
        help="The owner's personal API key, to include aggregate active usage.",
    )
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @cache.cached(timeout=60, unless=lambda: "apikey" in request.headers)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_sharedkey_details,
        code=200,
        description="Shared Key Details",
        skip_none=True,
    )
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(404, "Shared Key Not Found", models.response_model_error)
    def get(self, sharedkey_id: str = "") -> tuple[dict[str, Any], int, dict[str, str]]:
        """Return shared-key details, including active usage only for its authenticated owner.

        Args:
            sharedkey_id: Shared-key UUID from the request path.

        Returns:
            Shared-key details, the success status, and headers preventing HTTP caching.

        Raises:
            e.InvalidAPIKey: The shared key does not exist.
        """
        self.args = self.get_parser.parse_args()
        sharedkey = database.find_sharedkey(sharedkey_id)
        if not sharedkey:
            raise e.InvalidAPIKey("get sharedkey", keytype="Shared")
        owner = None
        if self.args.apikey:
            owner = database.find_user_by_api_key(self.args.apikey)
        is_owner = owner is not None and owner.id == sharedkey.user_id
        details = sharedkey.get_details(include_active_usage=is_owner, include_private_policy=is_owner)
        return details, 200, {"Cache-Control": "private, no-store"}

    patch_parser = reqparse.RequestParser()
    patch_parser.add_argument("apikey", type=str, required=True, help="User API key.", location="headers")
    patch_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )
    patch_parser.add_argument(
        "kudos",
        type=int,
        required=False,
        help="Kudos budget for this shared key.",
        location="json",
    )
    patch_parser.add_argument(
        "expiry",
        type=int,
        required=False,
        help="The amount of days from today which this key will stay active.",
        location="json",
    )
    patch_parser.add_argument(
        "name",
        type=str,
        required=False,
        help="A descriptive name for this key.",
        location="json",
    )
    patch_parser.add_argument(
        "max_image_pixels",
        type=int,
        required=False,
        help="The maximum number of pixels this key can generate per job.",
        location="json",
    )
    patch_parser.add_argument(
        "max_image_steps",
        type=int,
        required=False,
        help="The maximum number of steps this key can use per job.",
        location="json",
    )
    patch_parser.add_argument(
        "max_text_tokens",
        type=int,
        required=False,
        help="The maximum number of tokens this key can generate per job.",
        location="json",
    )

    @api.expect(patch_parser, models.input_model_sharedkey)
    @api.marshal_with(
        models.response_model_sharedkey_details,
        code=200,
        description="Shared Key Details",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Shared Key Not Found", models.response_model_error)
    def patch(self, sharedkey_id=""):
        """Modify an existing Shared Key"""
        self.args = self.patch_parser.parse_args()
        sharedkey = database.find_sharedkey(sharedkey_id)
        if not sharedkey:
            raise e.InvalidAPIKey("Shared Key Not Found.", keytype="Shared")
        user = database.find_user_by_api_key(self.args.apikey)
        if not user:
            raise e.InvalidAPIKey("patch sharedkey")
        if sharedkey.user_id != user.id:
            raise e.Forbidden(
                f"Shared Key {sharedkey.id} belongs to {sharedkey.user.get_unique_alias()} and not to {user.get_unique_alias()}.",
            )
        no_valid_actions = self.args.expiry is None and self.args.kudos is None and self.args.name is None
        no_valid_limit_actions = (
            self.args.max_image_pixels is None and self.args.max_image_steps is None and self.args.max_text_tokens is None
        )
        policy = parse_policy_input(request.get_json(silent=True))

        if no_valid_actions and no_valid_limit_actions and not policy.model_fields_set:
            raise e.NoValidActions("No shared key modification selected!", rc="NoSharedKeyModSelected")
        check_owner_policy(policy, owner=user, current_status=sharedkey.get_status())
        _check_policy_workers_exist(policy)
        if self.args.expiry is not None:
            if self.args.expiry == -1:
                sharedkey.expiry = None
            else:
                sharedkey.expiry = datetime.utcnow() + timedelta(days=self.args.expiry)
        if self.args.kudos is not None:
            sharedkey.kudos = self.args.kudos
        if self.args.name is not None:
            sharedkey.name = self.args.name

        if self.args.max_image_pixels is not None:
            sharedkey.max_image_pixels = self.args.max_image_pixels
        if self.args.max_image_steps is not None:
            sharedkey.max_image_steps = self.args.max_image_steps
        if self.args.max_text_tokens is not None:
            sharedkey.max_text_tokens = self.args.max_text_tokens
        apply_policy_update(sharedkey, policy, actor_user_id=user.id)

        db.session.commit()
        return sharedkey.get_details(include_private_policy=True), 200

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument("apikey", type=str, required=True, help="User API key.", location="headers")
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(delete_parser)
    @api.marshal_with(
        models.response_model_simple_response,
        code=200,
        description="Shared Key Deleted",
    )
    @api.response(404, "Shared Key Not Found", models.response_model_error)
    def delete(self, sharedkey_id=""):
        """Delete an existing SharedKey for this user"""
        self.args = self.delete_parser.parse_args()
        sharedkey = database.find_sharedkey(sharedkey_id)
        if not sharedkey:
            raise e.InvalidAPIKey("Shared Key Not Found.", keytype="Shared")
        user = database.find_user_by_api_key(self.args.apikey)
        if not user:
            raise e.InvalidAPIKey("delete sharedkey")
        if sharedkey.user_id != user.id:
            raise e.Forbidden(
                f"Shared Key {sharedkey.id} belongs to {sharedkey.user.get_unique_alias()} and not to {user.get_unique_alias()}.",
            )
        db.session.delete(sharedkey)
        db.session.commit()
        user.refresh_cache()
        return {"message": "OK"}, 200


class DocsTerms(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )
    get_parser.add_argument(
        "format",
        required=False,
        default="html",
        type=str,
        help="html or markdown",
        location="args",
    )

    # @cache.cached(timeout=3600, query_string=True)
    @api.response(400, "Validation Error", models.response_model_error)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_doc_terms,
        code=200,
        description=f"{horde_title} documentation",
        skip_none=True,
    )
    def get(self):
        """Terms and Conditions"""
        self.args = self.get_parser.parse_args()
        if self.args.format not in ["html", "markdown"]:
            raise e.BadRequest("'format' needs to be one of ['html', 'markdown']")
        html_template = render_template(
            os.getenv("HORDE_HTML_TERMS", "terms_of_service.html"),
            horde_title=horde_title,
            horde_url=horde_url,
            horde_contact_email=horde_contact_email,
        )
        if self.args.format == "markdown":
            return {"markdown": markdownify(html_template).strip("\n")}, 200
        return {"html": html_template}, 200


class DocsPrivacy(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )
    get_parser.add_argument(
        "format",
        required=False,
        default="html",
        type=str,
        help="html or markdown",
        location="args",
    )

    # @cache.cached(timeout=3600, query_string=True)
    @api.response(400, "Validation Error", models.response_model_error)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_doc_terms,
        code=200,
        description=f"{horde_title} documentation",
        skip_none=True,
    )
    def get(self):
        """Privacy Policy"""
        self.args = self.get_parser.parse_args()
        if self.args.format not in ["html", "markdown"]:
            raise e.BadRequest("'format' needs to be one of ['html', 'markdown']")
        # The disclosed windows come from the policy the retention pass applies, so they cannot drift apart.
        retention = prompt_moderation.MODERATION_RETENTION_POLICY
        accounting_retention = AccountingRetentionDisclosure.from_policy()
        html_template = render_template(
            os.getenv("HORDE_HTML_PRIVACY", "privacy_policy.html"),
            horde_title=horde_title,
            horde_url=horde_url,
            horde_contact_email=horde_contact_email,
            moderation_text_days=retention.text_days,
            moderation_ipaddr_days=retention.ipaddr_days,
            moderation_ceiling_days=retention.ceiling_days,
            # Read per request: the evidence store is configured at startup, and the policy must describe it.
            moderation_text_in_object_storage=r2.evidence_client is not None,
            repository_url=horde_repository,
            worker_suspicion_days=retention.worker_suspicion_days,
            accounting_retention=accounting_retention,
        )
        if self.args.format == "markdown":
            return {"markdown": markdownify(html_template).strip("\n")}, 200
        return {"html": html_template}, 200


class DocsSponsors(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )
    get_parser.add_argument(
        "format",
        required=False,
        default="html",
        type=str,
        help="html or markdown",
        location="args",
    )

    # @cache.cached(timeout=3600, query_string=True)
    @api.response(400, "Validation Error", models.response_model_error)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_doc_terms,
        code=200,
        description=f"{horde_title} documentation",
        skip_none=True,
    )
    def get(self):
        """Sponsors"""
        self.args = self.get_parser.parse_args()
        if self.args.format not in ["html", "markdown"]:
            raise e.BadRequest("'format' needs to be one of ['html', 'markdown']")
        supporter_credits = get_supporter_credits()
        html_template = render_template(
            "sponsors.html",
            page_title="Sponsors",
            all_patrons=", ".join(supporter_credits.patron_names),
            all_sponsors=[*get_custom_sponsors(), *supporter_credits.sponsors],
        )
        if self.args.format == "markdown":
            return {"markdown": markdownify(html_template).strip("\n")}, 200
        return {"html": html_template}, 200


class Sponsors(Resource):
    """List the current sponsors, and let admins manage the custom sponsors stored by this Horde."""

    _SPONSOR_FIELDS: frozenset[str] = frozenset({"name", "url", "description", "expires"})
    """The body fields accepted when a custom sponsor is created or updated."""

    @classmethod
    def _read_sponsor_fields(cls) -> dict[str, Any]:
        """Return the sponsor fields of the request body as they were sent.

        The routes do not validate the body against the documented model, because that model cannot accept the null
        that clears a field, and a request parser would turn a number into text.

        Raises:
            e.BadRequest: The body is not a JSON object with at least one field, or has a field that sponsors do not
                have. A misspelled field is refused so that it is not ignored.
        """
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not payload:
            raise e.BadRequest("Provide a JSON object with at least one sponsor field.", rc="NoSponsorFields")
        unknown_fields = payload.keys() - cls._SPONSOR_FIELDS
        if unknown_fields:
            raise e.BadRequest(
                f"Unsupported sponsor fields: {', '.join(sorted(map(ascii, unknown_fields)))}.",
                rc="InvalidSponsorFields",
            )
        return payload

    @staticmethod
    def _parse_custom_sponsor_name(value: object) -> str:
        """Return the trimmed sponsor name.

        Raises:
            e.BadRequest: The value is not text, is empty or too long, or cannot be stored.
        """
        if not isinstance(value, str):
            raise e.BadRequest("name must be a string.", rc="InvalidSponsorName")
        name = value.strip()
        if not name or len(name) > 255:
            raise e.BadRequest("name must contain 1 to 255 characters.", rc="InvalidSponsorName")
        if not _is_storable_text(name):
            raise e.BadRequest("name contains characters that cannot be stored.", rc="InvalidSponsorName")
        return name

    @staticmethod
    def _parse_custom_sponsor_url(value: object) -> str | None:
        """Return the trimmed sponsor link, or None when it is null or empty.

        Raises:
            e.BadRequest: The value is not an absolute HTTP or HTTPS URL with a valid host and port, or is too long.
        """
        if value is None:
            return None
        if not isinstance(value, str):
            raise e.BadRequest("url must be a string or null.", rc="InvalidSponsorURL")
        url = value.strip()
        if not url:
            return None
        if len(url) > 2048:
            raise e.BadRequest("url must not exceed 2048 characters.", rc="InvalidSponsorURL")
        invalid_url = e.BadRequest("url must be an absolute HTTP or HTTPS URL.", rc="InvalidSponsorURL")
        # Browsers and urlsplit drop or rewrite whitespace and control characters, so a link containing them is refused.
        if not _is_storable_text(url) or any(character.isspace() or not character.isprintable() for character in url):
            raise invalid_url
        try:
            parsed_url = urlsplit(url)
            # Reading the port raises ValueError when it is not a number in the valid range.
            _ = parsed_url.port
        except ValueError as err:
            raise invalid_url from err
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
            raise invalid_url
        return url

    @staticmethod
    def _parse_custom_sponsor_description(value: object) -> str | None:
        """Return the trimmed sponsor description, or None when it is null or empty.

        Raises:
            e.BadRequest: The value is not text, is too long, or cannot be stored.
        """
        if value is None:
            return None
        if not isinstance(value, str):
            raise e.BadRequest("description must be a string or null.", rc="InvalidSponsorDescription")
        description = value.strip()
        if not description:
            return None
        if len(description) > 2048:
            raise e.BadRequest("description must not exceed 2048 characters.", rc="InvalidSponsorDescription")
        if not _is_storable_text(description):
            raise e.BadRequest("description contains characters that cannot be stored.", rc="InvalidSponsorDescription")
        return description

    @staticmethod
    def _parse_custom_sponsor_expiry(value: object) -> datetime | None:
        """Return the expiry in UTC without a timezone, as the database stores times, or None when it is null.

        Raises:
            e.BadRequest: The value is not an ISO 8601 timestamp with a timezone, or is out of range in UTC.
        """
        if value is None:
            return None
        if not isinstance(value, str):
            raise e.BadRequest("expires must be an ISO 8601 timestamp or null.", rc="InvalidSponsorExpiry")
        expires_value = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            parsed_expires = datetime.fromisoformat(expires_value)
        except ValueError as err:
            raise e.BadRequest("expires must be an ISO 8601 timestamp.", rc="InvalidSponsorExpiry") from err
        if parsed_expires.tzinfo is None:
            raise e.BadRequest("expires must include an explicit timezone.", rc="InvalidSponsorExpiry")
        try:
            return parsed_expires.astimezone(UTC).replace(tzinfo=None)
        except OverflowError as err:
            raise e.BadRequest("expires is out of range.", rc="InvalidSponsorExpiry") from err

    @api.expect(parsers.basic_parser)
    @api.marshal_with(
        models.response_model_custom_sponsor,
        code=200,
        description="All sponsors listed on this Horde, including custom and subscription sponsors.",
        as_list=True,
        skip_none=True,
    )
    def get(self) -> tuple[list[dict[str, Any]], int]:
        """Return the public sponsor list as JSON."""
        parsers.basic_parser.parse_args()
        supporter_credits = get_supporter_credits()
        return [*get_custom_sponsors(), *supporter_credits.sponsors], 200

    admin_parser: reqparse.RequestParser = reqparse.RequestParser()
    """The headers of every request that changes a custom sponsor."""
    admin_parser.add_argument("apikey", type=str, required=True, help="An admin API key.", location="headers")
    admin_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    existing_sponsor_parser: reqparse.RequestParser = admin_parser.copy()
    """The admin headers and the ID of the custom sponsor to change."""
    existing_sponsor_parser.add_argument(
        "sponsor_id",
        type=int,
        required=True,
        help="ID of the custom sponsor to update or delete.",
        location="args",
    )

    @api.expect(admin_parser, models.input_model_custom_sponsor)
    @api.marshal_with(models.response_model_custom_sponsor, code=200, description="Created sponsor", skip_none=True)
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def post(self) -> tuple[CustomSponsor, int]:
        """Create a custom sponsor. Admin-only."""
        self.args = self.admin_parser.parse_args()
        admin = check_for_admin(api_key=self.args.apikey, operation="POST Sponsors")
        payload = self._read_sponsor_fields()
        name = self._parse_custom_sponsor_name(payload.get("name"))
        url = self._parse_custom_sponsor_url(payload.get("url"))
        description = self._parse_custom_sponsor_description(payload.get("description"))
        expires = self._parse_custom_sponsor_expiry(payload.get("expires"))

        sponsor = CustomSponsor(name=name, url=url, description=description, expires=expires)
        db.session.add(sponsor)
        db.session.commit()
        logger.info(f"Admin {admin.get_unique_alias()} added custom sponsor {sponsor.name} (ID {sponsor.id})")
        return sponsor, 200

    @api.expect(existing_sponsor_parser, models.input_model_custom_sponsor_patch)
    @api.marshal_with(models.response_model_custom_sponsor, code=200, description="Updated sponsor", skip_none=True)
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Sponsor Not Found", models.response_model_error)
    def patch(self) -> tuple[CustomSponsor, int]:
        """Update supplied custom sponsor fields. Admin-only."""
        self.args = self.existing_sponsor_parser.parse_args()
        admin = check_for_admin(api_key=self.args.apikey, operation="PATCH Sponsors")
        sponsor = CustomSponsor.query.filter_by(id=self.args.sponsor_id).first()
        if sponsor is None:
            raise e.ThingNotFound("Sponsor", self.args.sponsor_id)

        payload = self._read_sponsor_fields()

        if "name" in payload:
            sponsor.name = self._parse_custom_sponsor_name(payload["name"])
        if "url" in payload:
            sponsor.url = self._parse_custom_sponsor_url(payload["url"])
        if "description" in payload:
            sponsor.description = self._parse_custom_sponsor_description(payload["description"])
        if "expires" in payload:
            sponsor.expires = self._parse_custom_sponsor_expiry(payload["expires"])

        db.session.commit()
        logger.info(f"Admin {admin.get_unique_alias()} updated custom sponsor {sponsor.name} (ID {sponsor.id})")
        return sponsor, 200

    @api.expect(existing_sponsor_parser)
    @api.marshal_with(models.response_model_simple_response, code=200, description="Deleted sponsor")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Sponsor Not Found", models.response_model_error)
    def delete(self) -> tuple[dict[str, str], int]:
        """Delete a custom sponsor by sponsor_id. Admin-only."""
        self.args = self.existing_sponsor_parser.parse_args()
        admin = check_for_admin(api_key=self.args.apikey, operation="DELETE Sponsors")
        sponsor = CustomSponsor.query.filter_by(id=self.args.sponsor_id).first()
        if sponsor is None:
            raise e.ThingNotFound("Sponsor", self.args.sponsor_id)

        db.session.delete(sponsor)
        db.session.commit()
        logger.info(f"Admin {admin.get_unique_alias()} deleted custom sponsor {self.args.sponsor_id}")
        return {"message": "OK"}, 200


class WorkerMessages(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument("apikey", type=str, required=True, help="User API key.", location="headers")
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    get_parser.add_argument(
        "user_id",
        required=False,
        type=str,
        help="Filter the messages by user id (numerical). If user is not moderator, they can only see their own messages.",
        location="args",
    )
    get_parser.add_argument(
        "worker_id",
        required=False,
        type=str,
        help="Filter the messages by worker id (numerical).",
        location="args",
    )
    get_parser.add_argument(
        "validity",
        required=False,
        type=str,
        location="args",
        help="Filter messages based on whether they're expired or not. Possible values are 'active', 'expired' and 'all",
        default="active",
    )
    get_parser.add_argument(
        "page",
        required=False,
        default=1,
        type=int,
        help="Which page of results to return. Each page has 50 messages.",
        location="args",
    )

    # @cache.cached(timeout=60)
    @api.expect(get_parser, validate=True)
    @api.marshal_with(
        models.response_model_message_full,
        code=200,
        description="Worker Message Details",
        skip_none=True,
        as_list=True,
    )
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Forbidden", models.response_model_error)
    @api.response(404, "API Key Not Found", models.response_model_error)
    def get(self):
        """List Worker Messages"""
        self.args = self.get_parser.parse_args()
        user = database.find_user_by_api_key(self.args["apikey"])
        if not user:
            raise e.InvalidAPIKey("WorkerMessages GET")
        if not user.moderator and self.args.user_id is None:
            self.args.user_id = user.id
        if not user.moderator and user.id != self.args.user_id:
            raise e.Forbidden("You can only view your own messages.")
        if self.args.validity and self.args.validity not in {"active", "expired", "all"}:
            raise e.BadRequest("validity can only be one of 'active, 'expired', or 'all'")
        return (
            database.get_worker_messages(
                user_id=self.args.user_id,
                worker_id=self.args.worker_id,
                validity=self.args.validity if self.args.validity else "active",
                page=self.args.page - 1,
            ),
            200,
        )

    post_parser = reqparse.RequestParser()
    post_parser.add_argument("apikey", type=str, required=True, help="User API key.", location="headers")
    post_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )
    post_parser.add_argument(
        "worker_id",
        required=False,
        type=str,
        help="The worker ID to send the message to.",
        location="json",
    )
    post_parser.add_argument(
        "expiry",
        type=int,
        required=False,
        help="The amount of hours from now which this key will stay active. Max 30 days.",
        location="json",
    )
    post_parser.add_argument(
        "message",
        required=True,
        type=str,
        help="Filter the messages by worker id (numerical).",
        location="json",
    )
    post_parser.add_argument(
        "origin",
        required=False,
        default="AI Horde Moderators",
        type=str,
        help="Set the origin of the message. Moderator only. Non-moderators always set their own ID.",
        location="json",
    )

    @cache.cached(timeout=60)
    @api.expect(post_parser, models.input_model_message, validate=True)
    @api.marshal_with(
        models.response_model_message_full,
        code=200,
        description="Create Worker Message",
        skip_none=True,
    )
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Forbidden", models.response_model_error)
    @api.response(404, "API Key Not Found", models.response_model_error)
    def post(self):
        """Create New Worker Message"""
        self.args = self.post_parser.parse_args()
        user = database.find_user_by_api_key(self.args["apikey"])
        if not user:
            raise e.InvalidAPIKey("WorkerMessages POST")
        if user.is_anon():
            raise e.AnonForbidden
        self.origin = self.args.origin
        if self.args.worker_id is not None:
            worker = database.find_worker_by_id(self.args.worker_id)
            if not worker:
                raise e.WorkerNotFound(self.args.worker_id)
        if not user.moderator:
            self.origin = str(user.id)
            if worker and worker.user_id != user.id:
                raise e.Forbidden("You can only send messages to your own workers.", rc="MessagesOnlyOwnWorkers")
        self.expiry = self.args.expiry
        # Max expiry is 30 days
        if self.expiry and self.expiry > 30 * 24:
            self.expiry = 30 * 24
        new_message = WorkerMessage(
            user_id=user.id,
            worker_id=self.args.worker_id,
            expiry=datetime.utcnow() + timedelta(hours=self.expiry),
            message=self.args.message,
            origin=self.origin,
        )
        db.session.add(new_message)
        db.session.commit()
        # A row shows only the messages sent to its own worker, so a message without a worker changes no row.
        if new_message.worker_id is not None:
            mark_worker_rows_dirty([str(new_message.worker_id)])
        return new_message, 200


class SingleWorkerMessage(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @cache.cached(timeout=60)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_message_full,
        code=200,
        description="Worker Message Details",
        skip_none=True,
    )
    def get(self, message_id=""):
        """Display a Worker Message"""
        self.args = self.get_parser.parse_args()
        wmessage = db.session.query(WorkerMessage).filter_by(id=message_id).first()
        if not wmessage:
            raise e.ThingNotFound("WorkerMessage", message_id)
        return wmessage, 200

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument("apikey", type=str, required=True, help="User API key.", location="headers")
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version.",
        location="headers",
    )

    @api.expect(delete_parser)
    @api.marshal_with(
        models.response_model_simple_response,
        code=200,
        description="Delete Worker Message",
    )
    def delete(self, message_id=""):
        """Delete a Worker Message"""
        self.args = self.delete_parser.parse_args()
        user = database.find_user_by_api_key(self.args["apikey"])
        if not user:
            raise e.InvalidAPIKey("WorkerMessages DELETE")
        wmessage = db.session.query(WorkerMessage).filter_by(id=message_id).first()
        if not wmessage:
            raise e.ThingNotFound("WorkerMessage", message_id)
        if wmessage.user_id != user.id and user.moderator is False:
            raise e.Forbidden("You can only delete your own messages.")
        message_worker_id = wmessage.worker_id
        db.session.delete(wmessage)
        db.session.commit()
        # A row shows only the messages sent to its own worker, so a message without a worker changes no row.
        if message_worker_id is not None:
            mark_worker_rows_dirty([str(message_worker_id)])
        return {"message": "OK"}, 200
