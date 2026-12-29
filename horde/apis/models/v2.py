# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from datetime import UTC, datetime
from typing import Any, override

from flask_restx import fields, reqparse

from horde.access_control import (
    OWNER_SETTABLE_STATUSES,
    SHAREDKEY_GRANTABLE_ROLES,
    CredentialType,
    SharedKeyLimits,
    SharedKeyScope,
    SharedKeyStatus,
)
from horde.classes.base.prompt_moderation import (
    MAX_NOTE_CHARACTERS,
    EvidenceHoldSource,
    EvidenceTextState,
    PromptModerationOutcome,
    PromptModerationReason,
)
from horde.classes.base.proxied_account import RestrictionLevel
from horde.classes.base.style_application import PROTECTED_TEXT_PLACEHOLDER_PATTERN
from horde.classes.base.style_contract import (
    RESERVED_TEMPLATE_FIELD_NAMES,
    TEMPLATE_FIELD_DESCRIPTION_MAX_LENGTH,
    TEMPLATE_FIELD_DESCRIPTION_MIN_LENGTH,
    TEMPLATE_FIELD_NAME_MAX_LENGTH,
    StyleModelChooser,
    StyleParameterOverride,
)
from horde.enums import WarningMessage
from horde.exceptions import KNOWN_RC
from horde.supporter_report import SupporterLink, SupporterProblem
from horde.supporter_tiers import SupporterCredit, SupportService
from horde.vars import horde_noun, horde_title


def get_default_keys_of_model(model):
    def_keys = set()
    for key in model.keys():
        if model[key].default is not None:
            def_keys.add(key)
    return def_keys


def remove_all_model_default_params(model):
    def_keys = get_default_keys_of_model(model)
    for key in def_keys:
        model[key].default = None


# Generation input fields that steer the submission itself and leave no trace on the stored request.
SUBMISSION_ONLY_FIELDS = frozenset({"dry_run", "allow_downgrade", "replacement_filter", "style"})


def derive_submitted_request_model(api, name, input_model, overrides=None):
    """Build the response model for a stored request from its generation input model.

    Parameters are normalized, but prompt provenance is the original submission. This is not an exact replay.
    Submission-only fields are dropped, and ``overrides`` replaces the fields whose stored form differs from
    the submitted one.
    """
    fields_by_name = {key: value for key, value in input_model.items() if key not in SUBMISSION_ONLY_FIELDS}
    fields_by_name["prompt"] = fields.String(
        description="Original submitted prompt before styles/moderation; omitted when unavailable on legacy requests.",
    )
    fields_by_name.update(overrides or {})
    return api.model(name, fields_by_name)


class UTCDateTime(fields.DateTime):
    """ISO 8601 timestamp that always carries an explicit ``+00:00`` offset.

    Timestamps are stored as naive UTC. flask-restx formats a naive value without an offset, which clients then read
    as their local time, so a naive value is marked as UTC before formatting.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(dt_format="iso8601", **kwargs)

    @override
    def format_iso8601(self, dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()


class Parsers:
    def __init__(self):
        # A Basic parser which only expects a Client-Agent
        self.basic_parser = reqparse.RequestParser()
        self.basic_parser.add_argument(
            "Client-Agent",
            default="unknown:0:unknown",
            type=str,
            required=False,
            help="The client name and version",
            location="headers",
        )

        # A Basic parser which only expects a Client-Agent and an API Key
        self.apikey_parser = reqparse.RequestParser()
        self.apikey_parser.add_argument("apikey", type=str, required=True, help="A mod API key.", location="headers")
        self.apikey_parser.add_argument(
            "Client-Agent",
            default="unknown:0:unknown",
            type=str,
            required=False,
            help="The client name and version",
            location="headers",
        )

        self.generate_parser = reqparse.RequestParser()
        self.generate_parser.add_argument(
            "apikey",
            type=str,
            required=True,
            help="The API Key corresponding to a registered user.",
            location="headers",
        )
        self.generate_parser.add_argument(
            "Client-Agent",
            default="unknown:0:unknown",
            type=str,
            required=False,
            help="The client name and version",
            location="headers",
        )
        self.generate_parser.add_argument(
            "prompt",
            type=str,
            required=True,
            help="The prompt to generate from.",
            location="json",
        )
        self.generate_parser.add_argument(
            "params",
            type=dict,
            required=False,
            help="Extra generate params to send to the worker.",
            location="json",
        )
        self.generate_parser.add_argument(
            "extra_source_images",
            type=list,
            required=False,
            help="Extra images to send to the worker to processing",
            location="json",
        )
        self.generate_parser.add_argument(
            "trusted_workers",
            type=bool,
            required=False,
            default=False,
            help=f"When true, only {horde_title} trusted workers will serve this request. "
            "When False, Evaluating workers will also be used.",
            location="json",
        )
        self.generate_parser.add_argument(
            "validated_backends",
            type=bool,
            required=False,
            default=False,
            help=f"When true, only inference backends that are validated by the {horde_title} devs will serve this request. "
            "When False, non-validated backends will also be used which can increase speed but "
            "you may end up with unexpected results.",
            location="json",
        )
        self.generate_parser.add_argument(
            "workers",
            type=list,
            required=False,
            help="If specified, only the worker with this ID will be able to generate this prompt.",
            location="json",
        )
        self.generate_parser.add_argument(
            "worker_blacklist",
            type=bool,
            required=False,
            default=False,
            help="If true, the worker list will be treated as a blacklist instead of a whitelist.",
            location="json",
        )
        self.generate_parser.add_argument(
            "nsfw",
            type=bool,
            default=True,
            required=False,
            help=(
                "Marks that this request expects or allows NSFW content. Only workers with the nsfw flag active will pick this request up."
            ),
            location="json",
        )
        self.generate_parser.add_argument(
            "slow_workers",
            type=bool,
            default=True,
            required=False,
            help="When True, allows slower workers to pick up this request. Disabling this incurs an extra kudos cost.",
            location="json",
        )
        self.generate_parser.add_argument(
            "extra_slow_workers",
            type=bool,
            default=False,
            required=False,
            help="When True, allows very slower workers to pick up this request. Use this when you don't mind waiting a lot.",
            location="json",
        )
        self.generate_parser.add_argument(
            "dry_run",
            type=bool,
            default=False,
            required=False,
            help="When true, the endpoint will simply return the cost of the request in kudos and exit.",
            location="json",
        )
        self.generate_parser.add_argument(
            "proxied_account",
            type=str,
            required=False,
            help=(
                "If using a service account as a proxy, provide this value to identify "
                "the actual account from which this request is coming from."
            ),
            location="json",
        )
        self.generate_parser.add_argument(
            "disable_batching",
            type=bool,
            default=False,
            required=False,
            location="json",
        )
        self.generate_parser.add_argument(
            "allow_downgrade",
            type=bool,
            default=False,
            required=False,
            location="json",
        )
        self.generate_parser.add_argument("webhook", type=str, required=False, location="json")
        self.generate_parser.add_argument("style", type=str, required=False, location="json")
        # Both gentypes accept these, since a style of either type can declare the placeholders they fill.
        self.generate_parser.add_argument(
            "template_fields",
            type=dict,
            required=False,
            help="Values for the placeholders the requested style's prompt accepts, keyed by field name.",
            location="json",
        )

        # The parser for RequestPop
        self.job_pop_parser = reqparse.RequestParser()
        self.job_pop_parser.add_argument(
            "apikey",
            type=str,
            required=True,
            help="The API Key corresponding to a registered user.",
            location="headers",
        )
        self.job_pop_parser.add_argument(
            "name",
            type=str,
            required=True,
            help="The worker's unique name, to track contributions.",
            location="json",
        )
        self.job_pop_parser.add_argument(
            "priority_usernames",
            type=list,
            required=False,
            help="The usernames which get priority use on this worker.",
            location="json",
        )
        self.job_pop_parser.add_argument(
            "nsfw",
            type=bool,
            default=True,
            required=False,
            help="Marks that this worker is capable of generating NSFW content.",
            location="json",
        )
        self.job_pop_parser.add_argument(
            "models",
            type=list,
            required=False,
            help="The models currently available on this worker.",
            location="json",
        )
        self.job_pop_parser.add_argument(
            "bridge_agent",
            type=str,
            required=False,
            default="unknown:0:unknown",
            location="json",
        )
        self.job_pop_parser.add_argument(
            "threads",
            type=int,
            required=False,
            default=1,
            help="How many threads this worker is running. This is used to accurately the current power available in the horde.",
            location="json",
        )
        self.job_pop_parser.add_argument(
            "require_upfront_kudos",
            type=bool,
            required=False,
            default=False,
            help=(
                "If True, this worker only receives a request when its requester has enough kudos to pay for it "
                "or the request already holds its kudos upfront. Trusted users, financial supporters and the users "
                "listed in priority_usernames are exempt."
            ),
            location="json",
        )
        self.job_pop_parser.add_argument(
            "amount",
            type=int,
            required=False,
            default=1,
            help="How many jobvs to pop at the same time",
            location="json",
        )
        self.job_pop_parser.add_argument(
            "extra_slow_worker",
            type=bool,
            default=False,
            required=False,
            location="json",
        )

        self.job_submit_parser = reqparse.RequestParser()
        self.job_submit_parser.add_argument(
            "apikey",
            type=str,
            required=True,
            help="The worker's owner API key.",
            location="headers",
        )
        self.job_submit_parser.add_argument(
            "id",
            type=str,
            required=True,
            help="The processing generation uuid.",
            location="json",
        )
        self.job_submit_parser.add_argument(
            "generation",
            type=str,
            required=True,
            help="The generated output.",
            location="json",
        )
        self.job_submit_parser.add_argument(
            "state",
            type=str,
            required=False,
            default="ok",
            help="The state of this returned generation.",
            location="json",
        )
        self.job_submit_parser.add_argument(
            "gen_metadata",
            type=list,
            required=False,
            help="Metadata about this job such as defaulted components due to failures.",
            location="json",
        )

        # Style Parsers
        self.style_parser = reqparse.RequestParser()
        self.style_parser.add_argument(
            "apikey",
            type=str,
            required=True,
            help="The API Key corresponding to a registered user.",
            location="headers",
        )
        self.style_parser.add_argument(
            "Client-Agent",
            default="unknown:0:unknown",
            type=str,
            required=False,
            help="The client name and version",
            location="headers",
        )
        self.style_parser.add_argument(
            "name",
            type=str,
            required=True,
            help="The name of the style.",
            location="json",
        )
        self.style_parser.add_argument(
            "info",
            type=str,
            required=False,
            help="Extra information about this style.",
            location="json",
        )
        self.style_parser.add_argument(
            "prompt",
            type=str,
            required=False,
            default="{p}{np}",
            help="The prompt to generate from.",
            location="json",
        )
        self.style_parser.add_argument(
            "params",
            type=dict,
            required=False,
            help="Extra generate params to send to the worker.",
            location="json",
        )
        self.style_parser.add_argument(
            "public",
            type=bool,
            default=True,
            required=False,
            location="json",
        )
        self.style_parser.add_argument(
            "nsfw",
            type=bool,
            default=False,
            required=False,
            location="json",
        )
        self.style_parser.add_argument(
            "tags",
            type=list,
            required=False,
            help="Tags describing this style. Can be used for style discovery.",
            location="json",
        )
        self.style_parser.add_argument(
            "models",
            type=list,
            required=False,
            help="Tags describing this style. Can be used for style discovery.",
            location="json",
        )
        self.style_parser.add_argument(
            "sharedkey",
            type=str,
            required=False,
            help="The UUID of a shared key which will be used to generate with this style if active.",
            location="json",
        )
        self.style_parser_patch = reqparse.RequestParser()
        self.style_parser_patch.add_argument(
            "apikey",
            type=str,
            required=True,
            help="The API Key corresponding to a registered user.",
            location="headers",
        )
        self.style_parser_patch.add_argument(
            "Client-Agent",
            default="unknown:0:unknown",
            type=str,
            required=False,
            help="The client name and version",
            location="headers",
        )
        self.style_parser_patch.add_argument(
            "name",
            type=str,
            required=False,
            help="The name of the style.",
            location="json",
        )
        self.style_parser_patch.add_argument(
            "info",
            type=str,
            required=False,
            help="Extra information about this style.",
            location="json",
        )
        self.style_parser_patch.add_argument(
            "prompt",
            type=str,
            required=False,
            help="The prompt to generate from.",
            location="json",
        )
        self.style_parser_patch.add_argument(
            "params",
            type=dict,
            required=False,
            help="Extra generate params to send to the worker.",
            location="json",
        )
        # The patch parser sets no defaults: a PATCH only sends the fields it changes, so an omitted
        # argument has to arrive as None instead of the value a newly created style gets.
        self.style_parser_patch.add_argument(
            "public",
            type=bool,
            required=False,
            location="json",
        )
        self.style_parser_patch.add_argument(
            "nsfw",
            type=bool,
            required=False,
            location="json",
        )
        self.style_parser_patch.add_argument(
            "tags",
            type=list,
            required=False,
            help="Tags describing this style. Can be used for style discovery.",
            location="json",
        )
        self.style_parser_patch.add_argument(
            "models",
            type=list,
            required=False,
            help="Tags describing this style. Can be used for style discovery.",
            location="json",
        )
        self.style_parser_patch.add_argument(
            "sharedkey",
            type=str,
            required=False,
            help="The UUID of a shared key which will be used to generate with this style if active.",
            location="json",
        )
        # Both style types accept these two, but what a policy may talk about differs between them, so
        # each type validates the value against the params model of its own requests.
        for style_parser in (self.style_parser, self.style_parser_patch):
            style_parser.add_argument(
                "parameter_policy",
                type=dict,
                required=False,
                help="Which generate params a request under this style may set, and the ceilings it may not exceed.",
                location="json",
            )
            style_parser.add_argument(
                "template_fields",
                type=list,
                required=False,
                help="The placeholders this style's prompt accepts from the request.",
                location="json",
            )


class Models:
    def __init__(self, api):
        self.response_model_wp_status_lite = api.model(
            "RequestStatusCheck",
            {
                "finished": fields.Integer(description="The amount of finished jobs in this request."),
                "processing": fields.Integer(description="The amount of still processing jobs in this request."),
                "restarted": fields.Integer(
                    description="The amount of jobs that timed out and had to be restarted or were reported as failed by a worker.",
                ),
                "waiting": fields.Integer(description="The amount of jobs waiting to be picked up by a worker."),
                "done": fields.Boolean(description="True when all jobs in this request are done. Else False."),
                "faulted": fields.Boolean(
                    default=False,
                    description="True when this request caused an internal server error and could not be completed.",
                ),
                "wait_time": fields.Integer(
                    description=(
                        "A horde-wide estimate of the seconds needed to generate all jobs in this request. "
                        "It is not restricted to workers eligible for this request."
                    ),
                ),
                "queue_position": fields.Integer(
                    description=(
                        "The position in the horde-wide request queue, determined by relative Kudos amounts. "
                        "It is not a position in a compatibility-specific worker queue."
                    ),
                ),
                "kudos": fields.Float(description="The amount of total Kudos this request has consumed until now."),
                "is_possible": fields.Boolean(
                    default=True,
                    description="If False, this request will not be able to be completed with the pool of workers currently available.",
                ),
                "eligible_workers": fields.Integer(
                    default=0,
                    description=(
                        "The number of recently active workers that currently pass all known capability gates for this request. "
                        "Eligible workers may still be busy."
                    ),
                ),
                "eligible_worker_threads": fields.Integer(
                    default=0,
                    description="The total advertised generation threads across eligible workers. These threads may still be busy.",
                ),
                "might_stall": fields.Boolean(
                    default=False,
                    description=(
                        "True when newly arrived compatible work has persistently entered ahead of this request faster than "
                        "eligible workers clear work, every observed opportunity was assigned to preceding work, and that work "
                        "still occupies the eligible pool. Finite existing backlog does not trigger this signal. False can mean "
                        "that pressure is draining or that there is not yet enough evidence."
                    ),
                ),
            },
        )
        self.response_model_worker_details_lite = api.model(
            "WorkerDetailsLite",
            {
                "type": fields.String(
                    example="image",
                    description="The Type of worker this is.",
                    enum=["image", "text", "interrogation"],
                ),
                "name": fields.String(description="The Name given to this worker."),
                "id": fields.String(description="The UUID of this worker."),
                "online": fields.Boolean(description="True if the worker has checked-in the past 5 minutes."),
            },
        )
        self.response_model_team_details_lite = api.model(
            "TeamDetailsLite",
            {
                "name": fields.String(description="The Name given to this team."),
                "id": fields.String(description="The UUID of this team."),
            },
        )
        self.response_model_active_model_lite = api.model(
            "ActiveModelLite",
            {
                "name": fields.String(description="The Name of a model available by workers in this horde."),
                "count": fields.Integer(description="How many worker threads in this horde are running this model."),
            },
        )
        self.response_model_generation_result = api.model(
            "Generation",
            {
                "worker_id": fields.String(
                    title="Worker ID",
                    description="The UUID of the worker which generated this image.",
                    min_length=36,
                    max_length=36,
                ),
                "worker_name": fields.String(
                    title="Worker Name",
                    description="The name of the worker which generated this image.",
                ),
                "model": fields.String(
                    title="Generation Model",
                    description="The model which generated this image.",
                ),
                "state": fields.String(
                    title="Generation State",
                    required=True,
                    default="ok",
                    enum=["ok", "censored", "csam"],
                    description="OBSOLETE (Use the gen_metadata field). The state of this generation.",
                ),
            },
        )
        self.response_model_wp_status_full = api.inherit(
            "RequestStatus",
            self.response_model_wp_status_lite,
            {
                "generations": fields.List(fields.Nested(self.response_model_generation_result)),
            },
        )
        self.response_model_warning = api.model(
            "RequestSingleWarning",
            {
                "code": fields.String(description="A unique identifier for this warning.", enum=[i.name for i in WarningMessage]),
                "message": fields.String(
                    description="Something that you should be aware about this request, in plain text.",
                    min_length=1,
                ),
            },
        )
        self.response_model_async = api.model(
            "RequestAsync",
            {
                "id": fields.String(
                    description="The UUID of the request. Use this to retrieve the request status in the future.",
                ),
                "kudos": fields.Float(
                    description=(
                        "The expected kudos consumption for this request. For a text or chat request, this is the most "
                        "the request can be charged, which is also the amount held upfront when the request needs kudos "
                        "upfront."
                    ),
                ),
                "message": fields.String(
                    default=None,
                    description="Any extra information from the horde about this request.",
                ),
                "warnings": fields.List(fields.Nested(self.response_model_warning)),
            },
        )
        self.response_model_resolved_style = api.model(
            "ResolvedRequestStyle",
            {
                "id": fields.String(description="The UUID of the style that was applied."),
                "name": fields.String(description="The name of the style that was applied."),
            },
        )
        # Both gentypes report the same four keys and each adds what only it has.
        self.response_model_resolved_request = api.model(
            "ResolvedRequest",
            {
                "prompt": fields.String(description="The prompt as it will be sent, after any style templating."),
                "params": fields.Raw(description="The params the request will run under, after the style and its ceilings."),
                "models": fields.List(fields.String(description="A model this request will accept.")),
                "style": fields.Nested(
                    self.response_model_resolved_style,
                    allow_null=True,
                    skip_none=True,
                    description="The style that was applied, or null when none was.",
                ),
            },
        )
        self.response_model_generation_payload = api.model(
            "ModelPayload",
            {
                "prompt": fields.String(
                    description="The prompt which will be sent to the horde against which to run inference.",
                ),
                "n": fields.Integer(example=1, description="The amount of images to generate."),
                "seed": fields.String(description="The seed to use to generete this request."),
            },
        )
        self.response_model_generations_skipped = api.model(
            "NoValidRequestFound",
            {
                "worker_id": fields.Integer(
                    description="How many waiting requests were skipped because they demanded a specific worker.",
                    min=0,
                ),
                "performance": fields.Integer(
                    description="How many waiting requests were skipped because they required higher performance.",
                    min=0,
                ),
                "nsfw": fields.Integer(
                    description=(
                        "How many waiting requests were skipped because they demanded a nsfw generation which this worker does not provide."
                    ),
                    min=0,
                ),
                "blacklist": fields.Integer(
                    description=(
                        "How many waiting requests were skipped because "
                        "they demanded a generation with a word that this worker does not accept."
                    ),
                    min=0,
                ),
                "untrusted": fields.Integer(
                    description=("How many waiting requests were skipped because they demanded a trusted worker which this worker is not."),
                    min=0,
                ),
                "models": fields.Integer(
                    example=0,
                    description=(
                        "How many waiting requests were skipped because they demanded a different model than what this worker provides."
                    ),
                    min=0,
                ),
                "bridge_version": fields.Integer(
                    example=0,
                    description=(
                        "How many waiting requests were skipped because they require a higher version of the bridge "
                        "than this worker is running (upgrade if you see this in your skipped list)."
                    ),
                    min=0,
                ),
                "kudos": fields.Integer(
                    description=(
                        "How many waiting requests were skipped because the user "
                        "didn't have enough kudos when this worker requires upfront kudos."
                    ),
                ),
            },
        )

        self.response_model_job_pop = api.model(
            "GenerationPayload",
            {
                "payload": fields.Nested(self.response_model_generation_payload, skip_none=True),
                "id": fields.String(description="The UUID for this generation."),
                "ttl": fields.Integer(description="The amount of seconds before this job is considered stale and aborted."),
                "skipped": fields.Nested(self.response_model_generations_skipped, skip_none=True),
            },
        )
        self.input_model_job_submit = api.model(
            "SubmitInput",
            {
                "id": fields.String(
                    required=True,
                    description="The UUID of this generation.",
                    example="00000000-0000-0000-0000-000000000000",
                ),
                "generation": fields.String(
                    example="R2",
                    required=False,
                    description="R2 result was uploaded to R2, else the string of the result.",
                ),
                "state": fields.String(
                    title="Generation State",
                    required=False,
                    default="ok",
                    enum=["ok", "censored", "faulted", "csam"],
                    description="The state of this generation.",
                ),
            },
        )
        self.response_model_job_submit = api.model(
            "GenerationSubmitted",
            {
                "reward": fields.Float(
                    example=10.0,
                    description="The amount of kudos gained for submitting this request.",
                ),
            },
        )

        self.response_model_kudos_transfer = api.model(
            "KudosTransferred",
            {
                "transferred": fields.Float(example=100, description="The amount of Kudos tranferred."),
            },
        )
        self.response_model_kudos_award = api.model(
            "KudosAwarded",
            {
                "awarded": fields.Float(example=100, description="The amount of Kudos awarded."),
            },
        )

        self.response_model_admin_maintenance = api.model(
            "MaintenanceModeSet",
            {
                "maintenance_mode": fields.Boolean(example=True, description="The current state of maintenance_mode."),
            },
        )

        self.response_model_worker_kudos_details = api.model(
            "WorkerKudosDetails",
            {
                "generated": fields.Float(
                    description="How much Kudos this worker has received for generating images.",
                ),
                "uptime": fields.Integer(
                    description="How much Kudos this worker has received for staying online longer.",
                ),
            },
        )
        self.input_model_job_pop = api.model(
            "PopInput",
            {
                "name": fields.String(description="The Name of the Worker."),
                "priority_usernames": fields.List(
                    fields.String(description="Users with priority to use this worker."),
                ),
                "nsfw": fields.Boolean(
                    default=False,
                    description="Whether this worker can generate NSFW requests or not.",
                ),
                "models": fields.List(
                    fields.String(
                        description="Which models this worker is serving.",
                        min_length=3,
                        max_length=255,
                    ),
                ),
                "bridge_agent": fields.String(
                    required=False,
                    default="unknown:0:unknown",
                    example=f"{horde_title} Worker reGen:4.1.0:https://github.com/Haidra-Org/horde-worker-reGen",
                    description="The worker name, version and website.",
                    max_length=1000,
                ),
                "threads": fields.Integer(
                    default=1,
                    description=(
                        "How many threads this worker is running. This is used to accurately the current power available in the horde."
                    ),
                    min=1,
                    max=50,
                ),
                "require_upfront_kudos": fields.Boolean(
                    example=False,
                    default=False,
                    description=(
                        "If True, this worker only receives a request when its requester has enough kudos to pay "
                        "for it or the request already holds its kudos upfront. Trusted users, financial supporters and "
                        "the users listed in priority_usernames are exempt."
                    ),
                ),
                "amount": fields.Integer(
                    default=1,
                    required=False,
                    description="How many jobvs to pop at the same time",
                    min=1,
                    max=20,
                ),
                "extra_slow_worker": fields.Boolean(
                    default=True,
                    description=(
                        "If True, marks the worker as very slow. You should only use this if your mps/s is lower than 0.1."
                        "Extra slow workers are excluded from normal requests but users can opt in to use them."
                    ),
                ),
            },
        )

        self.response_model_message = api.model(
            "ResponseModelMessagePop",
            {
                "id": fields.String(
                    description="The ID of this message",
                    example="00000000-0000-0000-0000-000000000000",
                    required=True,
                ),
                "message": fields.String(
                    description="The message sent",
                    example="Hello Worker!",
                    required=True,
                ),
                "origin": fields.String(
                    description="The origin of this message. Typically this will be the horde moderators.",
                    example="moderator",
                ),
                "expiry": fields.DateTime(
                    dt_format="rfc822",
                    description="The date at which this message will expire.",
                    required=True,
                ),
            },
        )

        self.response_model_message_full = api.inherit(
            "ResponseModelMessage",
            self.response_model_message,
            {
                "worker_id": fields.String(
                    description="The ID of the worker this message is intended for.",
                    example="00000000-0000-0000-0000-000000000000",
                    required=True,
                    min_length=36,
                    max_length=36,
                ),
                "user_id": fields.String(
                    description="The ID of owning user",
                    example="00000000-0000-0000-0000-000000000000",
                    required=True,
                ),
                "created": fields.DateTime(
                    dt_format="rfc822",
                    description="The date at which this message was created.",
                    required=True,
                ),
            },
        )
        self.response_model_worker_chat_limits = api.model(
            "WorkerChatLimits",
            {
                "max_context_length": fields.Integer(
                    description="The largest context, rendered messages and reply together, a chat job may need.",
                ),
                "max_length": fields.Integer(description="The most tokens the worker generates for a chat job."),
                "tools_max_temperature": fields.Float(
                    default=None,
                    description=(
                        "The highest temperature the backend applies as sent when tools are present. Null means "
                        "every temperature is applied as sent."
                    ),
                ),
            },
        )
        # Mirrors the chat declaration fields of the text pop, so a worker's details read back what it declared.
        self.response_model_worker_chat_details = api.model(
            "WorkerChatDetails",
            {
                "model_id": fields.String(description="The model the worker serves chat jobs with."),
                "features": fields.List(
                    fields.String,
                    description="The chat features and guarantees the worker declared, from the pop's chat_features.",
                ),
                "limits": fields.Nested(
                    self.response_model_worker_chat_limits,
                    description="The limits chat jobs run under, in place of max_context_length and max_length.",
                ),
                "image_transports": fields.List(
                    fields.String,
                    description="How the worker accepts a chat job's images. Empty means the worker takes no images.",
                ),
            },
        )

        self.response_model_worker_details = api.inherit(
            "WorkerDetails",
            self.response_model_worker_details_lite,
            {
                "requests_fulfilled": fields.Integer(description="How many images this worker has generated."),
                "kudos_rewards": fields.Float(description="How many Kudos this worker has been rewarded in total."),
                "kudos_details": fields.Nested(self.response_model_worker_kudos_details),
                "performance": fields.String(
                    description="The average performance of this worker in human readable form.",
                ),
                "threads": fields.Integer(description="How many threads this worker is running."),
                "uptime": fields.Integer(
                    description=f"The amount of seconds this worker has been online for this {horde_title}.",
                ),
                "maintenance_mode": fields.Boolean(
                    example=False,
                    description="When True, this worker will not pick up any new requests.",
                ),
                "paused": fields.Boolean(
                    example=False,
                    description="(Privileged) When True, this worker not be given any new requests.",
                ),
                "info": fields.String(
                    description="Extra information or comments about this worker provided by its owner.",
                    example="https://dbzer0.com",
                    default=None,
                ),
                "nsfw": fields.Boolean(
                    default=False,
                    description="Whether this worker can generate NSFW requests or not.",
                ),
                "owner": fields.String(
                    example="username#1",
                    description="Privileged or public if the owner has allowed it. The alias of the owner of this worker.",
                ),
                "ipaddr": fields.String(
                    example="username#1",
                    description="Privileged. The last known IP this worker has connected from.",
                ),
                "trusted": fields.Boolean(description="The worker is trusted to return valid generations."),
                "flagged": fields.Boolean(
                    description=(
                        "The worker's owner has been flagged for suspicious activity. This worker will not be given any jobs to process."
                    ),
                ),
                "suspicious": fields.Integer(
                    example=0,
                    description="(Privileged) How much suspicion this worker has accumulated.",
                ),
                "uncompleted_jobs": fields.Integer(
                    example=0,
                    description="How many jobs this worker has left uncompleted after it started them.",
                ),
                "nonconformant_replies": fields.Integer(
                    example=0,
                    description=(
                        "How many chat replies the horde refused because they broke a strict request's tool_choice or "
                        "response_format. These faulted jobs earn no kudos and do not count as uncompleted jobs."
                    ),
                ),
                "models": fields.List(fields.String(description="Which models this worker if offering.")),
                "forms": fields.List(fields.String(description="Which forms this worker if offering.")),
                "annotation_types": fields.List(
                    fields.String(description="Which annotation control types this worker is offering."),
                ),
                "team": fields.Nested(
                    self.response_model_team_details_lite,
                    "The Team to which this worker is dedicated.",
                ),
                "contact": fields.String(
                    example="email@example.com",
                    description=("(Privileged) Contact details for the horde admins to reach the owner of this worker in emergencies."),
                    min_length=5,
                    max_length=500,
                ),
                "bridge_agent": fields.String(
                    required=True,
                    default="unknown:0:unknown",
                    example="AI Horde Worker reGen:4.1.0:https://github.com/Haidra-Org/horde-worker-reGen",
                    description="The bridge agent name, version and website.",
                    max_length=1000,
                ),
                "max_pixels": fields.Integer(
                    example=262144,
                    description="The maximum pixels in resolution this worker can generate.",
                ),
                "megapixelsteps_generated": fields.Float(
                    description="How many megapixelsteps this worker has generated until now.",
                ),
                "img2img": fields.Boolean(
                    default=None,
                    description="If True, this worker supports and allows img2img requests.",
                ),
                "painting": fields.Boolean(
                    default=None,
                    description="If True, this worker supports and allows inpainting requests.",
                ),
                "post-processing": fields.Boolean(
                    default=None,
                    description="If True, this worker supports and allows post-processing requests.",
                ),
                "lora": fields.Boolean(
                    default=None,
                    description="If True, this worker supports and allows lora requests.",
                ),
                "controlnet": fields.Boolean(
                    default=None,
                    description="If True, this worker supports and allows controlnet requests.",
                ),
                "extended_controlnet": fields.Boolean(
                    default=None,
                    description="If True, this worker supports and allows extended controlnet control types.",
                ),
                "sdxl_controlnet": fields.Boolean(
                    default=None,
                    description="If True, this worker supports and allows SDXL controlnet requests.",
                ),
                "accepts_chat_jobs": fields.Boolean(
                    default=None,
                    description="If True, this worker will pick up structured chat jobs.",
                ),
                "accepts_prompt_jobs": fields.Boolean(
                    default=None,
                    description="If True, this worker will pick up plain text jobs.",
                ),
                "chat": fields.Nested(
                    self.response_model_worker_chat_details,
                    default=None,
                    allow_null=True,
                    description="The chat declaration from this text worker's last pop. Absent when it does not accept chat jobs.",
                ),
                "max_length": fields.Integer(
                    example=80,
                    description="The maximum tokens this worker can generate.",
                ),
                "max_context_length": fields.Integer(
                    example=80,
                    description="The maximum tokens this worker can read.",
                ),
                "tokens_generated": fields.Float(description="How many tokens this worker has generated until now."),
                "messages": fields.List(fields.Nested(self.response_model_message_full, skip_none=True)),
            },
        )

        # The paged worker lists send their body as stored bytes and do not marshal it, so this model documents the
        # body only. Each row is marshalled with response_model_worker_details and skip_none when it is stored.
        self.response_model_worker_page = api.model(
            "WorkerPage",
            {
                "workers": fields.List(
                    fields.Nested(self.response_model_worker_details, skip_none=True),
                    description=(
                        "The workers on this page, in the requested order. Each entry has the same fields as the response "
                        "of /v2/workers/{id} for that worker, with the same API key."
                    ),
                ),
                "next_cursor": fields.String(
                    description="Pass as cursor, with the same sort, to read the next page. It is null on the last page.",
                ),
                "total": fields.Integer(
                    description="How many registered workers pass the filters, across all pages, when this page was read.",
                ),
            },
        )

        self.input_model_worker_modify = api.model(
            "ModifyWorkerInput",
            {
                "maintenance": fields.Boolean(description="Set to true to put this worker into maintenance."),
                "maintenance_msg": fields.String(
                    description=(
                        "if maintenance is True, you can optionally provide a message to be used "
                        "instead of the default maintenance message, so that the owner is informed."
                    ),
                ),
                "paused": fields.Boolean(description="(Mods only) Set to true to pause this worker."),
                "info": fields.String(
                    description=(
                        "You can optionally provide a server note which will be seen in the server details. No profanity allowed!"
                    ),
                    max_length=1000,
                ),
                "name": fields.String(
                    description="When this is set, it will change the worker's name. No profanity allowed!",
                    min_length=5,
                    max_length=100,
                ),
                "team": fields.String(
                    example="0bed257b-e57c-4327-ac64-40cdfb1ac5e6",
                    description=(
                        "The team towards which this worker contributes kudos.  "
                        "It an empty string ('') is passed, it will leave the worker without a team. No profanity allowed!"
                    ),
                    max_length=36,
                ),
            },
        )

        self.response_model_worker_modify = api.model(
            "ModifyWorker",
            {
                "maintenance": fields.Boolean(
                    description=(
                        "The new state of the 'maintenance' var for this worker. When True, this worker will not pick up any new requests."
                    ),
                ),
                "paused": fields.Boolean(
                    description=(
                        "The new state of the 'paused' var for this worker. When True, this worker will not be given any new requests."
                    ),
                ),
                "info": fields.String(description="The new state of the 'info' var for this worker."),
                "name": fields.String(description="The new name for this this worker."),
                "team": fields.String(example="Direct Action", description="The new team of this worker."),
            },
        )

        self.response_model_user_kudos_details = api.model(
            "UserKudosDetails",
            {
                "accumulated": fields.Float(
                    default=0,
                    description="The ammount of Kudos accumulated or used for generating images.",
                ),
                "gifted": fields.Float(
                    default=0,
                    description="The amount of Kudos this user has given to other users.",
                ),
                "donated": fields.Float(
                    default=0,
                    description="The amount of Kudos this user has donated to public goods accounts like education.",
                ),
                "admin": fields.Float(
                    default=0,
                    description=f"The amount of Kudos this user has been given by the {horde_title} admins.",
                ),
                "received": fields.Float(
                    default=0,
                    description="The amount of Kudos this user has been given by other users.",
                ),
                "recurring": fields.Float(
                    default=0,
                    description="The amount of Kudos this user has received from recurring rewards.",
                ),
                "awarded": fields.Float(
                    default=0,
                    description="The amount of Kudos this user has been awarded from things like rating images.",
                ),
                "styled": fields.Float(
                    default=0,
                    description="The amount of Kudos this user has been awarded for styling other people's requests.",
                ),
            },
        )

        sharedkey_policy_fields = {
            "scopes": fields.List(
                fields.String(enum=[scope.value for scope in SharedKeyScope]),
                required=False,
                min_items=1,
                description="Allowed request types. New keys allow both scopes by default.",
            ),
            "roles": fields.List(
                fields.String(enum=[role.value for role in SHAREDKEY_GRANTABLE_ROLES]),
                required=False,
                description=(
                    "Roles granted to this key. You can grant only permissions available to your account. "
                    "A key created without roles gets trusted when your account "
                    "can grant it, and does not get any other role. "
                    "Account restrictions still apply. You cannot grant the moderator, special or service role."
                ),
            ),
            "allowed_models": fields.List(
                fields.String(example="stable_diffusion", min_length=1, max_length=SharedKeyLimits.MAX_MODEL_NAME_CHARACTERS),
                required=False,
                min_items=1,
                max_items=SharedKeyLimits.MAX_ALLOWED_MODELS,
                description=(
                    "Allowed models. Text requests without models use this list. Image requests without models use "
                    "the default model, which must be on the list. If a style supplies both the key and the models, "
                    "the list does not apply. On update, omit this field to keep the list or send null to clear it."
                ),
            ),
            "allowed_workers": fields.List(
                fields.String(example="00000000-0000-0000-0000-000000000000"),
                required=False,
                min_items=1,
                max_items=SharedKeyLimits.MAX_ALLOWED_WORKERS,
                description=(
                    "Allowed worker IDs. Requests may select a subset of these workers. If a request lists workers, "
                    "worker_blacklist must be false. The list also applies when a style supplies the key. "
                    "On update, omit this field to keep the list or send null to clear it."
                ),
            ),
            "max_concurrency": fields.Integer(
                min=-1,
                max=SharedKeyLimits.MAX_CONCURRENCY,
                required=False,
                description=(
                    "Maximum number of generations waiting for a worker under this key. The account limit also applies. "
                    "-1 means only your account's limit applies."
                ),
            ),
        }
        self.input_model_sharedkey = api.model(
            "SharedKeyInput",
            {
                "kudos": fields.Integer(
                    min=-1,
                    max=50000000,
                    default=5000,
                    required=False,
                    description=(
                        "The Kudos limit assigned to this key. "
                        "If -1, then anyone with this key can use an unlimited amount of kudos from this account."
                    ),
                ),
                "expiry": fields.Integer(
                    min=-1,
                    default=-1,
                    example=30,
                    required=False,
                    description="The amount of days after which this key will expire. If -1, this key will not expire.",
                ),
                "name": fields.String(
                    min_length=3,
                    max_length=255,
                    required=False,
                    example="Mutual Aid",
                    description="A descriptive name for this key.",
                ),
                "max_image_pixels": fields.Integer(
                    min=-1,
                    max=4194304,
                    default=-1,
                    required=False,
                    description="The maximum amount of image pixels this key can generate per job. -1 means unlimited.",
                ),
                "max_image_steps": fields.Integer(
                    min=-1,
                    max=500,
                    default=-1,
                    required=False,
                    description="The maximum amount of image steps this key can use per job. -1 means unlimited.",
                ),
                "max_text_tokens": fields.Integer(
                    min=-1,
                    max=500,
                    default=-1,
                    required=False,
                    description="The maximum amount of text tokens this key can generate per job. -1 means unlimited.",
                ),
                **sharedkey_policy_fields,
                "allowed_networks": fields.List(
                    fields.String(example="203.0.113.0/24"),
                    required=False,
                    min_items=1,
                    max_items=SharedKeyLimits.MAX_ALLOWED_NETWORKS,
                    description=(
                        "Allowed IP addresses or CIDR ranges. An IPv6 range must contain the client's entire /64 network "
                        "to match. On update, omit this field to keep the list or send null to clear it."
                    ),
                ),
                "status": fields.String(
                    required=False,
                    enum=sorted(status.value for status in OWNER_SETTABLE_STATUSES),
                    description=(
                        "Set suspended_by_owner to suspend the key or active to reactivate it. Only a moderator can "
                        "reactivate a key suspended by a moderator."
                    ),
                ),
            },
        )

        sharedkey_usage_by_type = api.model(
            "SharedKeyActiveUsageByType",
            {
                "requests": fields.Integer(description="Requests with queued or processing work."),
                "queued": fields.Integer(description="Generations waiting for assignment."),
                "processing": fields.Integer(description="Generations currently assigned to workers."),
                "finished": fields.Integer(description="Completed generations within these active requests."),
                "oldest_queued_age": fields.Integer(
                    description="Age in seconds of the oldest request with queued work; zero when none are queued.",
                ),
            },
        )
        sharedkey_active_usage = api.model(
            "SharedKeyActiveUsage",
            {kind: fields.Nested(sharedkey_usage_by_type) for kind in ("image", "text")},
        )
        self.response_model_sharedkey_details = api.model(
            "SharedKeyDetails",
            {
                "id": fields.String(description="The SharedKey ID."),
                "active_usage": fields.Nested(
                    sharedkey_active_usage,
                    skip_none=True,
                    allow_null=True,
                    description="Aggregate outstanding work. Only included for the owner's personal API key on GET sharedkeys/{id}.",
                ),
                "username": fields.String(
                    description="The owning user's unique Username. It is a combination of their chosen alias plus their ID.",
                ),
                "name": fields.String(description="The Shared Key Name."),
                "kudos": fields.Integer(description="The Kudos limit assigned to this key."),
                "expiry": fields.DateTime(
                    dt_format="rfc822",
                    description="The date at which this API key will expire.",
                ),
                "utilized": fields.Integer(
                    description="How much kudos has been utilized via this shared key until now.",
                ),
                "max_image_pixels": fields.Integer(
                    description="The maximum amount of image pixels this key can generate per job. -1 means unlimited.",
                ),
                "max_image_steps": fields.Integer(
                    description="The maximum amount of image steps this key can use per job. -1 means unlimited.",
                ),
                "max_text_tokens": fields.Integer(
                    description="The maximum amount of text tokens this key can generate per job. -1 means unlimited.",
                ),
                **sharedkey_policy_fields,
                "status": fields.String(
                    enum=[status.value for status in SharedKeyStatus],
                    description="Current key status. A suspended status identifies who suspended the key.",
                ),
                "allowed_networks": fields.List(
                    fields.String(),
                    allow_null=True,
                    description="Allowed networks. Visible only to the owner and moderators.",
                ),
                "status_reason": fields.String(
                    allow_null=True,
                    description="Reason for the latest status change. Visible only to the owner and moderators.",
                ),
                "status_changed": fields.DateTime(
                    dt_format="rfc822",
                    allow_null=True,
                    description="Time of the latest status change. Visible only to the owner and moderators.",
                ),
            },
        )

        # Both style types use these two declarations in the same shape. Which params a policy may
        # list, lock or cap depends on the style's type, so 'overridable', 'locked' and 'ceilings'
        # are documented generically here and checked against that type's params model when a style is
        # created. The baselines in 'models' are published in the style contract for the same reason.
        self.model_style_model_policy = api.model(
            "StyleModelPolicy",
            {
                "chosen_by": fields.String(
                    required=False,
                    default=StyleModelChooser.STYLE.value,
                    enum=[chooser.value for chooser in StyleModelChooser],
                    description=(
                        f"Who chooses the models. Under '{StyleModelChooser.STYLE.value}' the style's models are used and "
                        f"the request's models are ignored. Under '{StyleModelChooser.REQUEST.value}' the request's "
                        "models are used when it sends any, and the style's models are used otherwise. An image "
                        "request that leaves out 'models' counts as sending the default model, so it sends an empty "
                        "list to use the style's models."
                    ),
                ),
                "baseline": fields.String(
                    required=False,
                    example="stable_diffusion_xl",
                    description=(
                        "Image styles only. The baseline required of every model chosen by the request. The style's "
                        "models must have it too. The accepted baselines are listed in the style contract."
                    ),
                ),
                "enforce_baseline": fields.Boolean(
                    required=False,
                    description=(
                        "Whether 'baseline' is enforced. Defaults to true when 'baseline' is set. When false, the "
                        "request may choose models with another baseline. Only accepted together with 'baseline'."
                    ),
                ),
            },
        )
        self.model_style_parameter_policy = api.model(
            "StyleParameterPolicy",
            {
                "override": fields.String(
                    required=False,
                    default=StyleParameterOverride.NONE.value,
                    enum=[mode.value for mode in StyleParameterOverride],
                    description=(
                        "Which of the request's params are kept when this style is applied. "
                        f"'{StyleParameterOverride.NONE.value}' uses the style's params as they are, "
                        f"'{StyleParameterOverride.LISTED.value}' accepts the params in 'overridable' and ignores "
                        f"the rest, '{StyleParameterOverride.ALL.value}' accepts any of them, and "
                        f"'{StyleParameterOverride.ALL_EXCEPT.value}' accepts any of them except the params in "
                        "'locked'. The ceilings apply under every mode."
                    ),
                ),
                "overridable": fields.List(
                    fields.String(description="A param of this style the request may set.", example="steps"),
                    required=False,
                    description=(
                        f"The params the request may set. Only read under the '{StyleParameterOverride.LISTED.value}' "
                        "override mode. Sending it under any other mode is rejected."
                    ),
                ),
                "locked": fields.List(
                    fields.String(description="A param of this style that the request cannot set.", example="sampler_name"),
                    required=False,
                    description=(
                        "The params that the request cannot set. A locked param sent by the request is ignored. Only "
                        f"read under the '{StyleParameterOverride.ALL_EXCEPT.value}' override mode. Sending it under "
                        "any other mode is rejected."
                    ),
                ),
                "ceilings": fields.Raw(
                    required=False,
                    example={"steps": 30},
                    description=(
                        "The largest value a request under this style may set, per param. A request above a ceiling "
                        "is refused rather than trimmed. Which params can be capped depends on the style's type, and "
                        "a ceiling is only accepted on a param the override mode lets the request set: 'n' under "
                        f"every mode, any cappable param under '{StyleParameterOverride.ALL.value}', any cappable param "
                        f"that is not in 'locked' under '{StyleParameterOverride.ALL_EXCEPT.value}', only the params "
                        f"in 'overridable' under '{StyleParameterOverride.LISTED.value}', and only 'n' under "
                        f"'{StyleParameterOverride.NONE.value}'."
                    ),
                ),
                # allow_null so a policy without the block is served without it, rather than with the
                # block's defaults filled in.
                "models": fields.Nested(
                    self.model_style_model_policy,
                    skip_none=True,
                    allow_null=True,
                    required=False,
                    description=(
                        "Whether the request may choose models, independent of the override mode. When "
                        "absent, the request's models are ignored and the style's are used."
                    ),
                ),
            },
        )
        self.model_style_template_field = api.model(
            "StyleTemplateField",
            {
                "name": fields.String(
                    required=True,
                    example="caption",
                    min_length=1,
                    max_length=TEMPLATE_FIELD_NAME_MAX_LENGTH,
                    description=(
                        "The placeholder in this style's prompt the request fills, written without braces. "
                        "Lowercase letters, digits and underscores, starting with a letter. "
                        f"{' and '.join(sorted(repr(reserved) for reserved in RESERVED_TEMPLATE_FIELD_NAMES))} "
                        "are filled by the horde and cannot be declared."
                    ),
                ),
                "description": fields.String(
                    required=True,
                    example="What the picture shows",
                    min_length=TEMPLATE_FIELD_DESCRIPTION_MIN_LENGTH,
                    max_length=TEMPLATE_FIELD_DESCRIPTION_MAX_LENGTH,
                    description="What this style expects in the placeholder.",
                ),
                "required": fields.Boolean(
                    required=False,
                    default=False,
                    description="When true, a request using this style has to supply this field.",
                ),
            },
        )
        self.model_style_contract_protected_pattern = api.model(
            "StyleContractProtectedPattern",
            {
                "pattern": fields.String(
                    description="A regular expression matching template text that is left exactly as written.",
                    example=PROTECTED_TEXT_PLACEHOLDER_PATTERN.pattern,
                ),
                "description": fields.String(description="What the matching text is for."),
            },
        )
        self.model_style_contract_model_policy = api.model(
            "StyleContractModelPolicy",
            {
                "chosen_by_values": fields.List(
                    fields.String(example=StyleModelChooser.REQUEST.value),
                    description="Every accepted value of 'models.chosen_by'.",
                ),
                "baselines": fields.List(
                    fields.String(example="stable_diffusion_xl"),
                    description="Every accepted value of 'models.baseline', or null for a type whose models do not have a baseline.",
                ),
            },
        )
        self.model_style_contract_type = api.model(
            "StyleContractStyleType",
            {
                "placeholders": fields.List(
                    fields.String(example="p"),
                    description="The placeholders the horde fills in this type's prompt template, written without braces.",
                ),
                "declared_fields_are_placeholders": fields.Boolean(
                    description=(
                        "Whether a placeholder declared in 'template_fields' is filled from the request's own 'template_fields' object."
                    ),
                ),
                "protected_patterns": fields.List(
                    fields.Nested(self.model_style_contract_protected_pattern),
                    description="Template text this type leaves alone, empty for a type that protects nothing.",
                ),
                "brace_handling": fields.String(description="What the braces in this type's prompt template mean."),
                "override_modes": fields.List(
                    fields.String(example=StyleParameterOverride.ALL_EXCEPT.value),
                    description="Every accepted value of 'override'.",
                ),
                "overridable_parameters": fields.List(
                    fields.String(example="steps"),
                    description="Every param a policy of this type may put in 'overridable'.",
                ),
                "lockable_parameters": fields.List(
                    fields.String(example="sampler_name"),
                    description="Every param accepted in 'locked' by a policy of this type.",
                ),
                "model_policy": fields.Nested(
                    self.model_style_contract_model_policy,
                    description="The values accepted in the 'models' block of a policy of this type.",
                ),
                "ceiling_parameters": fields.Raw(
                    example={"steps": {"minimum": 1, "maximum": 500}},
                    description=(
                        "The params a policy of this type may cap, each with the lowest and highest value its "
                        "ceiling may be set to. A null bound means the param has none."
                    ),
                ),
                "context_fit_modes": fields.List(
                    fields.String(example="grow"),
                    description=("How a request of this type may be sized against its prompt, or null for a type that cannot be sized."),
                ),
                "style_create_rate_limits": fields.List(
                    fields.String(example="20/hour"),
                    description=(
                        "Every limit a client creating a style of this type is held to; all of them apply at "
                        "once. A whitelisted service address is allowed more per second, but the hourly limit is "
                        "the same for every address."
                    ),
                ),
                "style_modify_rate_limits": fields.List(
                    fields.String(example="90/minute"),
                    description=(
                        "Every limit a client patching or deleting a style of this type is held to; all of them "
                        "apply at once, counted separately for each style and for PATCH and DELETE. A whitelisted "
                        "service address is allowed more."
                    ),
                ),
            },
        )
        self.response_model_style_contract = api.model(
            "StyleContract",
            {
                "schema_version": fields.Integer(
                    description=(
                        "What version of this contract is being served. It is raised whenever what is published "
                        "changes meaning, so a client can pin it and re-read the contract when it moves."
                    ),
                ),
                "text": fields.Nested(self.model_style_contract_type, description="What a text style may declare."),
                "image": fields.Nested(self.model_style_contract_type, description="What an image style may declare."),
            },
        )

        # TODO: Obsolete
        self.response_model_contrib_details = api.model(
            "ContributionsDetails",
            {
                "megapixelsteps": fields.Float(description="How many megapixelsteps this user has generated."),
                "fulfillments": fields.Integer(description="How many images this user has generated."),
            },
        )
        # TODO: Obsolete
        self.response_model_use_details = api.model(
            "UsageDetails",
            {
                "megapixelsteps": fields.Float(description="How many megapixelsteps this user has requested."),
                "requests": fields.Integer(description="How many images this user has requested."),
            },
        )

        self.response_model_monthly_kudos = api.model(
            "MonthlyKudos",
            {
                "amount": fields.Integer(description="How much recurring Kudos this user receives monthly."),
                "last_received": fields.DateTime(
                    dt_format="rfc822",
                    description="Last date this user received monthly Kudos.",
                ),
            },
        )

        self.response_model_user_thing_records = api.model(
            "UserThingRecords",
            {
                "megapixelsteps": fields.Float(
                    description="How many megapixelsteps this user has generated or requested.",
                    default=0,
                ),
                "tokens": fields.Integer(
                    description="How many token this user has generated or requested.",
                    default=0,
                ),
            },
        )

        self.response_model_user_amount_records = api.model(
            "UserAmountRecords",
            {
                "image": fields.Integer(
                    description="How many images this user has generated, requested or styled.",
                    default=0,
                ),
                "text": fields.Integer(
                    description="How many texts this user has generated, requested or styled.",
                    default=0,
                ),
                "interrogation": fields.Integer(
                    description="How many texts this user has generated or requested.",
                    default=0,
                ),
            },
        )

        self.response_model_user_records = api.model(
            "UserRecords",
            {
                "usage": fields.Nested(self.response_model_user_thing_records),
                "contribution": fields.Nested(self.response_model_user_thing_records),
                "fulfillment": fields.Nested(self.response_model_user_amount_records),
                "request": fields.Nested(self.response_model_user_amount_records),
                "style": fields.Nested(self.response_model_user_amount_records),
            },
        )

        self.response_model_user_active_generations = api.model(
            "UserActiveGenerations",
            {
                "text": fields.List(
                    fields.String(
                        description="(Privileged) The list of active text generation IDs requested by this user.",
                        example="00000000-0000-0000-0000-000000000000",
                    ),
                ),
                "image": fields.List(
                    fields.String(
                        description="(Privileged) The list of active image generation IDs requested by this user.",
                        example="00000000-0000-0000-0000-000000000000",
                    ),
                ),
                "alchemy": fields.List(
                    fields.String(
                        description="(Privileged) The list of active alchemy generation IDs requested by this user.",
                        example="00000000-0000-0000-0000-000000000000",
                    ),
                ),
            },
        )

        self.response_model_styles_short = api.model(
            "ResponseModelStylesShort",
            {
                "name": fields.String(
                    description="The unique name for this style",
                    example="db0#1::style::my awesome style",
                ),
                "id": fields.String(
                    description="The ID of this style",
                    example="00000000-0000-0000-0000-000000000000",
                ),
            },
        )

        self.response_model_styles_user = api.inherit(
            "ResponseModelStylesUser",
            self.response_model_styles_short,
            {
                "type": fields.String(
                    description="The style type, image or text",
                    enum=["image", "text"],
                ),
            },
        )

        self.response_model_user_details = api.model(
            "UserDetails",
            {
                "username": fields.String(
                    description="The user's unique Username. It is a combination of their chosen alias plus their ID.",
                ),
                "id": fields.Integer(description="The user unique ID. It is always an integer."),
                "kudos": fields.Float(
                    description=(
                        "The amount of Kudos this user has. The amount of Kudos determines the priority when requesting image generations."
                    ),
                ),
                "evaluating_kudos": fields.Float(
                    description=(
                        "(Privileged) The amount of Evaluating Kudos this untrusted user has from generations and uptime. "
                        "When this number reaches a prespecified threshold, they automatically become trusted."
                    ),
                ),
                "concurrency": fields.Integer(description="How many concurrent generations this user may request."),
                "worker_invited": fields.Integer(
                    description=(
                        f"Whether this user has been invited to join a worker to the {horde_title} and how many of them. "
                        "When 0, this user cannot add (new) workers to the horde."
                    ),
                ),
                "moderator": fields.Boolean(example=False, description=f"This user is a {horde_title} moderator."),
                "credential_type": fields.String(
                    enum=[credential_type.value for credential_type in CredentialType],
                    description=(
                        "Only returned by the lookup by API key. The kind of key the lookup was made with. For a "
                        "shared key the details are those of the key's owner, and the role fields (moderator, trusted, "
                        "flagged, service, education, customizer) are false whatever roles the owner holds."
                    ),
                ),
                "kudos_details": fields.Nested(self.response_model_user_kudos_details),
                "worker_count": fields.Integer(
                    description="How many workers this user has created (active or inactive).",
                ),
                "worker_ids": fields.List(
                    fields.String(
                        description="Privileged or public when the user has explicitly allows it to be public.",
                        example="00000000-0000-0000-0000-000000000000",
                        min_length=36,
                        max_length=36,
                    ),
                ),
                "styles": fields.List(fields.Nested(self.response_model_styles_user)),
                "sharedkey_ids": fields.List(
                    fields.String(
                        description="(Privileged) The list of shared key IDs created by this user.",
                        example="00000000-0000-0000-0000-000000000000",
                    ),
                ),
                "active_generations": fields.Nested(
                    self.response_model_user_active_generations,
                    skip_none=True,
                    description="Direct request IDs only. Requests funded by shared keys, including styles, are excluded.",
                ),
                "monthly_kudos": fields.Nested(self.response_model_monthly_kudos, skip_none=True),
                "trusted": fields.Boolean(
                    example=False,
                    description=f"This user is a trusted member of the {horde_title}.",
                ),
                "flagged": fields.Boolean(
                    example=False,
                    description="(Privileged) This user has been flagged for suspicious activity.",
                ),
                "vpn": fields.Boolean(
                    example=False,
                    description="(Privileged) This user has been given the VPN role.",
                ),
                "service": fields.Boolean(
                    example=False,
                    description="This is a service account used by a horde proxy.",
                ),
                "education": fields.Boolean(
                    example=False,
                    description="This is an education account used schools and universities.",
                ),
                "customizer": fields.Boolean(
                    example=False,
                    description=(
                        "When set to true, the user will be able to serve custom Stable Diffusion models "
                        f"which do not exist in the Official {horde_title} Model Reference."
                    ),
                ),
                "special": fields.Boolean(
                    example=False,
                    description="(Privileged) This user has been given the Special role.",
                ),
                "deleted": fields.Boolean(
                    example=False,
                    description="This user has been marked for deletion.",
                ),
                "suspicious": fields.Integer(
                    example=0,
                    description="(Privileged) How much suspicion this user has accumulated.",
                ),
                "pseudonymous": fields.Boolean(
                    example=False,
                    description="If true, this user has not registered using an oauth service.",
                ),
                "proxied_concurrency": fields.Integer(
                    description=(
                        "(Privileged) The maximum number of waiting generations per proxied_account of this service account. "
                        "They also count toward the account's concurrency. Null when the limit is off."
                    ),
                ),
                "contact": fields.String(
                    example="email@example.com",
                    description="(Privileged) Contact details for the horde admins to reach the user in case of emergency.",
                ),
                "admin_comment": fields.String(
                    example="User is sus",
                    description="(Privileged) Information about this users by the admins",
                ),
                "proxy_passkey": fields.String(
                    example="0000000000000000",
                    description="(Privileged) This service user's proxy passkey.",
                ),
                "account_age": fields.Integer(
                    example=60,
                    description="How many seconds since this account was created.",
                ),
                "usage": fields.Nested(self.response_model_use_details),  # TODO: OBSOLETE
                "contributions": fields.Nested(self.response_model_contrib_details),  # TODO: OBSOLETE
                "records": fields.Nested(self.response_model_user_records),  # TODO: OBSOLETE
            },
        )

        self.input_model_user_details = api.model(
            "ModifyUserInput",
            {
                "kudos": fields.Float(description="The amount of kudos to modify (can be negative)."),
                "concurrency": fields.Integer(
                    description="The amount of concurrent request this user can have.",
                    min=0,
                    max=500,
                ),
                "proxied_concurrency": fields.Integer(
                    description=(
                        "The maximum number of waiting generations per proxied_account of this service account. They also count "
                        "toward the account's concurrency. 0 removes the limit."
                    ),
                    min=0,
                    max=500,
                ),
                "usage_multiplier": fields.Float(
                    description="The amount by which to multiply the users kudos consumption.",
                    min=0.1,
                    max=10,
                ),
                "worker_invited": fields.Integer(
                    description=("Set to the amount of workers this user is allowed to join to the horde when in worker invite-only mode."),
                ),
                "moderator": fields.Boolean(
                    example=False,
                    description="Set to true to make this user a horde moderator.",
                ),
                "public_workers": fields.Boolean(
                    example=False,
                    description="Set to true to make this user display their worker IDs.",
                ),
                "monthly_kudos": fields.Integer(
                    description="When specified, will start assigning the user monthly kudos, starting now!",
                ),
                "username": fields.String(
                    description="When specified, will change the username. No profanity allowed!",
                    min_length=3,
                    max_length=100,
                ),
                "trusted": fields.Boolean(
                    example=False,
                    description="When set to true,the user and their servers will not be affected by suspicion.",
                ),
                "flagged": fields.Boolean(
                    example=False,
                    description=(
                        "When set to true, the user cannot tranfer kudos and all their workers are put into permanent maintenance."
                    ),
                ),
                "customizer": fields.Boolean(
                    example=False,
                    description=(
                        "When set to true, the user will be able to serve custom Stable Diffusion models "
                        f"which do not exist in the Official {horde_title} Model Reference."
                    ),
                ),
                "vpn": fields.Boolean(
                    example=False,
                    description=(
                        "When set to true, the user will be able to onboard workers behind a VPN. "
                        "This should be used as a temporary solution until the user is trusted."
                    ),
                ),
                "service": fields.Boolean(
                    example=False,
                    description="When set to true, the user is considered a service account proxying the requests for other users.",
                ),
                "education": fields.Boolean(
                    example=False,
                    description="When set to true, the user is considered an education account and some options become more restrictive.",
                ),
                "special": fields.Boolean(
                    example=False,
                    description="When set to true, The user can send special payloads.",
                ),
                "undelete": fields.Boolean(
                    example=False,
                    description="When set to true, A user's who's marked to be deleted will become active again.",
                ),
                "filtered": fields.Boolean(
                    example=False,
                    description="When set to true, the replacement filter will always be applied against this user",
                ),
                "reset_suspicion": fields.Boolean(description="Set the user's suspicion back to 0."),
                "generate_proxy_passkey": fields.Boolean(
                    description="(Re)Generate a service account proxy passkey.",
                    default=False,
                ),
                "contact": fields.String(
                    example="email@example.com",
                    description=(
                        "Contact details for the horde admins to reach the user in case of emergency. "
                        "This is only visible to horde moderators."
                    ),
                    min_length=5,
                    max_length=500,
                ),
                "admin_comment": fields.String(
                    example="User is sus",
                    description="Add further information about this user for the other admins.",
                    min_length=5,
                    max_length=500,
                ),
            },
        )

        self.response_model_user_modify = api.model(
            "ModifyUser",
            {
                "new_kudos": fields.Float(description="The new total Kudos this user has after this request."),
                "concurrency": fields.Integer(
                    example=30,
                    description="The request concurrency this user has after this request.",
                ),
                "proxied_concurrency": fields.Integer(
                    description="The new limit on waiting generations per proxied_account. 0 when the limit is off.",
                ),
                "usage_multiplier": fields.Float(
                    example=1.0,
                    description="Multiplies the amount of kudos lost when generating images.",
                ),
                "worker_invited": fields.Integer(
                    example=1,
                    description=(
                        "Whether this user has been invited to join a worker to the horde and how many of them. "
                        "When 0, this user cannot add (new) workers to the horde."
                    ),
                ),
                "moderator": fields.Boolean(example=False, description="The user's new moderator status."),
                "public_workers": fields.Boolean(example=False, description="The user's new public_workers status."),
                "username": fields.String(example="username#1", description="The user's new username."),
                "monthly_kudos": fields.Integer(example=0, description="The user's new monthly kudos total."),
                "trusted": fields.Boolean(description="The user's new trusted status."),
                "flagged": fields.Boolean(description="The user's new flagged status."),
                "customizer": fields.Boolean(description="The user's new customizer status."),
                "vpn": fields.Boolean(description="The user's new vpn status."),
                "service": fields.Boolean(description="The user's new service status."),
                "education": fields.Boolean(description="The user's new education status."),
                "special": fields.Boolean(description="The user's new special status."),
                "undeleted": fields.Boolean(description="True if the user was undeleted with this operation."),
                "new_suspicion": fields.Integer(description="The user's new suspiciousness rating."),
                "contact": fields.String(example="email@example.com", description="The new contact details."),
                "admin_comment": fields.String(
                    example="User is sus",
                    description="The new admin comment.",
                    min_length=5,
                    max_length=500,
                ),
                "proxy_passkey": fields.String(
                    example="0000000000000000",
                    description="The new service account proxy passkey.",
                    min_length=16,
                    max_length=16,
                ),
            },
        )

        self.response_model_horde_performance_observed_at = api.model(
            "HordePerformanceObservedAt",
            {
                "queue": UTCDateTime(
                    description=(
                        "When the queued requests, queued work and queued forms were counted. A timed job counts "
                        "them, so a time that keeps falling behind means the figures are no longer being refreshed."
                    ),
                ),
                "image_workers": UTCDateTime(
                    description="When worker_count and thread_count were counted. A count is reused for up to 5 minutes.",
                ),
                "interrogation_workers": UTCDateTime(
                    description=(
                        "When interrogator_count and interrogator_thread_count were counted. A count is reused for up to 5 minutes."
                    ),
                ),
                "text_workers": UTCDateTime(
                    description=("When text_worker_count and text_thread_count were counted. A count is reused for up to 5 minutes."),
                ),
                "throughput": UTCDateTime(
                    description="When the past-minute figures were read. They are read for each response.",
                ),
            },
        )
        self.response_model_horde_performance = api.model(
            "HordePerformance",
            {
                "queued_requests": fields.Integer(
                    description=f"The amount of waiting and processing image requests currently in this {horde_noun}.",
                ),
                "queued_text_requests": fields.Integer(
                    description=f"The amount of waiting and processing text requests currently in this {horde_noun}.",
                ),
                "worker_count": fields.Integer(
                    description=f"How many workers are actively processing prompt generations in this {horde_noun} in the past 5 minutes.",
                ),
                "text_worker_count": fields.Integer(
                    description=f"How many workers are actively processing prompt generations in this {horde_noun} in the past 5 minutes.",
                ),
                "thread_count": fields.Integer(
                    description="How many worker threads are actively processing prompt generations "
                    "in this {horde_noun} in the past 5 minutes.",
                ),
                "text_thread_count": fields.Integer(
                    description="How many worker threads are actively processing prompt generations "
                    "in this {horde_noun} in the past 5 minutes.",
                ),
                "queued_megapixelsteps": fields.Float(
                    description=f"The amount of megapixelsteps in waiting and processing requests currently in this {horde_noun}.",
                ),
                "past_minute_megapixelsteps": fields.Float(
                    description=f"How many megapixelsteps this {horde_noun} generated in the last minute.",
                ),
                "queued_forms": fields.Float(
                    description=f"The amount of image interrogations waiting and processing currently in this {horde_noun}.",
                ),
                "interrogator_count": fields.Integer(
                    description="How many workers are actively processing image interrogations in this {horde_noun} in the past 5 minutes.",
                ),
                "interrogator_thread_count": fields.Integer(
                    description="How many worker threads are actively processing image interrogation "
                    "in this {horde_noun} in the past 5 minutes.",
                ),
                "queued_tokens": fields.Float(
                    description=f"The amount of tokens in waiting and processing requests currently in this {horde_noun}.",
                ),
                "past_minute_tokens": fields.Float(
                    description=f"How many tokens this {horde_noun} generated in the last minute.",
                ),
                "observed_at": fields.Nested(
                    self.response_model_horde_performance_observed_at,
                    skip_none=True,
                    description="The UTC time at which each group of figures was counted. The groups have different ages.",
                ),
            },
        )

        self.response_model_newspiece = api.model(
            "Newspiece",
            {
                "date_published": fields.String(description="The date this newspiece was published."),
                "newspiece": fields.String(description="The actual piece of news."),
                "importance": fields.String(
                    example="Information",
                    description="How critical this piece of news is.",
                ),
                "tags": fields.List(
                    fields.String(description="Tags for this newspiece."),
                ),
                "title": fields.String(description="The title of this newspiece."),
                "more_info_urls": fields.List(
                    fields.String(description="URLs for more information about this newspiece."),
                ),
            },
        )

        self.response_model_horde_modes = api.model(
            "HordeModes",
            {
                "maintenance_mode": fields.Boolean(
                    description=(
                        f"When True, this {horde_noun} will not accept new requests for image generation,"
                        " but will finish processing the ones currently in the queue."
                    ),
                ),
                "invite_only_mode": fields.Boolean(
                    description=f"When True, this {horde_noun} will not only accept worker explicitly invited to join.",
                ),
                "raid_mode": fields.Boolean(
                    description=f"When True, this {horde_noun} will not always provide full information in order to throw off attackers.",
                ),
            },
        )

        self.response_model_error = api.model(
            "RequestError",
            {
                "message": fields.String(description="The error message for this status code."),
                "rc": fields.String(
                    required=True,
                    description="The return code for this error. See: https://github.com/Haidra-Org/AI-Horde/blob/main/README_return_codes.md",
                    enum=KNOWN_RC,
                    example="ExampleHordeError",
                ),
            },
        )
        self.response_model_validation_errors = api.inherit(
            "RequestValidationError",
            self.response_model_error,
            {
                "errors": fields.Wildcard(
                    fields.String(required=True, description="The details of the validation error"),
                ),
            },
        )
        self.response_model_active_model = api.inherit(
            "ActiveModel",
            self.response_model_active_model_lite,
            {
                "performance": fields.Float(description="The average speed of generation for this model."),
                "queued": fields.Float(description="The amount waiting to be generated by this model."),
                "jobs": fields.Float(description="The job count waiting to be generated by this model."),
                "eta": fields.Integer(
                    description=(
                        "Estimated time in seconds for this model's queue to be cleared. "
                        "It is 10000 when the queue cannot clear. A long queue can also reach 10000, so no_capacity reports that case."
                    ),
                ),
                "worker_count": fields.Integer(
                    description="How many workers are running this model. A worker can run several threads.",
                ),
                "queued_exclusive": fields.Float(
                    description=(
                        "The part of queued that comes from requests which list only this model. A request that "
                        "lists several models counts toward queued for each of them."
                    ),
                ),
                "no_capacity": fields.Boolean(
                    description=(
                        "True when this model's queue cannot clear. Either the model is not served by any worker thread, or "
                        "work is queued and a generation speed is not known for it."
                    ),
                ),
                "type": fields.String(
                    example="image",
                    description="The model type (text or image).",
                    enum=["image", "text"],
                ),
            },
        )
        self.response_model_chat_model_offer = api.model(
            "ChatModelOffer",
            {
                "workers": fields.Integer(description="How many online workers serve chat jobs with this model."),
                "max_context_length": fields.Integer(description="The largest chat context any of those workers declares."),
                "max_length": fields.Integer(description="The largest chat output any of those workers declares."),
                "features": fields.List(
                    fields.String,
                    description="Every optional chat feature at least one of those workers declares.",
                ),
                "created": fields.Integer(
                    description="Unix seconds at which the longest-registered of those workers was created; null when unknown.",
                ),
            },
        )
        self.response_model_active_model_chat = api.inherit(
            "ActiveModelChat",
            self.response_model_active_model,
            {
                "chat": fields.Nested(
                    self.response_model_chat_model_offer,
                    description="What the online chat workers serving this model declare. Only present with chat=true.",
                ),
            },
        )
        self.response_model_deleted_worker = api.model(
            "DeletedWorker",
            {
                "deleted_id": fields.String(description="The ID of the deleted worker."),
                "deleted_name": fields.String(description="The Name of the deleted worker."),
            },
        )
        self.response_model_team_details = api.inherit(
            "TeamDetails",
            self.response_model_team_details_lite,
            {
                "info": fields.String(
                    description="Extra information or comments about this team provided by its owner.",
                    example="Anarchy is emergent order.",
                    default=None,
                ),
                "requests_fulfilled": fields.Integer(
                    description="How many images this team's workers have generated.",
                ),
                "kudos": fields.Float(
                    description="How many Kudos the workers in this team have been rewarded while part of this team.",
                ),
                "uptime": fields.Integer(
                    description="The total amount of time workers have stayed online while on this team.",
                ),
                "creator": fields.String(
                    example="db0#1",
                    description="The alias of the user which created this team.",
                ),
                "worker_count": fields.Integer(
                    example=10,
                    description="How many workers have been dedicated to this team.",
                ),
                "workers": fields.List(fields.Nested(self.response_model_worker_details_lite)),
                "models": fields.List(fields.Nested(self.response_model_active_model_lite)),
            },
        )
        self.input_model_team_modify = api.model(
            "ModifyTeamInput",
            {
                "name": fields.String(
                    description="The name of the team. No profanity allowed!",
                    min_length=3,
                    max_length=100,
                ),
                "info": fields.String(
                    description="Extra information or comments about this team.",
                    example="Anarchy is emergent order.",
                    default=None,
                    min_length=3,
                    max_length=1000,
                ),
            },
        )
        self.input_model_team_create = api.model(
            "CreateTeamInput",
            {
                "name": fields.String(
                    required=True,
                    description="The name of the team. No profanity allowed!",
                    min_length=3,
                    max_length=100,
                ),
                "info": fields.String(
                    description="Extra information or comments about this team.",
                    example="Anarchy is emergent order.",
                    default=None,
                    min_length=3,
                    max_length=1000,
                ),
            },
        )
        self.response_model_deleted_team = api.model(
            "DeletedTeam",
            {
                "deleted_id": fields.String(description="The ID of the deleted team."),
                "deleted_name": fields.String(description="The Name of the deleted team."),
            },
        )
        self.response_model_team_modify = api.model(
            "ModifyTeam",
            {
                "id": fields.String(description="The ID of the team."),
                "name": fields.String(description="The Name of the team."),
                "info": fields.String(description="The Info of the team."),
            },
        )
        self.input_model_delete_ip_timeout = api.model(
            "DeleteTimeoutIPInput",
            {
                "ipaddr": fields.String(
                    example="127.0.0.1",
                    required=True,
                    description="The IP address or CIDR to remove from timeout.",
                    min_length=7,
                    max_length=40,
                ),
            },
        )
        self.response_model_prompt_moderation_note = api.model(
            "PromptModerationNote",
            {
                "id": fields.Integer(description="Note identifier."),
                "author_id": fields.Integer(description="Moderator who wrote the note."),
                "note": fields.String(description=f"Note text, at most {MAX_NOTE_CHARACTERS} characters."),
                "created": UTCDateTime(description="UTC time the note was written."),
            },
        )
        self.input_model_prompt_moderation_note = api.model(
            "PromptModerationNoteInput",
            {
                "note": fields.String(required=True, description=f"Note text, 1 to {MAX_NOTE_CHARACTERS} characters."),
            },
        )
        self.response_model_prompt_moderation_event = api.model(
            "PromptModerationEvent",
            {
                "id": fields.Integer(description="Evidence identifier, also the pagination cursor."),
                "created": UTCDateTime(description="UTC capture time in ISO 8601 with a +00:00 offset."),
                "user_id": fields.Integer(description="Submitting account; null once the event is anonymized."),
                "request_id": fields.String(description="Waiting request ID; null for a rejected submission."),
                "worker_id": fields.String(
                    description="Worker that reported the job, for worker reports; it identifies the reporter, not the subject.",
                ),
                "proxied_account": fields.String(description="Service-account subject, when one was supplied."),
                "service_user_id": fields.Integer(
                    description="Service account that sent proxied_account when user_id paid through a style's shared key. "
                    "Null when user_id is the service account.",
                ),
                "ipaddr": fields.String(
                    description="Submitting address; an IPv6 address is recorded as its /64 network.",
                ),
                "ip_subject_key": fields.String(
                    description="Address pseudonym, equal for events from the same IPv4 address or IPv6 /64; it "
                    "outlives ipaddr and is null once the event is anonymized. Group or filter events by it; it is not "
                    "an address.",
                ),
                "origin_text": fields.String(
                    description="The origin as a trusted proxy reported it when it was not an IP address; null "
                    "otherwise or once the address window has passed.",
                ),
                "models": fields.List(fields.String, description="Model names the request asked for."),
                "reason": fields.String(
                    description="Why the evidence was retained.",
                    enum=[reason.value for reason in PromptModerationReason],
                ),
                "outcome": fields.String(
                    description="What happened to the request.",
                    enum=[outcome.value for outcome in PromptModerationOutcome],
                ),
                "submitted_prompt": fields.String(
                    description="Original submission; null when provenance is unknown or text_state is not pending.",
                ),
                "moderation_prompt": fields.String(
                    description="Moderation input after style expansion, when known; null when text_state is not pending.",
                ),
                "effective_prompt": fields.String(
                    description="Prompt a worker received; null for a rejection or when text_state is not pending.",
                ),
                "text_state": fields.String(
                    description="Where the prompt stages are held: pending (inline in this event until uploaded), "
                    "stored (in object storage, read through text_url) or none (no text is held).",
                    enum=[state.value for state in EvidenceTextState],
                ),
                "text_url": fields.String(
                    description="Short-lived link to the stored prompt stages as JSON; null unless text_state is "
                    "stored and object storage is configured.",
                ),
                "text_sha256": fields.String(
                    description="Hex SHA-256 of the stored object, the canonical JSON of the clipped prompt stages. It "
                    "is recorded even when capture kept no text, and retention removes it with the text.",
                ),
                "text_chars": fields.Integer(
                    description="Total characters of the clipped prompt stages; retention removes it with the text.",
                ),
                "text_truncated": fields.Boolean(description="A prompt stage exceeded the evidence length limit."),
                "text_redacted": fields.Boolean(
                    description="Retention ran its text step on the event, past the text window or at anonymization, "
                    "whether or not there was prompt text to remove.",
                ),
                "ipaddr_redacted": fields.Boolean(
                    description="Retention ran its address step on the event, past the address window or at "
                    "anonymization, whether or not there was an address to remove.",
                ),
                "anonymized": fields.Boolean(
                    description="Retention removed the account, proxied account, address, address pseudonym, request "
                    "and job identifiers and prompt stages; notes are kept.",
                ),
                "hold_source": fields.String(
                    description="Why retention keeps the event whole. note means that it has a moderator note. account_status means "
                    "that one of its accounts is flagged or suspicious, or its proxied account is restricted. The value is note "
                    "when both apply, and null when the retention windows apply. It is computed for each listing from the "
                    "conditions checked by retention. It is not stored and cannot be released.",
                    enum=[source.value for source in EvidenceHoldSource],
                ),
                "proxied_account_level": fields.String(
                    description="The moderators' current restriction on the event's proxied account.",
                    enum=[level.value for level in RestrictionLevel],
                ),
                "notes": fields.List(
                    fields.Nested(self.response_model_prompt_moderation_note),
                    description="Moderator notes, oldest first.",
                ),
            },
        )
        self.response_model_prompt_moderation_retention = api.model(
            "PromptModerationRetention",
            {
                "text_days": fields.Integer(
                    description="Days until prompt stages are removed from an event not under moderation action; null "
                    "keeps them until anonymization.",
                ),
                "ipaddr_days": fields.Integer(
                    description="Days until the address is removed from an event not under moderation action; null "
                    "keeps it until anonymization.",
                ),
                "ceiling_days": fields.Integer(
                    description="Days until an event not under moderation action is anonymized; the reason, outcome, "
                    "models, capture time, reporting worker and notes are kept. An event with a note, or of a flagged "
                    "or suspicious account, is kept whole.",
                ),
            },
        )
        self.response_model_prompt_moderation_events = api.model(
            "PromptModerationEvents",
            {
                "events": fields.List(fields.Nested(self.response_model_prompt_moderation_event)),
                "next_cursor": fields.Integer(description="Pass as before_id to read the next page; null on the last page."),
                "retention": fields.Nested(
                    self.response_model_prompt_moderation_retention,
                    description="Retention windows in force, counted from capture; they apply only to events not under moderation action.",
                ),
            },
        )
        self.response_model_moderation_suspicion_reason = api.model(
            "ModerationSuspicionReason",
            {
                "id": fields.Integer(description="Stable numeric suspicion reason code."),
                "name": fields.String(description="Stable symbolic suspicion reason name."),
                "description": fields.String(description="Human-readable reason."),
                "count": fields.Integer(description="Number of currently active reports for this reason."),
            },
        )
        self.response_model_promotion_review_user = api.model(
            "PromotionReviewUser",
            {
                "id": self.response_model_user_details["id"],
                "username": self.response_model_user_details["username"],
                "last_active": UTCDateTime(description="The UTC time the account was last active."),
                "account_age": self.response_model_user_details["account_age"],
                "kudos": self.response_model_user_details["kudos"],
                "evaluating_kudos": self.response_model_user_details["evaluating_kudos"],
                "suspicious": self.response_model_user_details["suspicious"],
                "suspicion_reasons": fields.List(
                    fields.Nested(self.response_model_moderation_suspicion_reason),
                    description="The active suspicion reasons, by code.",
                ),
                "flagged": self.response_model_user_details["flagged"],
                "deleted": self.response_model_user_details["deleted"],
                "vpn": self.response_model_user_details["vpn"],
                "worker_count": self.response_model_user_details["worker_count"],
                "paused_worker_count": fields.Integer(description="The number of the account's workers that are paused."),
                "worker_kudos": fields.Float(description="The kudos the account's workers earned."),
                "worker_fulfilments": fields.Integer(description="The number of jobs the account's workers fulfilled."),
                "contact": self.response_model_user_details["contact"],
                "admin_comment": self.response_model_user_details["admin_comment"],
            },
        )
        self.response_model_paused_worker_review = api.inherit(
            "PausedWorkerReview",
            self.response_model_worker_details_lite,
            {
                "owner_id": fields.Integer(description="The owning account's ID."),
                "owner": self.response_model_worker_details["owner"],
                "last_check_in": UTCDateTime(description="The UTC time the worker last checked in."),
                "maintenance_mode": self.response_model_worker_details["maintenance_mode"],
                "maintenance_msg": fields.String(description="The maintenance message."),
                "suspicious": self.response_model_worker_details["suspicious"],
                "suspicion_reasons": fields.List(
                    fields.Nested(self.response_model_moderation_suspicion_reason),
                    description="The active suspicion reasons, by code.",
                ),
                "owner_suspicion": self.response_model_user_details["suspicious"],
                "owner_trusted": fields.Boolean(description="Whether the owning account is trusted."),
                "owner_flagged": self.response_model_user_details["flagged"],
                "requests_fulfilled": self.response_model_worker_details["requests_fulfilled"],
                "aborted_jobs": fields.Integer(description="The number of jobs the worker aborted."),
                "nonconformant_replies": fields.Integer(
                    description="The number of chat replies refused for breaking a strict request's contract.",
                ),
                "bridge_agent": self.response_model_worker_details["bridge_agent"],
                "models": self.response_model_worker_details["models"],
                "contact": self.response_model_worker_details["contact"],
            },
        )
        self.response_model_supporter = api.model(
            "Supporter",
            {
                "service": fields.String(
                    description="Membership service.",
                    enum=[service.value for service in SupportService],
                ),
                "source_id": fields.String(description="Patreon member ID or Stripe subscription ID."),
                "name": fields.String(description="Private name from the service, if available."),
                "email": fields.String(description="Private email address from the service, if available."),
                "user_id": fields.Integer(
                    description="Linked Horde account ID, or null if the refresh could not establish a link. The account may no "
                    "longer exist.",
                ),
                "username": fields.String(
                    description="Horde username without the ID, or null if the account is missing or unlinked.",
                ),
                "linked_by": fields.String(
                    description="How the refresh linked the account. `note` means stable_id in a Patreon note. Stripe uses "
                    "`metadata` for horde_id or horde and `email` for a match against the user's contact field. Null if "
                    "unlinked.",
                    enum=[link.value for link in SupporterLink],
                ),
                "tier": fields.String(description="Highest-priced Patreon tier title or Stripe product name, if available."),
                "months_between_charges": fields.Integer(
                    description="Months per payment, usually 1 or 12. Null if unavailable or billed in days or weeks.",
                ),
                "reported_amount": fields.Float(
                    description="Patreon entitlement for the full billing period in currency units. Null for Stripe.",
                ),
                "monthly_amount": fields.Float(
                    description="Patreon amount used to calculate benefits. For multi-month payments, this is the highest listed "
                    "monthly tier price or zero without a paid tier. Stripe uses the product name and returns null here.",
                ),
                "in_effect": fields.Boolean(
                    description="True for the membership selected for this user at this service. If several memberships link to the "
                    "same user, the refresh keeps the last one processed.",
                ),
                "monthly_grant": fields.Integer(
                    description="Monthly kudos from this membership on the responding server. Zero if the membership is missing "
                    "from the cache, has an unknown tier or is not in effect.",
                ),
                "manual_monthly_kudos": fields.Integer(
                    description="Monthly kudos set by an admin, or null without a Horde account.",
                ),
                "total_monthly_grant": fields.Integer(
                    description="Account total across both services, including manual and moderator grants. This repeats on each "
                    "row for the same account. Null without an account.",
                ),
                "last_received": UTCDateTime(
                    description="Scheduled date of the last grant. The user may have received it later. Null before the first grant "
                    "or without an account.",
                ),
                "next_due": UTCDateTime(
                    description="One calendar month after last_received. Null before the first grant, when the total is zero or "
                    "without an account.",
                ),
                "grants_behind": fields.Integer(
                    description="Additional grants due after the next one. Zero means at most one grant is due. The hourly job "
                    "issues at most one grant per run and does not check past membership. Null without an account.",
                ),
                "credit": fields.String(
                    description="Sponsors page section for this tier. Check public_name to see whether the supporter is listed.",
                    enum=[credit.value for credit in SupporterCredit],
                ),
                "public_name": fields.String(
                    description="Name for the sponsors page, or null if unlisted. Stripe requires an alias. Patreon uses the "
                    "member's name if the note omits the alias.",
                ),
                "problems": fields.List(
                    fields.String(enum=[problem.value for problem in SupporterProblem]),
                    description="Issues detected for this membership. Each row counts once toward problem_count. "
                    "Check in_effect for duplicates. A linked_by_email match relies on contact details entered by the "
                    "user. A not_loaded label means the server lacks a cache entry for this user and service.",
                ),
            },
        )
        self.response_model_supporter_service = api.model(
            "SupporterService",
            {
                "service": fields.String(
                    description="Service covered by this report.",
                    enum=[service.value for service in SupportService],
                ),
                "refreshed_at": UTCDateTime(
                    description="UTC time of the last saved report. If null, the report is missing or unreadable and both counts are zero.",
                ),
                "last_failure_at": UTCDateTime(
                    description="UTC time of the last recorded failure, or null if unavailable. A successful refresh leaves this "
                    "timestamp intact.",
                ),
                "last_failure_class": fields.String(
                    description="Error class of the last recorded failure, or null if unavailable. Error messages can contain "
                    "private data and are omitted.",
                ),
                "is_stale": fields.Boolean(
                    description="True if the report is unreadable, a recorded failure has no later successful refresh, or the "
                    "report is over two refresh intervals old. Before the first refresh, is_stale can be false even "
                    "when refreshed_at is null.",
                ),
                "supporter_count": fields.Integer(
                    description="Number of active memberships before filtering by problems_only.",
                ),
                "problem_count": fields.Integer(description="Number of memberships with at least one problem."),
                "supporters": fields.List(
                    fields.Nested(self.response_model_supporter),
                    description="Matching memberships in the order returned by the service.",
                ),
            },
        )
        self.response_model_supporters = api.model(
            "Supporters",
            {
                "services": fields.List(
                    fields.Nested(self.response_model_supporter_service),
                    description="One report per requested service, Patreon first.",
                ),
            },
        )
        self.response_model_moderation_overview = api.model(
            "ModerationOverview",
            {
                "promotion_threshold": fields.Float(
                    description="The evaluating kudos above which automatic promotion applies; null when it has no configured threshold.",
                ),
                "suspicion_threshold": fields.Integer(
                    description="The report count at which an account counts as suspicious.",
                ),
                "worker_suspicion_threshold": fields.Integer(
                    description="The report count at which a worker counts as suspicious.",
                ),
                "promotion_blocked_users": fields.List(
                    fields.Nested(self.response_model_promotion_review_user),
                    description="Accounts that meet every promotion criterion but suspicion, highest evaluating kudos first.",
                ),
                "promotion_eligible_users": fields.List(
                    fields.Nested(self.response_model_promotion_review_user),
                    description="Accounts automatic promotion will trust, highest evaluating kudos first.",
                ),
                "paused_workers": fields.List(
                    fields.Nested(self.response_model_paused_worker_review),
                    description="Paused workers matching the filters, in the requested order.",
                ),
                "paused_workers_total": fields.Integer(
                    description="Paused workers matching the filters, including those past the limit.",
                ),
            },
        )
        self.response_model_worker_suspicion_event = api.model(
            "WorkerSuspicionEvent",
            {
                "id": fields.Integer(description="The record identifier, also the pagination cursor."),
                "created": UTCDateTime(description="UTC time the suspicion was recorded."),
                "worker_id": fields.String(description="The UUID of the worker the suspicion was raised against."),
                "worker_name": fields.String(description="The worker's name when the suspicion was recorded."),
                "user_id": fields.Integer(description="The account that owned the worker when the suspicion was recorded."),
                "suspicion_id": fields.Integer(description="The numeric suspicion reason code."),
                "reason": fields.String(
                    description="The reason's Suspicions name, or UNKNOWN_<id> for a code this version does not define.",
                ),
                "detail": fields.String(description="The suspicion's diagnostic text."),
            },
        )
        self.response_model_worker_suspicion_events = api.model(
            "WorkerSuspicionEvents",
            {
                "events": fields.List(fields.Nested(self.response_model_worker_suspicion_event)),
                "next_cursor": fields.Integer(description="Pass as before_id to read the next page; null on the last page."),
            },
        )
        self.input_model_add_ip_timeout = api.model(
            "AddTimeoutIPInput",
            {
                "ipaddr": fields.String(
                    example="127.0.0.1",
                    required=True,
                    description="The IP address or CIDR to add from timeout.",
                    min_length=7,
                    max_length=40,
                ),
                "hours": fields.Integer(
                    example=24,
                    required=True,
                    description="For how many hours to put this IP in timeout.",
                    min=1,
                    max=24 * 30,
                ),
            },
        )
        self.response_model_ip_timeout = api.model(
            "IPTimeout",
            {
                "ipaddr": fields.String(
                    example="127.0.0.1",
                    required=True,
                    description="The CIDR which is in timeout.",
                    min_length=7,
                    max_length=40,
                ),
                "seconds": fields.Integer(
                    example=24 * 60,
                    required=True,
                    description="How many more seconds this IP block is in timeout ",
                ),
            },
        )
        self.input_model_add_worker_timeout = api.model(
            "AddWorkerTimeout",
            {
                "days": fields.Integer(
                    example=7,
                    required=True,
                    description="For how many days to put this worker's IP in timeout.",
                    min=1,
                    max=30,
                ),
            },
        )
        self.response_model_simple_response = api.model(
            "SimpleResponse",
            {
                "message": fields.String(
                    default="OK",
                    required=True,
                    description="The result of this operation.",
                ),
            },
        )
        self.input_model_filter_put = api.model(
            "PutNewFilter",
            {
                "regex": fields.String(
                    required=True,
                    description="The regex for this filter.",
                    example="ac.*",
                ),
                "filter_type": fields.Integer(
                    required=True,
                    description="The integer defining this filter type.",
                    min=10,
                    max=29,
                    example=10,
                ),
                "description": fields.String(required=False, description="Description about this regex."),
                "replacement": fields.String(
                    required=False,
                    default="",
                    description="The replacement string for this regex.",
                ),
            },
        )
        self.input_model_filter_patch = api.model(
            "PatchExistingFilter",
            {
                "regex": fields.String(
                    required=False,
                    description="The regex for this filter.",
                    example="ac.*",
                ),
                "filter_type": fields.Integer(
                    required=False,
                    description="The integer defining this filter type.",
                    min=10,
                    max=29,
                    example=10,
                ),
                "description": fields.String(required=False, description="Description about this regex."),
                "replacement": fields.String(
                    required=False,
                    default="",
                    description="The replacement string for this regex.",
                ),
            },
        )

        self.response_model_filter_details = api.model(
            "FilterDetails",
            {
                "id": fields.String(required=True, description="The UUID of this filter."),
                "regex": fields.String(
                    required=True,
                    description="The regex for this filter.",
                    example="ac.*",
                ),
                "filter_type": fields.Integer(
                    required=True,
                    description="The integer defining this filter type.",
                    min=10,
                    max=29,
                    example=10,
                ),
                "description": fields.String(required=False, description="Description about this regex."),
                "replacement": fields.String(
                    required=False,
                    default="",
                    description="The replacement string for this regex.",
                ),
                "user": fields.String(
                    required=True,
                    description="The moderator which added or last updated this regex.",
                ),
            },
        )
        self.response_model_prompt_suspicion = api.model(
            "FilterPromptSuspicion",
            {
                "suspicion": fields.String(
                    default="0",
                    required=True,
                    description="Rates how suspicious the provided prompt is. A suspicion over 2 means it would be blocked.",
                ),
                "matches": fields.List(
                    fields.String(
                        required=True,
                        description="Which words in the prompt matched the filters.",
                    ),
                ),
            },
        )
        self.response_model_filter_regex = api.model(
            "FilterRegex",
            {
                "filter_type": fields.Integer(
                    required=True,
                    description="The integer defining this filter type.",
                    min=10,
                    max=29,
                    example=10,
                ),
                "regex": fields.String(required=True, description="The full regex for this filter type."),
            },
        )
        self.model_extra_source_images = api.model(
            "ExtraSourceImage",
            {
                "image": fields.String(description="The Base64-encoded webp to use for further processing.", min_length=1),
                "strength": fields.Float(description="Optional field, determining the strength to use for the processing", default=1.0),
            },
        )
        self.model_extra_texts = api.model(
            "ExtraText",
            {
                "text": fields.String(description="The extra text to send along with this generation.", min_length=1),
                "reference": fields.String(description="The reference which points how and where this text should be used.", min_length=3),
            },
        )
        self.response_model_doc_terms = api.model(
            "HordeDocument",
            {
                "html": fields.String(
                    required=False,
                    description="The document in html format.",
                ),
                "markdown": fields.String(
                    required=False,
                    description="The document in markdown format.",
                ),
            },
        )

        self.input_model_message = api.model(
            "ResponseModelMessage",
            {
                "worker_id": fields.String(
                    description="The ID of the worker this message is intended for.",
                    example="00000000-0000-0000-0000-000000000000",
                    required=False,
                    min_length=36,
                    max_length=36,
                ),
                "message": fields.String(
                    description="The message sent",
                    example="Hello Worker!",
                    min_length=1,
                    max_length=1024 * 10,
                    required=True,
                ),
                "origin": fields.String(
                    description="The origin of this message. Typically this will be the horde moderators.",
                    min_length=1,
                    max_length=255,
                    example="AI Horde Moderators",
                ),
                "expiry": fields.Integer(
                    min=1,
                    max=30 * 24,
                    default=12,
                    description="The number of hours after which this message expires.",
                    required=False,
                ),
            },
        )

        # Styles
        self.response_model_styles_post = api.model(
            "StyleModify",
            {
                "id": fields.String(
                    example="00000000-0000-0000-0000-000000000000",
                    description="The UUID of the style. Use this to use this style of retrieve its information in the future.",
                ),
                "message": fields.String(
                    default=None,
                    description="Any extra information from the horde about this request.",
                ),
                "warnings": fields.List(fields.Nested(self.response_model_warning)),
            },
        )

        # Collections

        self.input_model_collection = api.model(
            "InputModelCollection",
            {
                "name": fields.String(
                    required=False,
                    example="My Awesome Collection",
                    description="The name for the collection. Case-sensitive and unique per user.",
                    min_length=1,
                    max_length=100,
                ),
                "info": fields.String(
                    required=False,
                    example="Collection of optimistic styles",
                    description="Extra information about this collection.",
                    min_length=1,
                    max_length=1000,
                ),
                "public": fields.Boolean(
                    default=True,
                    description=(
                        "When true this collection will be listed among all collections publicly."
                        "When false, information about this collection can only be seen by people who know its ID or name."
                    ),
                ),
                "styles": fields.List(fields.String(description="The styles to use in this collection.", min_length=1)),
            },
        )

        self.response_model_collection = api.model(
            "ResponseModelCollection",
            {
                "id": fields.String(
                    description="The UUID of the collection. Use this to use this collection of retrieve its information in the future.",
                ),
                "name": fields.String(
                    required=False,
                    description="The name for the collection. Case-sensitive and unique per user.",
                    min_length=1,
                    max_length=100,
                ),
                "type": fields.String(
                    required=False,
                    description="The kind of styles stored in this collection.",
                    enum=["image", "text"],
                ),
                "info": fields.String(
                    required=False,
                    description="Extra information about this collection.",
                    min_length=1,
                    max_length=1000,
                ),
                "public": fields.Boolean(
                    default=True,
                    description=(
                        "When true this collection will be listed among all collection publicly."
                        "When false, information about this collection can only be seen by people who know its ID or name."
                    ),
                ),
                "styles": fields.List(fields.Nested(self.response_model_styles_short)),
                "use_count": fields.Integer(description="The amount of times this collection has been used in generations."),
            },
        )

        self.input_model_custom_sponsor = api.model(
            "InputModelCustomSponsor",
            {
                "name": fields.String(required=True, description="Public sponsor name."),
                "url": fields.String(required=False, allow_null=True, description="Optional HTTP or HTTPS link."),
                "description": fields.String(
                    required=False, allow_null=True, description="Optional public text displayed after the sponsor name."
                ),
                "expires": fields.String(
                    required=False,
                    allow_null=True,
                    description="Optional ISO 8601 timestamp with an explicit timezone.",
                ),
            },
        )
        self.input_model_custom_sponsor_patch = api.model(
            "PatchInputModelCustomSponsor",
            {
                "name": fields.String(
                    required=False,
                    min_length=1,
                    max_length=255,
                    description="Public sponsor name.",
                ),
                "url": fields.String(
                    required=False,
                    allow_null=True,
                    max_length=2048,
                    description="Optional HTTP or HTTPS link. Set to null to remove it.",
                ),
                "description": fields.String(
                    required=False,
                    allow_null=True,
                    max_length=2048,
                    description="Optional public text displayed after the sponsor name. Set to null to remove it.",
                ),
                "expires": fields.String(
                    required=False,
                    allow_null=True,
                    description="Optional ISO 8601 timestamp with an explicit timezone. Set to null to remove the expiry.",
                ),
            },
        )

        self.response_model_custom_sponsor = api.model(
            "ResponseModelCustomSponsor",
            {
                "id": fields.Integer(
                    description="Custom sponsor ID, provided only for sponsors stored by this Horde.",
                ),
                "name": fields.String(
                    required=True,
                    description="The public sponsor name.",
                    min_length=1,
                    max_length=255,
                ),
                "url": fields.String(
                    required=False,
                    allow_null=True,
                    description="The URL for the sponsor.",
                    min_length=1,
                    max_length=2048,
                ),
                "description": fields.String(
                    required=False,
                    allow_null=True,
                    description="The description for the sponsor.",
                    min_length=1,
                    max_length=2048,
                ),
                "expires": UTCDateTime(
                    required=False,
                    allow_null=True,
                    description="The UTC time the sponsor expires, or null if it does not expire.",
                ),
            },
        )
