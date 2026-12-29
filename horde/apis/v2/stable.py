# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import functools
import time
from collections import defaultdict
from collections.abc import Callable, Collection
from datetime import datetime
from typing import Any, override

import logfire
import requests
from flask import request
from flask_restx import Resource, reqparse
from horde_model_reference.meta_consts import KNOWN_IMAGE_GENERATION_BASELINE
from loguru import logger

import horde.apis.limiter_api as lim
import horde.classes.base.stats as stats
from horde import exceptions as e
from horde.apis.generation_parameters import ImageGenerationParameters
from horde.apis.models.stable_v2 import ImageModels, ImageParsers
from horde.apis.v2.base import (
    STYLE_OWNER_REWARD,
    GenerateTemplate,
    JobPopTemplate,
    JobSubmitTemplate,
    api,
    assert_submitting_key,
    commit_request_cancellation,
)
from horde.classes.base import settings
from horde.classes.base.style_contract import (
    RESERVED_TEMPLATE_FIELD_NAMES,
    ParameterCeilingBound,
    StyleContractVocabulary,
    build_vocabulary,
)
from horde.classes.base.user import User
from horde.classes.base.waiting_prompt import upfront_hold_id
from horde.classes.base.worker import StoredWorkerDeclaration
from horde.classes.stable.genstats import (
    get_compiled_imagegen_stats_models,
    get_compiled_imagegen_stats_totals,
)
from horde.classes.stable.interrogation import Interrogation
from horde.classes.stable.interrogation_worker import InterrogationWorker
from horde.classes.stable.waiting_prompt import ImageWaitingPrompt
from horde.classes.stable.worker import ImageWorker
from horde.consts import KNOWN_CONTROL_TYPES
from horde.countermeasures import CounterMeasures
from horde.database import functions as database
from horde.database.kudos_reservations import reserve_kudos
from horde.enums import BaselineFeature, KudosEntryType, RequestTerminalOutcome, UserRoleTypes, WarningMessage
from horde.flask import cache, db, get_app
from horde.image import calculate_image_tiles, ensure_source_image_uploaded
from horde.limiter import limiter
from horde.metrics import (
    check_cache_hits,
    check_duration,
    check_outcomes,
    generate_init_wp_build_duration,
    generate_init_wp_kudos_check_duration,
    generate_source_upload_duration,
    status_duration,
    submit_duration,
)
from horde.model_reference import model_reference
from horde.request_scheduling import record_request_cancellation_forecast
from horde.sampler_constraints import published_sampler_constraints
from horde.telemetry import (
    get_traceparent,
    pyroscope_tag,
)
from horde.utils import does_extra_text_reference_exist, get_db_uuid, hash_dictionary
from horde.validation import ParamValidator, raise_model_policy_violations
from horde.vars import horde_title

models = ImageModels(api)
parsers = ImageParsers()
image_parameters = ImageGenerationParameters(models.input_model_generation_payload)

STYLE_SIZE_FALLBACK_PARAMETERS = ("width", "height")
"""Image dimensions inherited from the request when a style omits them and does not declare a parameter policy.

Width and height are filled independently, so a style can fix one dimension and inherit the other.
"""

PROMPT_SEPARATOR = "###"
"""What splits an image prompt into the part to generate from and the part to keep away from."""


IMAGE_CEILING_PARAMETER_NAMES = ("width", "height", "steps", "n")
"""The params an image style's policy may cap. The range each ceiling may take comes from the params model."""

IMAGE_STYLE_BASELINE_NAMES = frozenset(
    baseline.value for baseline in KNOWN_IMAGE_GENERATION_BASELINE if baseline is not KNOWN_IMAGE_GENERATION_BASELINE.infer
)
"""The baselines accepted as ``models.baseline`` in an image style's policy.

``infer`` is left out, because it is a placeholder for an inferred baseline.
"""


def resolve_image_model_baseline(model_name: str) -> str:
    """Return the baseline of one image model, as the model reference resolves it.

    Args:
        model_name: The image model to look up.

    Returns:
        The baseline's name.
    """
    return str(model_reference.get_model_baseline(model_name))


def image_style_contract_vocabulary() -> StyleContractVocabulary:
    """Return what an image style's parameter policy may talk about.

    The params model is the vocabulary clients already generate against, so anything outside it would
    be a key the request path never sees.

    Returns:
        The params that a request may set under an image style, the ones the style may cap with their ranges, and the
        baselines accepted in its ``models`` block.
    """
    payload_fields = image_parameters.model.resolved
    return build_vocabulary(
        parameter_names=payload_fields,
        ceiling_bounds={
            parameter_name: ParameterCeilingBound(
                minimum=payload_fields[parameter_name].minimum,
                maximum=payload_fields[parameter_name].maximum,
            )
            for parameter_name in IMAGE_CEILING_PARAMETER_NAMES
        },
        model_baselines=IMAGE_STYLE_BASELINE_NAMES,
        resolve_model_baseline=resolve_image_model_baseline,
    )


class ImageAsyncGenerate(GenerateTemplate):
    gentype = "image"
    generation_parameters = image_parameters

    decorators = [
        limiter.limit(
            limit_value=lim.get_request_90min_limit_per_ip,
            key_func=lim.get_request_path,
        ),
        limiter.limit(limit_value=lim.get_request_2sec_limit_per_ip, key_func=lim.get_request_path),
        limiter.limit(
            limit_value=lim.get_request_limit_per_apikey,
            key_func=lim.get_request_api_key,
        ),
    ]

    @api.expect(parsers.generate_parser, models.input_model_request_generation, validate=True)
    @api.marshal_with(
        models.response_model_async,
        code=202,
        description="Generation Queued",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_validation_errors)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(503, "Maintenance Mode", models.response_model_error)
    @api.response(429, "Too Many Prompts", models.response_model_error)
    def post(self):
        """Initiate an Asynchronous request to generate images.
        This endpoint will immediately return with the UUID of the request for generation.
        This endpoint will always be accepted, even if there are no workers available currently to fulfill this request.
        Perhaps some will appear in the next 10 minutes.
        Asynchronous requests live for 10 minutes before being considered stale and being deleted.
        """
        self.args = parsers.generate_parser.parse_args()
        try:
            super().post()
        except KeyError:
            logger.error("caught missing Key.")
            print_args = self.args.copy()
            print_args["apikey"] = "REDACTED"
            logger.error(print_args)
            return {"message": "Internal Server Error"}, 500
        if self.args.dry_run:
            ret_dict = {"kudos": round(self.kudos), "resolved": self.get_resolved_request()}
            return ret_dict, 200
        ret_dict = {
            "id": self.wp.id,
            "kudos": round(self.kudos),
        }
        if not database.wp_has_valid_workers(self.wp) and not settings.mode_raid():
            ret_dict["message"] = self.get_size_too_big_message()
            self.warnings.add(WarningMessage.NoAvailableWorker)
        if len(self.warnings) > 0:
            ret_dict["warnings"] = list(self.warnings)
        return ret_dict, 202

    def get_size_too_big_message(self):
        return (
            "Warning: No available workers can fulfill this request. "
            "It will expire in 20 minutes unless a worker appears. "
            "Please confider reducing its size of the request or choosing a different model."
        )

    def get_resolved_request(self):
        """Return the request as the horde resolved it, with what only an image request carries.

        Returns:
            dict: The shared keys, with the prompt split at the separator into the positive and
                negative halves when it carries one.
        """
        resolved_request = super().get_resolved_request()
        positive_prompt, separator, negative_prompt = resolved_request["prompt"].partition(PROMPT_SEPARATOR)
        if separator:
            resolved_request["prompt"] = positive_prompt
            resolved_request["negative_prompt"] = negative_prompt
        return resolved_request

    def validate(self):
        self.prompt = self.args.prompt
        self.apikey = self.args.apikey
        self.apply_style()
        if len(self.models) == 0:
            # The parser's default covers only an absent or null "models" key. An explicit empty list
            # (from the request, or from a style that names no models) would otherwise create a WP with
            # no WPModels rows, which the pop query matches as "any model" and which can then be
            # recorded, and returned to the worker, with no model name at all. An image request that
            # names no model means the documented default.
            self.models = ["stable_diffusion"]
        super().validate()
        self.decide_style_surcharge()
        self.report_style_application()
        # Validated against the models the job will actually run on, which is what ImageWaitingPrompt is
        # built with below. A style replaces the params and, unless its policy lets the request choose,
        # the model list, so reading the request's own list here could check the style's settings
        # against models the job does not run on.
        param_validator = ParamValidator(
            prompt=self.prompt,
            models=self.models,
            params=self.params,
            user=self.user,
            key_grants_special=self.principal.key_allows(UserRoleTypes.SPECIAL),
        )
        self.warnings = param_validator.validate_image_params()
        param_validator.check_for_special()
        # During raids, we prevent VPNs
        if settings.mode_raid() and not self.principal.is_trustworthy:
            self.safe_ip = CounterMeasures.is_ip_safe(self.user_ip)
            # We allow unsafe IPs when being rate limited as they're only temporary
            if self.safe_ip is None:
                self.safe_ip = True
            # We actually block unsafe IPs for now to combat CP
            if not self.safe_ip:
                raise e.NotTrusted(rc="UntrustedUnsafeIP")
        if not self.principal.special and self.params.get("special"):
            raise e.BadRequest("Only special users can send a special field.", rc="SpecialFieldNeedsSpecialUser")
        if not self.args.source_image and self.args.source_mask:
            raise e.SourceMaskUnnecessary
        # Use the models the job will run on; a style may have replaced the request's list.
        model_baselines = model_reference.get_all_model_baselines(self.models)
        raise_model_policy_violations(
            model_baselines,
            self.params,
            [BaselineFeature.CONTROL_TYPE_UNAVAILABLE],
            source_processing=self.args.source_processing,
        )
        if "control_type" in self.params and any(model_name in ["pix2pix"] for model_name in self.args.models):
            raise e.UnsupportedModel("You cannot use ControlNet with these models.", rc="ControlNetUnsupported")
        # if self.params.get("image_is_control"):
        #    raise e.UnsupportedModel("This feature is disabled for the moment.")
        if "control_type" in self.params and not self.args.source_image:
            raise e.BadRequest("Controlnet Requires a source image.", rc="ControlNetSourceMissing")
        if "control_type" in self.params and self.args.source_processing == "inpainting":
            raise e.BadRequest("ControlNet cannot be used with inpainting at this time", rc="ControlNetInpaintingMismatch")
        raise_model_policy_violations(
            model_baselines,
            self.params,
            [BaselineFeature.CONTROL_TYPE],
            source_processing=self.args.source_processing,
        )
        if self.params.get("transparent", False) is True:
            if self.args.extra_source_images and len(self.args.extra_source_images) > 0:
                raise e.BadRequest(
                    "Generating Transparent images is not supported during img2img workflows.",
                    rc="InvalidTransparencyImg2Img",
                )
            if "control_type" in self.params:
                raise e.BadRequest(
                    "Generating Transparent images is not supported during controlnet workflows currently.",
                    rc="InvalidTransparencyCN",
                )
        raise_model_policy_violations(
            model_baselines,
            self.params,
            [BaselineFeature.REMIX],
            source_processing=self.args.source_processing,
        )
        if self.args.extra_source_images is not None and len(self.args.extra_source_images) > 0:
            if self.args.source_processing != "remix":
                raise e.BadRequest("This request type does not accept extra source images.", rc="InvalidExtraSourceImages")
        if self.params.get("extra_texts") is not None and len(self.params.get("extra_texts")) > 0:
            if self.params.get("workflow") not in ["qr_code"]:
                raise e.BadRequest("This request type does not accept extra texts.", rc="InvalidExtraTexts")
        if self.params.get("workflow") == "qr_code":
            # QR-code pipeline cannot do batching currently
            self.args["disable_batching"] = True
            if self.params.get("extra_texts") is None or len(self.params.get("extra_texts")) == 0:
                raise e.BadRequest("This request requires you pass the required extra texts for this workflow.", rc="MissingExtraTexts")
            if not does_extra_text_reference_exist(self.params.get("extra_texts"), "qr_code"):
                raise e.BadRequest("This request requires you pass the required extra texts for this workflow.", rc="MissingExtraTexts")
        if self.params.get("init_as_image") and self.params.get("return_control_map"):
            raise e.UnsupportedModel(
                "Invalid ControlNet parameters - cannot send inital map and return the same map",
                rc="ControlNetInvalidPayload",
            )
        if not self.args.source_image and any(model_name in ["Stable Diffusion 2 Depth", "pix2pix"] for model_name in self.args.models):
            raise e.UnsupportedModel(rc="SourceImageRequiredForModel")
        if not self.args.source_image and any(model_name in model_reference.controlnet_models for model_name in self.args.models):
            raise e.UnsupportedModel(rc="UnexpectedModelName")
        if self.args["Client-Agent"] in ["My-Project:v0.0.1:My-Contact"]:
            raise e.Forbidden(
                "This Client-Agent appears badly designed and is causing too many warnings. "
                "First ensure it provides a proper name and contact details. "
                "Then contact us on Discord to discuss the issue it's creating.",
                rc="BadClientAgent",
            )

    # We split this into its own function, so that it may be overriden
    def initiate_waiting_prompt(self):
        _tb = time.monotonic()
        self.wp = ImageWaitingPrompt(
            worker_ids=self.workers,
            models=self.models,
            prompt=self.prompt,
            submitted_prompt=self.submitted_prompt,
            user_id=self.user.id,
            params=self.params,
            nsfw=self.args.nsfw,
            censor_nsfw=self.args.censor_nsfw,
            trusted_workers=self.args.trusted_workers,
            validated_backends=self.args.validated_backends,
            worker_blacklist=self.worker_blacklist,
            slow_workers=self.args.slow_workers,
            extra_slow_workers=self.args.extra_slow_workers,
            source_processing=self.args.source_processing,
            ipaddr=self.user_ip,
            safe_ip=self.safe_ip,
            r2=self.args.r2,
            # Image sharing is disabled, so every request is stored as not shared.
            shared=False,
            client_agent=self.args["Client-Agent"],
            sharedkey_id=self.sharedkey.id if self.sharedkey else None,
            style_id=self.existing_style.id if self.existing_style is not None else None,
            proxied_account=self.args["proxied_account"],
            service_user_id=self.service_user_id,
            disable_batching=self.args["disable_batching"],
            webhook=self.args.webhook,
            traceparent=get_traceparent(),
        )
        # See GenerateTemplate.initiate_waiting_prompt for why this commit comes first.
        db.session.commit()
        generate_init_wp_build_duration.record(time.monotonic() - _tb, {})
        self.upload_source_images()
        _tk = time.monotonic()
        try:
            _, total_threads = database.count_active_workers("image")
            needs_kudos, resolution, disable_downgrade = self.wp.require_upfront_kudos(database.retrieve_totals(), total_threads)
        finally:
            generate_init_wp_kudos_check_duration.record(time.monotonic() - _tk, {})
        required_kudos = 0
        if (self.sharedkey and self.sharedkey.kudos != -1) or needs_kudos:
            required_kudos = self.wp.extrapolate_dry_run_kudos()
        if self.sharedkey and self.sharedkey.kudos != -1 and required_kudos > self.sharedkey.kudos:
            if self.args.allow_downgrade and not disable_downgrade:
                self.downgrade_wp_priority = True
            else:
                self.wp.delete()
                raise e.KudosUpfront(
                    required_kudos,
                    self.username,
                    message=f"This shared key does not have enough remaining kudos ({self.sharedkey.kudos}) "
                    f"to fulfill this request ({required_kudos}).",
                    rc="SharedKeyInsufficientKudos",
                )
        if needs_kudos is True and required_kudos > 0:
            reservation = reserve_kudos(
                self.user,
                required_kudos,
                business_id=upfront_hold_id(self.wp.id),
            )
            if reservation is None:
                if self.args.allow_downgrade and not disable_downgrade:
                    if not self.wp.downgrade(resolution):
                        self.wp.delete()
                        raise e.KudosUpfront(
                            required_kudos,
                            self.username,
                            message=(
                                "This request's adaptive sampler work estimate exceeds the free-tier budget and "
                                "cannot be reduced by changing trajectory steps without changing sampler identity."
                            ),
                        )
                else:
                    self.wp.delete()
                    raise e.KudosUpfront(
                        required_kudos,
                        self.username,
                        message=f"Due to heavy demand, for requests over {resolution}x{resolution} "
                        "or over the applicable first-order-equivalent sampler work budget "
                        "the client needs to already have the required kudos. "
                        f"This request requires {required_kudos} kudos to fulfil.",
                    )
        if self.wp.params["steps"] >= 300:
            print_args = self.args.copy()
            print_args["apikey"] = "REDACTED"
            logger.warning(
                f"High step count detected! "
                f"User: {self.username}. Balance: {self.user.kudos}. Required: {required_kudos}. Upfront: {needs_kudos}. "
                f"Args: {print_args}",
            )
            # else:
            #     logger.warning(f"{self.username} requested generation {self.wp.id} requiring upfront kudos: {required_kudos}")

        if self.sharedkey:
            requested_total_pixels = self.wp.params["height"] * self.wp.params["width"]
            requested_steps = self.wp.params["steps"]

            is_in_limit, fail_message = self.sharedkey.is_job_within_limits(
                image_pixels=requested_total_pixels,
                image_steps=requested_steps,
            )
            if not is_in_limit:
                # If we are using the shared key assigned to a style, then we bypass the shared key requirements
                # since its owner explicitly allowed to be used with a style exceeding them
                if not (self.existing_style and self.existing_style.sharedkey and self.existing_style.sharedkey.id == self.sharedkey.id):
                    self.wp.delete()
                    raise e.BadRequest(fail_message)

    def extrapolate_dry_run_kudos(self):
        self.wp.source_image = self.args.source_image
        self.wp.source_mask = self.args.source_mask
        self.wp.source_processing = self.args.source_processing
        return super().extrapolate_dry_run_kudos()

    def get_hashed_params_dict(self):
        gen_payload = self.params.copy()
        ## IMPORTANT: When adjusting this, also adjust ImageWaitingPrompt.calculate_kudos()
        gen_payload["models"] = self.args.models
        gen_payload["source_processing"] = self.args.source_processing
        if not self.args.source_image:
            gen_payload["source_processing"] = "txt2img"
        gen_payload["source_image"] = True if self.args.source_image else False
        gen_payload["source_mask"] = True if self.args.source_mask else False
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

    def get_generate_metric_attributes(self):
        # An image request carrying a source image is img2img, which pays for the source upload
        # on the request path. Splitting the series keeps that cost out of the txt2img picture.
        attributes = super().get_generate_metric_attributes()
        attributes["horde.img2img"] = "true" if getattr(self.args, "source_image", None) else "false"
        return attributes

    def upload_source_images(self):
        self.source_image = None
        self.source_mask = None
        if self.args.dry_run:
            return
        upload_t0 = time.monotonic()
        try:
            if self.args.source_image:
                (
                    self.source_image,
                    img,
                    self.source_image_r2stored,
                ) = ensure_source_image_uploaded(self.args.source_image, f"{self.wp.id}_src", force_r2=True)
                if self.args.source_mask:
                    (
                        self.source_mask,
                        img,
                        self.source_mask_r2stored,
                    ) = ensure_source_image_uploaded(self.args.source_mask, f"{self.wp.id}_msk", force_r2=True)
                elif self.args.source_processing == "inpainting":
                    try:
                        _red, _green, _blue, _alpha = img.split()
                    except ValueError:
                        raise e.ImageValidationFailed(
                            "Inpainting requests must either include a mask, or an alpha channel.",
                            rc="InpaintingMissingMask",
                        )
            if self.args.extra_source_images:
                for iiter, eimg in enumerate(self.args.extra_source_images):
                    (
                        eimg["image"],
                        _,
                        _,
                    ) = ensure_source_image_uploaded(eimg["image"], f"{self.wp.id}_exra_src_{iiter}", force_r2=True)
        finally:
            if self.args.source_image or self.args.extra_source_images:
                generate_source_upload_duration.record(time.monotonic() - upload_t0)

    def activate_waiting_prompt(self):
        self.wp.activate(
            downgrade_wp_priority=self.downgrade_wp_priority,
            source_image=self.source_image,
            source_mask=self.source_mask,
            extra_source_images=self.args.extra_source_images,
            kudos_adjustment=STYLE_OWNER_REWARD if self.style_kudos is True else 0,
            style_reward=self.style_reward(),
            lowest_priority=self.end_user.is_flagged,
        )

    def style_contract_vocabulary(self) -> StyleContractVocabulary:
        """Return what an image style's parameter policy may talk about.

        Returns:
            The image vocabulary, which a stored policy is validated against when the style is applied.
        """
        return image_style_contract_vocabulary()

    def apply_style(self):
        if self.args.style is None:
            return
        # The super() ensures the common parts of applying a style
        super().apply_style()
        if self.existing_style.style_type != "image":
            raise e.BadRequest("Text styles cannot be used on image requests", rc="StyleMismatch")
        requested_params = self.params
        resolved_template_fields = self.apply_style_contract(self.existing_style)
        self.negprompt = ""
        if "###" in self.prompt:
            self.prompt, self.negprompt = self.prompt.split("###", 1)
        if "###" not in self.existing_style.prompt and self.negprompt != "" and "###" not in self.negprompt:
            self.negprompt = "###" + self.negprompt
        # We need to use defaultdict to avoid getting keyerrors in case the style author added
        # Erroneous keys in the string
        # We have to do this sort of replacement to prevent randomized comfyUI strings from getting confused
        # With the {p}/{np} prompt replacement areas
        style_template = self.existing_style.prompt.replace("{", "{{").replace("}", "}}")
        for placeholder in (*RESERVED_TEMPLATE_FIELD_NAMES, *resolved_template_fields.declared_names):
            style_template = style_template.replace("{{" + placeholder + "}}", "{" + placeholder + "}")
        self.prompt = style_template.format_map(
            defaultdict(str, resolved_template_fields.values, p=self.prompt, np=self.negprompt),
        )
        if self.style_parameter_policy is None:
            # Without a policy, omitted dimensions inherit request values for compatibility.
            # A declared policy controls dimension overrides along with the other parameters.
            for size_parameter in STYLE_SIZE_FALLBACK_PARAMETERS:
                if size_parameter not in self.params and size_parameter in requested_params:
                    self.params[size_parameter] = requested_params[size_parameter]
        self.nsfw = self.existing_style.nsfw
        self.existing_style.use_count += 1
        db.session.commit()
        logger.debug(f"Style '{self.args.style}' applied.")


class ImageAsyncStatus(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    decorators = [limiter.limit("10/minute", key_func=lim.get_request_path)]

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_wp_status_full,
        code=200,
        description="Async Request Full Status",
    )
    @api.response(404, "Request Not found", models.response_model_error)
    def get(self, id=""):
        """Retrieve the full status of an Asynchronous generation request.
        This request will include all already generated images in download URL or base64 encoded .webp files.
        As such, you are requested to not retrieve this endpoint often. Instead use the /check/ endpoint first
        This endpoint is limited to 10 request per minute
        """
        t0 = time.monotonic()
        outcome = "ok"
        with pyroscope_tag(endpoint="status", gentype="image"), logfire.span("horde.generate.status", gentype="image", wp_id=id):
            try:
                self.args = self.get_parser.parse_args()
                wp = database.get_wp_by_id(id)
                if not wp:
                    outcome = "not_found"
                    raise e.RequestNotFound(
                        id,
                        request_type="Image Waiting Prompt (Status)",
                        client_agent=self.args["Client-Agent"],
                        ipaddr=request.remote_addr,
                    )
                request_avg = database.get_request_avg("image")
                worker_availability = database.get_worker_availability_for_request(wp)
                wp_queue_stats = database.get_wp_queue_stats(wp)
                active_worker_count = database.count_active_workers()
                wp_status = wp.get_status(
                    request_avg=request_avg,
                    has_valid_workers=worker_availability.is_possible,
                    wp_queue_stats=wp_queue_stats,
                    active_worker_count=active_worker_count,
                    eligible_workers=worker_availability.worker_count,
                    eligible_worker_threads=worker_availability.thread_count,
                    might_stall=worker_availability.might_stall,
                )
                # wp_status is a fully materialized plain dict; release the
                # pooled connection before flask_restx marshalling/JSON
                # serialization and the response write, so it is not held
                # across non-DB work.
                db.session.remove()
                return (wp_status, 200)
            except Exception:
                if outcome == "ok":
                    outcome = "error"
                raise
            finally:
                status_duration.record(
                    time.monotonic() - t0,
                    {"horde.gentype": "image", "horde.outcome": outcome},
                )

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    @api.expect(delete_parser)
    @api.marshal_with(
        models.response_model_wp_status_full,
        code=200,
        description="Async Request Full Status",
    )
    @api.response(404, "Request Not found", models.response_model_error)
    def delete(self, id=""):
        """Cancel an unfinished request.
        This request will include all already generated images in base64 encoded .webp files.
        """
        self.args = self.delete_parser.parse_args()
        wp = database.get_wp_by_id(id)
        if not wp:
            raise e.RequestNotFound(
                id,
                request_type="Image Waiting Prompt (Delete)",
                client_agent=self.args["Client-Agent"],
                ipaddr=request.remote_addr,
            )
        worker_availability = database.get_worker_availability_for_request(wp)
        wp_status = wp.get_status(
            request_avg=database.get_request_avg("image"),
            has_valid_workers=worker_availability.is_possible,
            wp_queue_stats=database.get_wp_queue_stats(wp),
            active_worker_count=database.count_active_workers(),
            eligible_workers=worker_availability.worker_count,
            eligible_worker_threads=worker_availability.thread_count,
            might_stall=worker_availability.might_stall,
        )
        logger.info(f"Request with ID {wp.id} has been cancelled.")
        # FIXME: I pevent it at the moment due to the race conditions
        # The WPCleaner is going to clean it up anyway
        cancelled_at = datetime.utcnow()
        cancellation_claimed = wp.claim_terminal_outcome(
            RequestTerminalOutcome.CANCELLED,
            recorded_at=cancelled_at,
            commit=False,
        )
        wp.n = 0
        wp.jobs = wp_status["finished"]
        if not commit_request_cancellation(wp):
            return (wp_status, 200)
        if cancellation_claimed:
            record_request_cancellation_forecast(request_id=str(wp.id), cancelled_at=cancelled_at)
        # A job that a worker submits after this point debits without a reservation;
        # horde.request.cancelled_unreserved_debit counts those.
        wp.release_upfront_hold()
        db.session.commit()
        return (wp_status, 200)


class ImageAsyncRequest(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The API key which submitted the request.",
        location="headers",
    )
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    decorators = [limiter.limit("60/minute", key_func=lim.get_request_path)]

    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_submitted_request,
        code=200,
        description="Submitted Request Parameters",
        skip_none=True,
    )
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Request Not found", models.response_model_error)
    def get(self, id=""):
        """Retrieve the parameters of a submitted asynchronous generation request.
        Unlike the status and check endpoints, the request ID alone is not enough: the apikey header
        must be the key which submitted the request.
        The response has the same shape as the generation input, holding the values the horde recorded
        after filling in parameter defaults. The prompt is the original submission, before styles or
        moderation, and is omitted for legacy rows. Styled requests are not an exact replay.
        """
        self.args = self.get_parser.parse_args()
        wp = database.get_wp_by_id(id)
        if not wp:
            raise e.RequestNotFound(
                id,
                request_type="Image Waiting Prompt (Parameters)",
                client_agent=self.args["Client-Agent"],
                ipaddr=request.remote_addr,
            )
        assert_submitting_key(self.args["apikey"], wp)
        submitted_request = wp.get_submitted_request()
        # The dict is fully materialized; release the pooled connection before
        # marshalling and the response write, as the status endpoints do.
        db.session.remove()
        return (submitted_request, 200, {"Cache-Control": "private, no-store"})


def count_check_cache_hits(cached_handler: Callable[..., Any]) -> Callable[..., Any]:
    """Count the status checks served from the response cache.

    The check handler records its duration and outcome itself, so its metrics leave out a poll served from the
    cache. The handler sets a flag on the request when it runs, and a request that returns without the flag was a
    cache hit.

    Args:
        cached_handler: The check handler, already wrapped by the response cache.

    Returns:
        The handler, which adds to ``check_cache_hits`` for each poll that did not reach the handler.
    """

    @functools.wraps(cached_handler)
    def counted_handler(*args: Any, **kwargs: Any) -> Any:
        response = cached_handler(*args, **kwargs)
        if not request.environ.pop(CHECK_HANDLER_RAN_FLAG, False):
            check_cache_hits.add(1, {"horde.gentype": "image"})
        return response

    return counted_handler


CHECK_HANDLER_RAN_FLAG = "horde.check_handler_ran"
"""The request environ key that the check handler sets when it runs. The environ belongs to one request."""


class ImageAsyncCheck(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    # Increasing this until I can figure out how to pass original IP from reverse proxy
    decorators = [limiter.limit("10/second", key_func=lim.get_request_path)]

    @count_check_cache_hits
    @cache.cached(timeout=1)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_wp_status_lite,
        code=200,
        description="Async Request Status Check",
    )
    # @cache.cached(timeout=0.5)
    @api.response(404, "Request Not found", models.response_model_error)
    def get(self, id):
        """Retrieve the status of an Asynchronous generation request without images.
        Use this request to check the status of a currently running asynchronous request without consuming bandwidth.
        """
        # Sending lite mode to try and reduce the amount of bandwidth
        # This will not retrieve procgens, so ETA will not be completely accurate
        request.environ[CHECK_HANDLER_RAN_FLAG] = True
        t0 = time.monotonic()
        outcome = "found"
        with pyroscope_tag(endpoint="check", gentype="image"), logfire.span("horde.generate.check", gentype="image", wp_id=id):
            try:
                self.args = self.get_parser.parse_args()
                ip_timeout = CounterMeasures.retrieve_timeout(request.remote_addr)
                if ip_timeout and self.args["Client-Agent"] == "unknown:0:unknown":
                    outcome = "blocked"
                    raise e.Forbidden(
                        message="Your IP address has been blocked due to using an unknown client "
                        "which is sending too many garbage requests. Please contact us on discord.",
                        log=f"Check request via IP {request.remote_addr} on unknown client blocked.",
                    )
                wp = database.get_wp_by_id(id)
                if not wp:
                    outcome = "not_found"
                    raise e.RequestNotFound(
                        id,
                        request_type="Image Waiting Prompt (Check)",
                        client_agent=self.args["Client-Agent"],
                        ipaddr=request.remote_addr,
                    )
                request_avg = database.get_request_avg("image")
                worker_availability = database.get_worker_availability_for_request(wp)
                wp_queue_stats = database.get_wp_queue_stats(wp)
                active_worker_count = database.count_active_workers()
                lite_status = wp.get_lite_status(
                    request_avg=request_avg,
                    has_valid_workers=worker_availability.is_possible,
                    wp_queue_stats=wp_queue_stats,
                    active_worker_count=active_worker_count,
                    eligible_workers=worker_availability.worker_count,
                    eligible_worker_threads=worker_availability.thread_count,
                    might_stall=worker_availability.might_stall,
                )
                # Loguru formats positional arguments only for an emitted record, so the status dict is not
                # stringified on every check while debug logging is off.
                logger.debug("{}: {}", id, lite_status)
                return (lite_status, 200)
            except Exception:
                if outcome == "found":
                    outcome = "error"
                raise
            finally:
                check_duration.record(
                    time.monotonic() - t0,
                    {"horde.gentype": "image", "horde.outcome": outcome},
                )
                check_outcomes.add(1, {"horde.gentype": "image", "horde.outcome": outcome})


class ImageJobPop(JobPopTemplate):
    worker_class = ImageWorker
    gentype = "image"

    decorators = [limiter.limit("60/second")]

    @api.expect(parsers.job_pop_parser, models.input_model_job_pop, validate=True)
    @api.marshal_with(models.response_model_job_pop, code=200, description="Generation Popped")
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def post(self):
        """Check if there are generation requests queued for fulfillment.
        This endpoint is used by registered workers only
        """
        # Splitting the post to its own function so that I can have the decorators of post on each extended class
        # Without copying the whole post() code
        # TODO: self.args is set on the extending methods.
        # When ImageJobPopSingle is removed, I'll merge back into one method
        self.args = parsers.job_pop_parser.parse_args()
        self.blacklist = []
        if self.args.blacklist:
            self.blacklist = self.args.blacklist
        post_ret, retcode = super().post()
        if "ids" not in post_ret or len(post_ret["ids"]) == 0:
            db_skipped = database.count_skipped_image_wp(
                self.worker,
                self.models,
                self.blacklist,
            )
            if "kudos" in post_ret.get("skipped", {}):
                db_skipped["kudos"] = post_ret["skipped"]["kudos"]
            if "blacklist" in post_ret.get("skipped", {}):
                db_skipped["blacklist"] = post_ret["skipped"]["blacklist"]
            if "step_count" in post_ret.get("skipped", {}):
                db_skipped["step_count"] = post_ret["skipped"]["step_count"]
            if "bridge_version" in post_ret.get("skipped", {}):
                db_skipped["bridge_version"] = db_skipped.get("bridge_version", 0) + post_ret["skipped"]["bridge_version"]
            post_ret["skipped"] = db_skipped
        # logger.debug(post_ret)
        return post_ret, retcode

    def check_in(self):
        self.worker.check_in(
            max_pixels=self.args.max_pixels,
            nsfw=self.args.nsfw,
            require_upfront_kudos=self.args.require_upfront_kudos,
            blacklist=self.blacklist,
            models=self.models,
            safe_ip=self.safe_ip,
            ipaddr=self.worker_ip,
            threads=self.args.threads,
            bridge_agent=self.args.bridge_agent,
            allow_img2img=self.args.allow_img2img,
            allow_painting=self.args.allow_painting,
            allow_unsafe_ipaddr=self.args.allow_unsafe_ipaddr,
            allow_post_processing=self.args.allow_post_processing,
            allow_controlnet=self.args.allow_controlnet,
            allow_extended_controlnet=self.args.allow_extended_controlnet,
            allow_sdxl_controlnet=self.args.allow_sdxl_controlnet,
            allow_lora=self.args.allow_lora,
            extra_slow_worker=self.args.extra_slow_worker,
            limit_max_steps=self.args.limit_max_steps,
            sampler_execution_contract_version=self.args.sampler_execution_contract_version,
            priority_usernames=self.priority_usernames,
            stored_declaration=self.stored_declaration,
        )

    @override
    def find_worker_by_name(self) -> tuple[ImageWorker, StoredWorkerDeclaration] | None:
        """Return the image worker with the pop's name and its stored declaration, selected in one statement."""
        return database.find_image_worker_by_name(self.worker_name)

    def get_sorted_wp(self, priority_user_ids: Collection[int] | None = None, *, page_size: int | None = None) -> list[ImageWaitingPrompt]:
        """We're sending the lists directly, to avoid having to join tables"""
        sorted_wps = database.get_sorted_wp_filtered_to_worker(
            self.worker,
            self.models,
            self.blacklist,
            priority_user_ids=priority_user_ids,
            page=self.wp_page,
            excluded_ids=self.read_wp_ids,
            page_size=page_size or self.scan_page_sizes[0],
            supporter_membership=self.supporter_membership,
        )
        return sorted_wps


class ImageJobSubmit(JobSubmitTemplate):
    gentype = "image"
    decorators = [limiter.limit("60/second")]

    @api.expect(parsers.job_submit_parser, models.input_model_job_submit, validate=True)
    @api.marshal_with(models.response_model_job_submit, code=200, description="Generation Submitted")
    @api.response(400, "Generation Already Submitted", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Request Not Found", models.response_model_error)
    def post(self):
        """Submit a generated image.
        This endpoint is used by registered workers only
        """
        # We have to parse the args here, to ensure we use the correct parser class
        self.args = parsers.job_submit_parser.parse_args()
        return super().post()

    def get_progen(self):
        """Set to its own function to it can be overwritten depending on the class"""
        return database.get_progen_by_id(self.args["id"])

    def set_generation(self):
        """Set to its own function to it can be overwritten depending on the class"""
        self.kudos = self.procgen.set_generation(
            generation=self.args["generation"],
            things_per_sec=stats.calculate_things_per_sec(things=self.procgen.wp.things, start_time=self.procgen.start_time),
            seed=self.args.seed,
            censored=self.args.censored,
            state=self.args.state,
            gen_metadata=self.args.gen_metadata,
        )


class Aesthetics(Resource):
    post_parser = reqparse.RequestParser()
    post_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )
    post_parser.add_argument("best", type=str, required=False, location="json")
    post_parser.add_argument("ratings", type=list, required=False, default=False, location="json")

    decorators = [limiter.limit("5/minute", key_func=lim.get_request_path)]

    @api.expect(post_parser, models.input_model_aesthetics_payload, validate=True)
    @api.marshal_with(models.response_model_job_submit, code=200, description="Aesthetics Submitted")
    @api.response(400, "Aesthetics Already Submitted", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(404, "Generation Request Not Found", models.response_model_error)
    def post(self, id):
        """Submit aesthetic ratings for generated images to be used by LAION and Stability.AI
        The request has to have been sent as shared: true.
        You can select the best image in the set, and/or provide a rating for each or some images in the set.
        If you select best-of image, you will gain 4 kudos. Each rating is 5 kudos. Best-of will be ignored when ratings conflict with it.
        You can never gain more kudos than you spent for this generation. Your reward at max will be your kudos consumption - 1.
        """
        self.args = self.post_parser.parse_args()
        wp = database.get_wp_by_id(id)
        if not wp:
            raise e.RequestNotFound(
                id,
                request_type="Image Waiting Prompt (Aesthetics)",
                client_agent=self.args["Client-Agent"],
            )
        if not wp.is_completed():
            raise e.InvalidAestheticAttempt("You can only aesthetically rate completed requests!", rc="AestheticsNotCompleted")
        if not wp.shared:
            raise e.InvalidAestheticAttempt(
                "You can only aesthetically rate requests you have opted to share publicly",
                rc="AestheticsNotPublic",
            )
        procgen_ids = [str(procgen.id) for procgen in wp.processing_gens if not procgen.faulted and not procgen.cancelled]
        if self.args.ratings:
            seen_ids = []
            for rating in self.args.ratings:
                if rating["id"] not in procgen_ids:
                    raise e.ProcGenNotFound(rating["id"])
                if rating["id"] in seen_ids:
                    raise e.InvalidAestheticAttempt(
                        "Duplicate image ID found in your ratings. You should be ashamed!",
                        rc="AestheticsDuplicate",
                    )
                seen_ids.append(rating["id"])
        if self.args.best:
            if self.args.best not in procgen_ids:
                raise e.ProcGenNotFound(self.args.best)
        if not self.args.ratings and not self.args.best:
            raise e.InvalidAestheticAttempt(
                "You need to either point to the best image, or provide aesthetic ratings.",
                rc="AestheticsMissing",
            )
        if not self.args.ratings and self.args.best and len(procgen_ids) <= 1:
            raise e.InvalidAestheticAttempt(
                "Well done! You have pointed to a single image generation as being the best one of the set. "
                "Unfortunately that doesn't help anyone. no kudos for you!",
                rc="AestheticsSolo",
            )
        aesthetic_payload = {
            "set": id,
            "all_set_ids": procgen_ids,
            "client_agent": self.args["Client-Agent"],
            "user": {
                "username": wp.user.get_unique_alias(),
                "trusted": wp.user.trusted,
                "account_age": (datetime.utcnow() - wp.user.created).total_seconds(),
                # "usage_requests": wp.user.usage_requests, # FIXME: Use UserRecords
                "kudos": wp.user.kudos,
                "kudos_accumulated": wp.user.compile_kudos_details().get("accumulated", 0),
                "ipaddr": request.remote_addr,
            },
        }
        self.kudos = 0
        if self.args.ratings:
            self.kudos = 5 * len(self.args.ratings)
            for r in self.args.ratings:
                if r.get("artifacts") is not None:
                    self.kudos += 5
            aesthetic_payload["ratings"] = self.args.ratings
            # If they only rated one, and rated it > 7, we assume it's the best of the set by default
            # Unless another bestof was selected (for some reason)
            if len(self.args.ratings) == 1 and len(procgen_ids) > 1:
                if self.args.ratings[0]["rating"] >= 7:
                    if not self.args.best or self.args.best == self.args.ratings[0]["id"]:
                        aesthetic_payload["best"] = self.args.ratings[0]["id"]
                elif self.args.best:
                    self.kudos += 15
                    aesthetic_payload["best"] = self.args.best
            if len(self.args.ratings) > 1:
                bestofs = None
                bestof_rating = -1
                for rating in self.args.ratings:
                    if rating["rating"] > bestof_rating:
                        bestofs = [rating["id"]]
                        bestof_rating = rating["rating"]
                        continue
                    if rating["rating"] > bestof_rating:
                        bestofs.append(rating["id"])
                        continue
                if len(bestofs) > 1:
                    if self.args.best:
                        if self.args.best not in bestofs:
                            raise e.InvalidAestheticAttempt(
                                "What are you even doing? How could the best image you "
                                "selected not be one of those with the highest aesthetic rating?",
                                rc="AestheticsConfused",
                            )
                        aesthetic_payload["best"] = self.args.best
                if len(bestofs) == 1:
                    aesthetic_payload["best"] = bestofs[0]
        else:
            self.kudos = 15
            aesthetic_payload["best"] = self.args.best
        # You can never get more kudos from rating that what you consumed
        if self.kudos >= wp.consumed_kudos:
            self.kudos = wp.consumed_kudos - 1
        logger.debug(aesthetic_payload)
        try:
            submit_req = requests.post(
                "https://ratings.aihorde.net/api/v1/rating/set",
                json=aesthetic_payload,
                timeout=3,
            )
            if not submit_req.ok:
                if submit_req.status_code == 403:
                    raise e.InvalidAestheticAttempt("This generation appears already rated", rc="AestheticsAlreadyExist")
                try:
                    error_msg = submit_req.json()
                except Exception:
                    raise e.InvalidAestheticAttempt(
                        f"Received unexpected response from rating server: {submit_req.text}",
                        rc="AestheticsServerRejected",
                    )
                raise e.InvalidAestheticAttempt(f"Rating Server returned error: {error_msg['message']}", rc="AestheticsServerError")
        except requests.exceptions.ConnectionError:
            raise e.InvalidAestheticAttempt("The rating server appears to be down", rc="AestheticsServerDown")
        except requests.exceptions.ReadTimeout:
            raise e.InvalidAestheticAttempt("The rating server took to long to respond", rc="AestheticsServerTimeout")
        except Exception as err:
            if type(err) is e.InvalidAestheticAttempt:
                raise err
            logger.error(f"Error when submitting Aesthetic: {err}")
            raise e.InvalidAestheticAttempt(
                "Oops, Something went wrong when submitting the request. Please contact us.",
            )
        wp.user.modify_kudos(self.kudos, "awarded", entry_type=KudosEntryType.AWARD)
        return ({"reward": self.kudos}, 200)


# I have to put it outside the class as I can't figure out how to
# extend the argparser and also pass it to the @api.expect decorator inside the class
class Interrogate(Resource):
    post_parser = reqparse.RequestParser()
    post_parser.add_argument("apikey", type=str, required=True, help="A User API key", location="headers")
    post_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )
    post_parser.add_argument(
        "forms",
        type=list,
        required=False,
        default=None,
        help="The acceptable forms with which to interrogate",
        location="json",
    )
    post_parser.add_argument("source_image", type=str, required=True, location="json")
    post_parser.add_argument(
        "trusted_workers",
        type=bool,
        required=False,
        default=False,
        help=f"When true, only {horde_title} trusted workers will serve this request. When False, Evaluating workers will also be used.",
        location="json",
    )
    post_parser.add_argument(
        "slow_workers",
        type=bool,
        default=True,
        required=False,
        help="When True, allows slower workers to pick up this request. Disabling this incurs an extra kudos cost.",
        location="json",
    )
    post_parser.add_argument("webhook", type=str, required=False, location="json")

    @api.expect(post_parser, models.input_interrogate_request_generation, validate=True)
    @api.marshal_with(
        models.response_model_interrogation,
        code=202,
        description="Interrogation Queued",
        skip_none=True,
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(503, "Maintenance Mode", models.response_model_error)
    @api.response(429, "Too Many Prompts", models.response_model_error)
    def post(self):
        """Initiate an Asynchronous request to interrogate an image.
        This endpoint will immediately return with the UUID of the request for interrogation.
        This endpoint will always be accepted, even if there are no workers available currently to fulfill this request.
        Perhaps some will appear in the next 20 minutes.
        Asynchronous requests live for 20 minutes before being considered stale and being deleted.
        """
        # logger.warning(datetime.utcnow())
        self.args = self.post_parser.parse_args()
        self.forms = []
        if self.args.forms:
            self.forms = self.args.forms
        self.user = None
        self.user_ip = request.remote_addr
        # For now this is checked on validate()
        self.safe_ip = True
        self.validate()
        # The upload is network I/O. End the read transaction validate() opened so nothing is held across it, and
        # do it before the interrogation row exists so an upload failure leaves nothing to clean up. The row is
        # keyed by the same id the upload used.
        db.session.commit()
        interrogation_id = get_db_uuid()
        # A URL source is stored in R2 like a base64 one, so workers fetch the copy that was checked here rather than
        # the client's URL, and the interrogation's R2 cleanup removes it.
        self.source_image, img, self.r2stored = ensure_source_image_uploaded(
            self.args.source_image,
            str(interrogation_id),
            force_r2=True,
        )
        self.image_tiles = calculate_image_tiles(img)
        if self.image_tiles > 255:
            raise e.ImageValidationFailed(
                f"Image is too large ({self.image_tiles} tiles) and would cause horde alchemists to run out of VRAM trying to process it.",
                rc="SourceImageResolutionExceeded",
            )
        self.interrogation = Interrogation(
            id=interrogation_id,
            user_id=self.user.id,
            trusted_workers=self.args.trusted_workers,
            slow_workers=self.args.slow_workers,
            ipaddr=self.user_ip,
            safe_ip=self.safe_ip,
            webhook=self.args.webhook,
        )
        self.interrogation.set_source_image(self.source_image, self.r2stored, self.image_tiles)
        self.interrogation.set_forms(self.forms)
        ret_dict = {"id": self.interrogation.id}
        return (ret_dict, 202)

    # We split this into its own function, so that it may be overriden and extended
    def validate(self):
        if settings.mode_maintenance():
            raise e.MaintenanceMode("Interrogate")
        for form in self.forms:
            if form.get("name") != "annotation":
                continue
            control_type = (form.get("payload") or {}).get("control_type")
            if control_type not in KNOWN_CONTROL_TYPES:
                raise e.BadRequest(
                    f"The 'annotation' form requires a payload.control_type from {KNOWN_CONTROL_TYPES}.",
                    rc="InvalidControlType",
                )
        if self.args.webhook and not self.args.webhook.startswith("https://"):
            raise e.BadRequest("webhooks need to point to an https endpoint.")
        with get_app().app_context():
            if self.args.apikey:
                self.user = database.find_user_by_api_key(self.args["apikey"])
            if not self.user:
                raise e.InvalidAPIKey("generation")
            self.username = self.user.get_unique_alias()
            i_count = database.count_waiting_interrogations(self.user)
            # More concurrency for interrogations
            user_limit = self.user.concurrency * 10
            if i_count + len(self.forms) > user_limit:
                raise e.TooManyPrompts(self.username, i_count + len(self.forms), user_limit)
        if settings.mode_raid() and not self.user.is_trustworthy():
            self.safe_ip = CounterMeasures.is_ip_safe(self.user_ip)
            # We allow unsafe IPs when being rate limited as they're only temporary
            if self.safe_ip is None:
                self.safe_ip = True
            # We actually block unsafe IPs for now to combat CP
            if not self.safe_ip:
                raise e.NotTrusted(rc="UntrustedUnsafeIP")


class InterrogationStatus(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    decorators = [limiter.limit("10/second", key_func=lim.get_request_path)]

    @api.expect(get_parser)
    # If I marshal it here, it overrides the marshalling of the child class unfortunately
    @api.marshal_with(
        models.response_model_interrogation_status,
        code=200,
        description="Interrogation Request Status",
    )
    @api.response(404, "Request Not found", models.response_model_error)
    def get(self, id):
        """Retrieve the full status of an interrogation request.
        This request will include all already generated images.
        As such, you are requested to not retrieve this endpoint often. Instead use the /check/ endpoint first
        """
        self.args = self.get_parser.parse_args()
        interrogation = database.get_interrogation_by_id(id)
        if not interrogation:
            raise e.RequestNotFound(
                id,
                "Interrogation",
                client_agent=self.args["Client-Agent"],
                ipaddr=request.remote_addr,
            )
        i_status = interrogation.get_status()
        return (i_status, 200)

    delete_parser = reqparse.RequestParser()
    delete_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    @api.expect(delete_parser)
    @api.marshal_with(
        models.response_model_interrogation_status,
        code=200,
        description="Interrogation Request Status",
    )
    @api.response(404, "Request Not found", models.response_model_error)
    def delete(self, id):
        """Cancel an unfinished interrogation request.
        This request will return all already interrogated image results.
        """
        self.args = self.delete_parser.parse_args()
        interrogation = database.get_interrogation_by_id(id)
        if not interrogation:
            raise e.RequestNotFound(
                id,
                "Interrogation",
                client_agent=self.args["Client-Agent"],
                ipaddr=request.remote_addr,
            )
        interrogation.cancel()
        i_status = interrogation.get_status()
        logger.info(f"Interrogation with ID {interrogation.id} has been cancelled.")
        return (i_status, 200)


class InterrogatePop(JobPopTemplate):
    gentype = "interrogation"
    worker_class = InterrogationWorker
    # The parser for RequestPop
    post_parser = reqparse.RequestParser()
    post_parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The API Key corresponding to a registered user",
        location="headers",
    )
    post_parser.add_argument(
        "name",
        type=str,
        required=True,
        help="The worker's unique name, to track contributions",
        location="json",
    )
    post_parser.add_argument(
        "priority_usernames",
        type=list,
        required=False,
        help="The usernames which get priority use on this worker",
        location="json",
    )
    post_parser.add_argument(
        "forms",
        type=list,
        required=False,
        help="The forms currently supported on this worker",
        location="json",
    )
    post_parser.add_argument(
        "amount",
        type=int,
        required=False,
        default=1,
        help="How many forms to pop at the same time",
        location="json",
    )
    post_parser.add_argument(
        "bridge_agent",
        type=str,
        required=False,
        default="unknown:0:unknown",
        location="json",
    )
    post_parser.add_argument(
        "threads",
        type=int,
        required=False,
        default=1,
        help="How many threads this worker is running. This is used to accurately the current power available in the horde",
        location="json",
    )
    post_parser.add_argument(
        "max_tiles",
        type=int,
        required=False,
        default=80,
        help="The maximum amount of 512x512 tiles this worker can post-process",
        location="json",
    )
    post_parser.add_argument(
        "annotation_types",
        type=list,
        required=False,
        default=None,
        help="The annotation control types this worker can fulfil",
        location="json",
    )

    decorators = [limiter.limit("60/second")]

    @api.expect(post_parser, models.input_model_interrogation_pop, validate=True)
    @api.marshal_with(
        models.response_model_interrogation_pop,
        code=200,
        description="Interrogation Popped",
    )
    @api.response(400, "Validation Error", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    def post(self):
        """Check if there are interrogation requests queued for fulfillment.
        This endpoint is used by registered workers only
        """
        self.args = self.post_parser.parse_args()
        # The inherited template post wraps _post_inner with the pop duration
        # metric and profiling span, labelling the series with this class's
        # interrogation gentype.
        return super().post()

    def _post_inner(self):
        # logger.warning(datetime.utcnow())
        self.priority_usernames = []
        if self.args.priority_usernames:
            self.priority_usernames = self.args.priority_usernames
            if any("#" not in user_id for user_id in self.priority_usernames):
                raise e.BadRequest(
                    "Priority usernames need to be provided in the form of 'alias#number'. Example: 'db0#1'",
                )
        self.forms = []
        if self.args.forms:
            self.forms = self.args.forms
        self.annotation_types = set(self.args.annotation_types or [])
        self.worker_ip = request.remote_addr
        self.validate()
        self.check_in()
        # See JobPopTemplate._post_inner: release the worker-row lock before
        # form evaluation instead of holding it for the rest of the pop.
        db.session.commit()
        # This ensures that the priority requested by the bridge is respected
        self.prioritized_forms = []
        # self.priority_users = [self.user]
        ## Start prioritize by bridge request ##

        pre_priority_user_ids = [x.split("#")[-1] for x in self.priority_usernames if x != ""]
        self.priority_user_ids = [self.user.id]
        # TODO move to database class
        p_users_id_from_db = db.session.query(User.id).filter(User.id.in_(pre_priority_user_ids)).all()
        if p_users_id_from_db:
            self.priority_user_ids.extend([x.id for x in p_users_id_from_db])

        priority_list = database.get_sorted_forms_filtered_to_worker(
            worker=self.worker,
            forms_list=self.forms,
            priority_user_ids=self.priority_user_ids,
            annotation_types=self.annotation_types,
        )
        for form in priority_list:
            if not self._supports_annotation_type(form):
                continue
            # We append to the list so that we have the prioritized forms first
            self.prioritized_forms.append(form)

        # If we already have 100 requests from prioritized users, we don't want to do another DB call
        if len(self.prioritized_forms) < 100:
            for form in database.get_sorted_forms_filtered_to_worker(
                worker=self.worker,
                forms_list=self.forms,
                excluded_forms=self.prioritized_forms,
                annotation_types=self.annotation_types,
            ):
                if not self._supports_annotation_type(form):
                    continue
                self.prioritized_forms.append(form)
        # logger.warning(datetime.utcnow())
        worker_ret = {"forms": []}
        for form in self.prioritized_forms:
            try:
                can_interrogate, skipped_reason = self.worker.can_interrogate(form)
            except Exception as err:
                logger.error(f"Error when checking interrogation for worker. Skipping: {err}.")
                continue
            if not can_interrogate:
                # We don't report on secret skipped reasons
                # as they're typically countermeasures to raids
                if skipped_reason != "secret":
                    self.skipped[skipped_reason] = self.skipped.get(skipped_reason, 0) + 1
                # logger.warning(datetime.utcnow())
                continue
            # There is a chance that by the time we finished all the checks, another worker picked up the WP.
            # So we do another final check here before picking it up to avoid sending the same WP to two workers by mistake.
            # time.sleep(random.uniform(0, 1))
            if not form.is_waiting():
                continue
            try:
                form_ret = form.pop(self.worker)
            except Exception as err:
                logger.error(f"Error when popping interrogation. Skipping: {err}.")
                continue
            # logger.debug(worker_ret)
            if form_ret is None:
                continue
            worker_ret["forms"].append(form_ret)
            if len(worker_ret["forms"]) >= self.args.amount:
                # logger.debug(worker_ret)
                return (worker_ret, 200)
        if len(worker_ret["forms"]) >= 1:
            # logger.debug(worker_ret)
            return (worker_ret, 200)
        # We report maintenance exception only if we couldn't find any jobs
        if self.worker.maintenance:
            raise e.WorkerMaintenance(self.worker.maintenance_msg)
        # logger.warning(datetime.utcnow())
        return ({"skipped": self.skipped}, 200)

    def _supports_annotation_type(self, form):
        """Return whether this worker advertises the annotation type requested by ``form``."""
        if form.name != "annotation":
            return True
        if not self.annotation_types:
            return False
        payload = form.payload or {}
        return payload.get("control_type") in self.annotation_types

    def check_in(self):
        self.worker.check_in(
            max_tiles=self.args.max_tiles,
            forms=self.forms,
            annotation_types=self.annotation_types,
            safe_ip=self.safe_ip,
            ipaddr=self.worker_ip,
            threads=self.args.threads,
            bridge_agent=self.args.bridge_agent,
            priority_usernames=self.priority_usernames,
        )


class InterrogateSubmit(Resource):
    decorators = [limiter.limit("60/second")]

    post_parser = reqparse.RequestParser()
    post_parser.add_argument(
        "apikey",
        type=str,
        required=True,
        help="The worker's owner API key",
        location="headers",
    )
    post_parser.add_argument(
        "id",
        type=str,
        required=True,
        help="The processing generation uuid",
        location="json",
    )
    post_parser.add_argument(
        "result",
        type=dict,
        required=True,
        help="The completed interrogation form results",
        location="json",
    )
    post_parser.add_argument(
        "state",
        type=str,
        required=False,
        default="ok",
        help="The state of this returned generation.",
        location="json",
    )

    @api.expect(post_parser)
    @api.marshal_with(
        models.response_model_job_submit,
        code=200,
        description="Interrogation Submitted",
    )
    @api.response(400, "Generation Already Submitted", models.response_model_error)
    @api.response(401, "Invalid API Key", models.response_model_error)
    @api.response(403, "Access Denied", models.response_model_error)
    @api.response(404, "Request Not Found", models.response_model_error)
    def post(self):
        """Submit the results of an interrogated image.
        This endpoint is used by registered workers only
        """
        t0 = time.monotonic()
        with pyroscope_tag(endpoint="job_submit"), logfire.span("horde.job_submit"):
            try:
                return self._post_inner()
            finally:
                submit_duration.record(time.monotonic() - t0, {"horde.gentype": "interrogation"})

    def _post_inner(self):
        self.args = self.post_parser.parse_args()
        self.validate()
        self.kudos = self.form.deliver(
            result=self.args.result,
            state=self.args.state,
        )
        # -1 means faulted
        if self.kudos == -1:
            return ({"reward": 0}, 200)
        if self.kudos == 0 and not self.form.worker.maintenance:
            raise e.DuplicateGen(self.form.worker.name, self.args["id"])
        return ({"reward": self.kudos}, 200)

    def validate(self):
        self.form = database.get_form_by_id(self.args["id"])
        if not self.form:
            raise e.InvalidJobID(self.args["id"])
        self.user = database.find_user_by_api_key(self.args["apikey"])
        if not self.user:
            raise e.InvalidAPIKey("worker submit:" + self.args["name"])
        if self.user != self.form.worker.user:
            raise e.WrongCredentials(self.user.get_unique_alias(), self.form.worker.name)


class ImageHordeStatsTotals(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    @logger.catch(reraise=True)
    @cache.cached(timeout=50)
    @api.expect(get_parser)
    @api.marshal_with(
        models.response_model_stats_img_totals,
        code=200,
        description=f"{horde_title} generated images statistics",
    )
    def get(self):
        """Details how many images have been generated in the past minux,hour,day,month and total
        Also shows the amount of pixelsteps for the same timeframe.
        """
        return get_compiled_imagegen_stats_totals(), 200


class ImageHordeStatsModels(Resource):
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
        "model_state",
        required=False,
        default="known",
        type=str,
        help=(
            "If 'known', only show stats for known models in the model reference. "
            "If 'custom' only show stats for custom models. "
            "If 'all' shows stats for all models."
        ),
        location="args",
    )

    @logger.catch(reraise=True)
    @cache.cached(timeout=50, query_string=True)
    @api.expect(get_parser)
    @api.response(400, "Validation Error", models.response_model_error)
    @api.marshal_with(
        models.response_model_stats_models,
        code=200,
        description=f"{horde_title} generated images statistics per model",
    )
    def get(self):
        """Details how many images were generated per model for the past day, month and total"""
        self.args = self.get_parser.parse_args()
        if self.args.model_state not in ["known", "custom", "all"]:
            raise e.BadRequest("'model_state' needs to be one of ['known', 'custom', 'all']")
        return get_compiled_imagegen_stats_models(self.args.model_state), 200


class ImageSamplerConstraints(Resource):
    get_parser = reqparse.RequestParser()
    get_parser.add_argument(
        "Client-Agent",
        default="unknown:0:unknown",
        type=str,
        required=False,
        help="The client name and version",
        location="headers",
    )

    decorators = [limiter.exempt]

    @logger.catch(reraise=True)
    @api.expect(get_parser)
    @api.response(200, "Constraints Published", models.response_model_sampler_constraints)
    def get(self):
        """Which solver settings each sampler accepts, what a step of it costs, and what cannot be combined

        Everything this validates a request against, published so a client can offer only the settings a
        sampler actually has and can price a request before sending it. The hard sections mirror the
        rejections exactly: a request breaking one of them is refused rather than adjusted.
        Recommendations are advisory and each carries the provenance of the claim, because they range
        from statements by the image backend's own author to third-party folklore.
        """
        # The document is a pure function of the installed code, so it is compiled once per process and
        # held rather than cached between them: a response cache could only ever return what this
        # process already has, and would outlive the build that filled it.
        return published_sampler_constraints(), 200
