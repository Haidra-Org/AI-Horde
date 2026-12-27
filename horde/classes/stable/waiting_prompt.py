# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import copy
import math
import os
import random
import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import logfire
from horde_sdk.generation_parameters.image.sampler_work import SamplerWorkEstimate, SamplerWorkUnitCount
from sqlalchemy.orm import Mapped, relationship
from sqlalchemy.sql import expression

from horde import vars as hv
from horde.baseline_policy import kudos_multiplier, policy
from horde.bridge_reference import check_bridge_capability
from horde.classes.base.kudos import StyleReward
from horde.classes.base.waiting_prompt import WaitingPrompt
from horde.classes.stable.kudos import KudosModel
from horde.consts import (
    HEAVY_POST_PROCESSORS,
    KNOWN_LCM_LORA_IDS,
    KNOWN_LCM_LORA_VERSIONS,
    KNOWN_POST_PROCESSORS,
    LEGACY_SCHEDULERS,
    scheduler_for_request,
)
from horde.enums import RequestTerminalOutcome
from horde.flask import db
from horde.image import convert_pil_to_b64
from horde.logger import logger
from horde.metrics import (
    wp_activate_post_kudos_duration,
    wp_activate_post_super_duration,
    wp_calculate_kudos_duration,
    wp_kudos_model_duration,
)
from horde.model_reference import model_reference
from horde.r2 import (
    download_source_image,
    download_source_mask,
    generate_procgen_upload_url,
)
from horde.sampler_work_policy import (
    estimate_request_sampler_work,
    maximum_request_trajectory_steps_for_work_budget,
    sampler_work_request_from_payload,
)
from horde.utils import get_random_seed, parse_image_seed

if TYPE_CHECKING:
    from horde.classes.stable.processing_generation import ImageProcessingGeneration


class ImageWaitingPrompt(WaitingPrompt):
    __mapper_args__ = {
        "polymorphic_identity": "image",
    }
    # TODO: Find a way to index width*height
    width = db.Column(db.Integer, default=512, nullable=False, server_default=expression.literal(512))
    height = db.Column(db.Integer, default=512, nullable=False, server_default=expression.literal(512))
    _source_references: tuple[str | None, str | None] = (None, None)
    """The source image and mask references given to ``activate``, assigned to their columns inside ``_activate``.

    Not a mapped column: it survives the session rollback of a deadlock retry, which discards unflushed column
    changes, so each attempt assigns the references again.
    """
    source_image = db.Column(db.Text, default=None)
    source_processing = db.Column(db.String(12), default="img2img", nullable=False, server_default="img2img")
    source_mask = db.Column(db.Text, default=None)
    censor_nsfw = db.Column(
        db.Boolean,
        default=False,
        nullable=False,
        server_default=expression.literal(False),
    )
    seed = db.Column(db.BigInteger, default=None)
    seed_variation = db.Column(db.Integer, default=None)
    r2 = db.Column(
        db.Boolean,
        default=False,
        nullable=False,
        index=True,
        server_default=expression.literal(False),
    )
    shared = db.Column(
        db.Boolean,
        default=False,
        nullable=False,
        server_default=expression.literal(False),
    )
    processing_gens: Mapped[list[ImageProcessingGeneration]] = relationship(
        "ImageProcessingGeneration",
        back_populates="wp",
        passive_deletes=True,
        cascade="all, delete-orphan",
    )

    @logger.catch(reraise=True)
    def extract_params(self):
        self.n = self.params.pop("n", 1)
        self.jobs = self.n
        # We store width and height individually in the DB to allow us to index them easier
        if "width" not in self.params:
            self.params["width"] = 512
        if "height" not in self.params:
            self.params["height"] = 512
        if "steps" not in self.params:
            if self.params.get("control_type"):
                self.params["steps"] = 20
            else:
                self.params["steps"] = 30
        elif self.params.get("control_type") and self.params["steps"] > 40:
            # I transpaently limit CN max steps to 40
            self.params["steps"] = 40
        if "sampler_name" not in self.params:
            self.params["sampler_name"] = "k_euler_a"
        if "cfg_scale" not in self.params:
            self.params["cfg_scale"] = 5.0
        if "karras" not in self.params:
            self.params["karras"] = True
        # Resolve the schedule once, here, so the dispatched payload states it outright instead of every
        # consumer re-deriving it from the flag. Keep the legacy flag synchronized when the explicitly
        # selected schedule is one it can express: bridges too old to read `scheduler` render from this
        # flag, so a contradictory pair would otherwise silently produce the wrong image.
        if self.params.get("scheduler") in LEGACY_SCHEDULERS:
            self.params["karras"] = self.params["scheduler"] == "karras"
        elif not self.params.get("scheduler"):
            self.params["scheduler"] = scheduler_for_request(None, self.params["karras"])
        self.width = self.params["width"]
        self.height = self.params["height"]
        # Silent change
        # if any(model_name.startswith("stable_diffusion_2") for model_name in self.get_model_names()):
        #     self.params['sampler_name'] = "dpmsolver"
        # The total amount of to pixelsteps requested.
        if "SDXL_beta::stability.ai#6901" in self.get_model_names():
            self.seed = self.seed_to_int(self.params.get("seed"))
        elif self.params.get("seed") == "":
            self.seed = None
        elif self.params.get("seed") is not None:
            # logger.warning([self,'seed' in params, params])
            self.seed = self.seed_to_int(self.params.pop("seed"))
        if "seed_variation" in self.params:
            self.seed_variation = self.params.pop("seed_variation")
            # I set the seed_to_int now, because it's anyway going to be incremented by the seed_variation
            # I am not doing it in get_job_payload() because there seems to be a race condition
            # in where even though I set self.gen_payload["seed"] to seed_to_int()
            # It then crashes in self.gen_payload["seed"] += self.seed_variation trying to None + Int
            if self.seed is None:
                self.seed = self.seed_to_int(self.seed)
        # logger.debug(self.params)
        # logger.debug([self.prompt,self.params['width'],self.params['sampler_name']])
        # Usage is counted in model evaluations rather than denoising steps, so a solver that evaluates
        # the model more than once per step is recorded at what it actually consumed.
        self.things = self.width * self.height * self.get_estimated_sampler_work().work_units.value
        self.total_usage = round(self.things * self.n / hv.thing_divisors["image"], 2)
        # Education accounts get some settings hardcoded regardless of the request
        if self.user.education:
            self.nsfw = False
            self.censor_nsfw = True
            self.trusted_workers = True
            self.shared = False
        self.prepare_job_payload(self.params)
        # logger.debug(self.params)
        # logger.debug(self.prompt)

    @logger.catch(reraise=True)
    def prepare_job_payload(self, initial_dict=None):
        """Prepares the default job payload, without committing. This might be further adjusted per job in get_job_payload()"""
        if not initial_dict:
            initial_dict = {}
        self.gen_payload = initial_dict.copy()
        self.gen_payload["prompt"] = self.prompt
        # We always send only 1 iteration to Stable Diffusion
        self.gen_payload["batch_size"] = 1
        self.gen_payload["ddim_steps"] = self.params["steps"]
        self.gen_payload["seed"] = self.seed
        # If they want the seed randomized and also a seed variation, we randomize the seed in advance
        if self.seed is None and self.seed_variation:
            self.seed = self.seed_to_int(self.seed)
        del self.gen_payload["steps"]

    @logger.catch(reraise=True)
    def get_job_payload(self, current_n):
        ret_payload = copy.deepcopy(self.gen_payload)
        # If self.seed is None, we randomize the seed we send to the worker each time.
        if self.seed is None:
            ret_payload["seed"] = self.seed_to_int(self.seed)
        elif self.seed_variation:
            ret_payload["seed"] = self.seed + (self.seed_variation * current_n)
            while ret_payload["seed"] >= 2**32:
                ret_payload["seed"] = ret_payload["seed"] >> 32
        else:
            ret_payload["seed"] = self.seed
        if not self.nsfw and self.censor_nsfw:
            ret_payload["use_nsfw_censor"] = True
        if "SDXL_beta::stability.ai#6901" in self.get_model_names():
            pipline_name = f"pipeline{2 - current_n}"
            ret_payload["special"] = {
                "model_name": pipline_name,
                "pair_id": str(self.id),
                "comfy_pipeline": f"{pipline_name}.json",
            }
        return ret_payload

    def get_submitted_request(self) -> dict[str, Any]:
        """Extend the base request with the image fields, restoring the seed the row keeps in its own columns.

        Source images are reported as the object storage references they were replaced with on upload,
        not the base64 payload the client sent.
        """
        ret_dict = super().get_submitted_request()
        if self.seed is not None:
            ret_dict["params"]["seed"] = str(self.seed)
        if self.seed_variation is not None:
            ret_dict["params"]["seed_variation"] = self.seed_variation
        ret_dict.update(
            {
                "nsfw": self.nsfw,
                "censor_nsfw": self.censor_nsfw,
                "source_image": self.source_image,
                "source_processing": self.source_processing,
                "source_mask": self.source_mask,
                "r2": self.r2,
                "shared": self.shared,
            },
        )
        return ret_dict

    def get_share_metadata(self):
        """This is uploaded along with the image to the shared R2, when this WP shared"""
        ret_dict = {
            "prompt": self.prompt,
            "width": self.params["width"],
            "height": self.params["height"],
            "steps": self.params["steps"],
            "sampler": self.params["sampler_name"],
            "cfg": self.params["cfg_scale"],
            "karras": self.params.get("karras", True),
            "pp": self.params.get("post_processing", []),
            "set": str(self.id),
            "user_type": "oauth",
        }
        if self.user.is_anon():
            ret_dict["user_type"] = "anon"
        elif self.user.is_pseudonymous():
            ret_dict["user_type"] = "pseudonymous"
        return ret_dict

    def get_pop_payload(self, procgen_list, payload):
        if payload:
            # They're all the same, so we pick up the first to extract some var
            procgen = procgen_list[0]
            # Keep the legacy worker response shape unchanged. Requests carrying a schedule that cannot
            # be represented by `karras` never reach these bridges, and extract_params synchronizes the
            # flag for explicit legacy schedules, so removing this unknown field loses no instruction.
            if not check_bridge_capability("scheduler", procgen.worker.bridge_agent):
                payload.pop("scheduler", None)
            payload["n_iter"] = len(procgen_list)
            prompt_payload = {
                "payload": payload,
                "id": procgen.id,
                "model": procgen.model,
                "ids": [g.id for g in procgen_list],
                "ttl": procgen_list[0].job_ttl,
                "shared": self.shared,
            }
            if self.source_image and check_bridge_capability("img2img", procgen.worker.bridge_agent):
                if check_bridge_capability("r2_source", procgen.worker.bridge_agent):
                    prompt_payload["source_image"] = self.source_image
                else:
                    src_img = download_source_image(self.id)
                    if src_img:
                        prompt_payload["source_image"] = convert_pil_to_b64(src_img, 50)
                prompt_payload["source_processing"] = self.source_processing
                if self.source_mask:
                    if check_bridge_capability("r2_source", procgen.worker.bridge_agent):
                        prompt_payload["source_mask"] = self.source_mask
                    else:
                        src_msk = download_source_mask(self.id)
                        if src_msk:
                            prompt_payload["source_mask"] = convert_pil_to_b64(src_msk, 50)
            if self.extra_source_images and check_bridge_capability("extra_source_images", procgen.worker.bridge_agent):
                prompt_payload["extra_source_images"] = self.extra_source_images["esi"]
            # We always ask the workers to upload the generation to R2 instead of sending it back as b64
            # If they send it back as b64 anyway, we upload it outselves
            prompt_payload["r2_upload"] = generate_procgen_upload_url(str(procgen.id), self.shared)
            prompt_payload["r2_uploads"] = [generate_procgen_upload_url(str(p.id), self.shared) for p in procgen_list]
        else:
            prompt_payload = {}
            self.faulted = True
            self.claim_terminal_outcome(RequestTerminalOutcome.FAULTED, commit=False)
            db.session.commit()
        # logger.debug([payload,prompt_payload])
        return prompt_payload

    def activate(
        self,
        downgrade_wp_priority=False,
        source_image=None,
        source_mask=None,
        extra_source_images=None,
        kudos_adjustment=0,
        *,
        style_reward: StyleReward | None = None,
        lowest_priority: bool = False,
    ):
        # We separate the activation from __init__ as often we want to check if there's a valid worker for it
        # Before we add it to the queue
        # Kept outside the mapped columns so a deadlock retry, which rolls the session back, can assign them again.
        self._source_references = (source_image, source_mask)
        super().activate(
            downgrade_wp_priority,
            extra_source_images=extra_source_images,
            kudos_adjustment=kudos_adjustment,
            style_reward=style_reward,
            lowest_priority=lowest_priority,
        )
        _t_post = time.monotonic()
        try:
            prompt_type = "txt2img"
            if self.source_image:
                prompt_type = self.source_processing
            _t_pk = time.monotonic()
            try:
                proxied_account = ""
                if self.proxied_account:
                    proxied_account = f":{self.proxied_account}"
                if self.service_user_id is not None:
                    proxied_account += f" (sent by service account #{self.service_user_id})"
                # Materialise every ORM-driven value BEFORE string formatting.
                # Each of ``self.user.get_unique_alias()``, ``self.get_model_names()``
                # and iterating ``self.workers`` triggers a lazy-load, which checks
                # out a connection from the pool. Under pool saturation this causes
                # ~1s of p99 latency per attribute access in sequence; pre-fetching
                # here collapses that to a single connection checkout.
                #
                # No explicit ``db.session.commit()`` is issued here: an empty
                # commit still acquires a pool connection and incurs a COMMIT
                # round-trip (~3.5s p99 regression under saturation for zero benefit).
                user_alias = self.user.get_unique_alias()
                model_names = self.get_model_names()
                worker_ids = [str(w.worker_id) for w in self.workers] if self.workers else None
                wp_id = self.id
                ipaddr = self.ipaddr
                client_agent = self.client_agent
                width = self.width
                height = self.height
                trajectory_steps = self.get_requested_trajectory_steps()
                estimated_work_units = self.get_estimated_sampler_work().work_units.value
                n_value = self.n
                kudos_value = self.kudos
                total_usage = self.total_usage
                params_copy = dict(self.params) if self.params else {}
                worker_blacklist = self.worker_blacklist
                slow_workers = self.slow_workers
                log_msg = (
                    f"New {prompt_type} prompt with ID {wp_id} by {user_alias}{proxied_account} "
                    f"({ipaddr}) ({client_agent}): "
                    f"w:{width} * h:{height} * trajectory_steps:{trajectory_steps} * "
                    f"estimated_work_units:{estimated_work_units} * n:{n_value} "
                    + (f"using model(s) {', '.join(model_names)} " if model_names else "(no model specified) ")
                )
                if params_copy.get("post_processing"):
                    log_msg += f"| post processing {', '.join(params_copy['post_processing'])} "
                if params_copy.get("control_type"):
                    log_msg += f"| control type {params_copy['control_type']} "
                if params_copy.get("loras"):
                    log_msg += f"| loras {', '.join(lora['name'] for lora in params_copy['loras'])} "
                if params_copy.get("tis"):
                    log_msg += f"| tis {', '.join(ti['name'] for ti in params_copy['tis'])} "
                log_msg += f"| workers {', '.join(worker_ids) if worker_ids else 'any'} "
                if worker_blacklist:
                    log_msg += f"| blacklist {worker_blacklist} "
                if slow_workers:
                    log_msg += f"| slow_workers {slow_workers} "
                log_msg += f"== {total_usage} Total MPs for {kudos_value} kudos."
                logger.info(log_msg)
            finally:
                wp_activate_post_kudos_duration.record(time.monotonic() - _t_pk, {})
        finally:
            wp_activate_post_super_duration.record(time.monotonic() - _t_post, {})

    def seed_to_int(self, seed: str | int | None = None) -> int:
        """Resolve an image seed, drawing a random value only for an absent or empty seed.

        Args:
            seed: The submitted string or a previously resolved integer.

        Returns:
            The seed to use for generation.
        """
        if isinstance(seed, int):
            return seed
        if seed is None or seed == "":
            return get_random_seed(self.n)
        return parse_image_seed(seed)

    def calculate_extra_kudos_burn(self, kudos):
        """I have to extend this function for the stable cost, to add an extra cost when it's an img2img
        img2img burns more kudos than it generates, due to the extra bandwidth costs to the horde.
        Also extra cost when upscaling
        """
        if self.source_image:
            kudos = kudos * 1.3
        for pp in self.gen_payload.get("post_processing", []):
            kudos = kudos * KNOWN_POST_PROCESSORS[pp]
        # This represents the cost of using the resources of the horde
        horde_tax = 3
        # Sharing images reduces the tax
        if self.shared:
            horde_tax = 1
        if kudos < 10:
            horde_tax -= 1
        horde_tax = 1  # FIXME: hlky meltdown disabled sharing
        kudos += horde_tax
        if not self.slow_workers:
            kudos = kudos * 1.2
        if self.worker_blacklist:
            kudos = kudos * 1.1
        return kudos

    def record_usage(self, **kwargs) -> Decimal:
        kwargs["usage_type"] = "image"
        return super().record_usage(**kwargs)

    # We can calculate the kudos in advance as they model doesn't affect them
    def _activate(self, *args, **kwargs) -> None:
        """Activate the request with its source references and its price in the same transaction.

        The pop reads the price and the source references of an active request, so they are written by the commit
        that makes it active rather than by later commits of their own. The assignment runs inside the retried unit
        because a deadlock retry rolls the session back, which discards unflushed column changes.
        """
        source_image, source_mask = self._source_references
        if source_image or source_mask:
            self.source_image = source_image
            self.source_mask = source_mask
        with logfire.span("horde.wp.calculate_kudos", wp_id=str(self.id)):
            _t_kudos = time.monotonic()
            try:
                self.calculate_kudos()
            finally:
                wp_calculate_kudos_duration.record(time.monotonic() - _t_kudos, {})
        super()._activate(*args, **kwargs)

    def calculate_kudos(self):
        """Mutate ``kudos`` to the request's price and return it, without committing.

        Activation persists it with the activation commit; the dry-run quote and the status read only use the value.
        """
        #
        # Legacy calculation
        #
        if os.getenv("HORDE_REQUIRE_MATCHED_TARGETING", "0") == "1" and len(self.workers) > 0:
            self.kudos = 0.1
            return self.kudos
        legacy_kudos_cost = 0
        result = pow(
            (self.params.get("width", 512) * self.params.get("height", 512)) - (64 * 64),
            1.75,
        ) / pow((1024 * 1024) - (64 * 64), 1.75)
        # We need to calculate the steps, without affecting the actual steps requested
        # because some samplers are effectively doubling their steps
        steps = self.params.get("steps")
        legacy_kudos_cost = round((0.1232 * steps) + result * (0.1232 * steps * 8.75), 2)
        # For each post processor in requested, we increase the cost by 20%
        for post_processor in self.gen_payload.get("post_processing", []):
            legacy_kudos_cost = round(legacy_kudos_cost * 1.2, 2)
        if self.gen_payload.get("control_type") and not self.gen_payload.get("return_control_map", False):
            legacy_kudos_cost = round(legacy_kudos_cost * 3, 2)

        #
        # Model based calculation
        #
        kudos_model = KudosModel()
        try:
            model_params = self.params.copy()
            ## IMPORTANT: When adjusting this, also adjust ImageAsyncGenerate.get_hashed_params_dict()
            # That's normally not in the params
            model_params["source_processing"] = self.source_processing if self.source_image else "txt2img"
            model_params["source_image"] = True if self.source_image else False
            model_params["source_mask"] = True if self.source_mask else False
            _t_model = time.monotonic()
            try:
                self.kudos = kudos_model.calculate_kudos(model_params)
            finally:
                wp_kudos_model_duration.record(time.monotonic() - _t_model, {})
        except Exception as e:
            logger.error(f"Error calculating kudos for {self.id}, defaulting to legacy calculation (exception): {e}")
            self.kudos = legacy_kudos_cost
        logger.debug(f"Old Kudos {legacy_kudos_cost} / New Kudos {self.kudos} for {self.id}")
        kudos_difference = abs(legacy_kudos_cost - self.kudos)
        if kudos_difference > (legacy_kudos_cost * 0.5):
            logger.debug(
                f"Kudos difference is more than 50% of the legacy cost ({legacy_kudos_cost}) for {self.id} difference={kudos_difference}",
            )
        # If they're requesting LoRas, we're adding 3 extra kudos per lora requested
        # To make up for time lost downloading
        self.kudos += len(self.params.get("loras", [])) * 3
        # If they've requested TIs, we add 1 kudos extra
        if self.params.get("tis"):
            self.kudos += 1
        return self.kudos

    def require_upfront_kudos(self, counted_totals, total_threads):
        """Returns A tuple
        First entry in the tuple is True if this wp requires that the user already has the required kudos to fulfil it
        else is False
        Second entry in the tuple is the max resolution that can be used without upfront kudos
        Third entry in the tuple is whether the upfront kudos requirement prevents downgrading to resolve this.
        """
        queue = counted_totals["queued_requests"]
        max_res = 1024 + (total_threads * 10) - round(queue * 0.9)
        if not self.slow_workers:
            return (True, max_res, False)
        if max_res < 576:
            max_res = 576
        model_names = self.get_model_names()
        # An architecture that renders poorly or not at all below its floor gets that floor regardless
        # of queue pressure, rather than being downgraded into producing nothing usable.
        baselines = model_reference.get_all_model_baselines(model_names)
        baseline_floor = max((policy(baseline).resolution_floor for baseline in baselines), default=0)
        if max_res < baseline_floor:
            max_res = baseline_floor
        if max_res > 1024:
            max_res = 1024
        estimated_work_units = self.get_estimated_sampler_work().work_units.value
        # LCM's free-tier operational budget is 10 first-order-equivalent work units.
        if self.is_using_lcm() and estimated_work_units > 10:
            return (True, max_res, False)
        # Model requirement values seed the service's first-order-equivalent work budgets. They are not
        # used here as trajectory-quality validation.
        if any(model_reference.get_model_requirements(mn).get("max_steps", 40) < estimated_work_units for mn in model_names):
            return (True, max_res, False)
        if self.width * self.height > max_res * max_res:
            return (True, max_res, False)
        if self.params.get("control_type") and estimated_work_units > 20:
            return (True, max_res, False)
        # haven't decided yet if this is a good idea.
        # if 'RealESRGAN_x4plus' in self.gen_payload.get('post_processing', []):
        #     return(True,max_res)
        # if HORDE_UPFRONT_KUDOS_ON_WORKERLIST is set to 1, then specifying a worker allow/deny list requires upfront kudos
        if os.getenv("HORDE_UPFRONT_KUDOS_ON_WORKERLIST", "0") == "1" and len(self.workers) > 0:
            return (True, max_res, True)
        return (False, max_res, False)

    def downgrade(self, max_resolution: int) -> bool:
        """Atomically fit this request within free-tier resolution and sampler-work budgets.

        Returns false without mutation when the sampler's accounting profile cannot be made to fit by
        reducing trajectory steps. In particular, adaptive work estimates are request-independent and
        never trigger sampler substitution.
        """
        area_limit = max_resolution * max_resolution
        area = self.width * self.height
        new_width = self.width
        new_height = self.height
        if area > area_limit:
            # Scale to fit into max_resolution
            scale = math.sqrt(area_limit / area)
            new_width = int(new_width * scale)
            new_height = int(new_height * scale)

            # Snap down to multiple of 64
            new_width = (new_width // 64) * 64
            new_height = (new_height // 64) * 64

            # Decrement more if needed (just in case we missed some edge case)
            while new_width * new_height > area_limit:
                if new_width >= new_height:
                    new_width -= 64
                else:
                    new_height -= 64

            # Minimum size
            if new_width * new_height < 512 * 512:
                new_width = 512
                new_height = 512
        max_work_units = min(
            (model_reference.get_model_requirements(mn).get("max_steps", 40) for mn in self.get_model_names()),
            default=40,
        )
        if self.params.get("control_type"):
            max_work_units = 20
        if self.is_using_lcm():
            max_work_units = 10
        work_request = sampler_work_request_from_payload(self.params)
        maximum_steps = maximum_request_trajectory_steps_for_work_budget(
            work_request,
            work_budget=SamplerWorkUnitCount(int(max_work_units)),
        )
        if maximum_steps is None:
            return False

        new_steps = maximum_steps.value
        downgraded = (new_width, new_height, new_steps) != (self.width, self.height, self.params["steps"])
        self.slow_workers = True
        if downgraded:
            self.width = new_width
            self.height = new_height
            self.params["steps"] = new_steps
            self.params["width"] = self.width
            self.params["height"] = self.height
            self.gen_payload["height"] = self.height
            self.gen_payload["width"] = self.width
            self.gen_payload["ddim_steps"] = self.params["steps"]
            self.things = self.width * self.height * self.get_estimated_sampler_work().work_units.value
            self.total_usage = round(self.things * self.n / hv.thing_divisors["image"], 2)
            logger.info(f"Image WP {self.id} was downgraded to {self.width}x{self.height}x{self.params['steps']}")
            db.session.commit()
        return True

    def is_using_lcm(self):
        if self.params["sampler_name"] == "lcm":
            return True
        for lora in self.params.get("loras", []):
            if lora.get("is_version"):
                if lora["name"] in KNOWN_LCM_LORA_VERSIONS:
                    return True
            elif lora["name"] in KNOWN_LCM_LORA_IDS:
                return True

    def get_requested_trajectory_steps(self):
        """Return requested denoising-schedule progress without applying accounting policy."""
        return sampler_work_request_from_payload(self.params).trajectory_steps.value

    def get_estimated_sampler_work(self) -> SamplerWorkEstimate:
        """Return AI-Horde's operational work estimate for this request."""
        return estimate_request_sampler_work(sampler_work_request_from_payload(self.params))

    def log_faulted_prompt(self):
        source_processing = "txt2img"
        if self.source_image:
            source_processing = self.source_processing
        logger.warning(
            f"Faulting waiting {source_processing} prompt {self.id} with payload '{self.gen_payload}' due to too many faulted jobs",
        )

    def get_status(self, **kwargs):
        ret_dict = super().get_status(**kwargs)
        ret_dict["shared"] = self.shared
        return ret_dict

    def get_generations(self):
        generations = super().get_generations()
        if "SDXL_beta::stability.ai#6901" in self.get_model_names():
            random.shuffle(generations)
        return generations

    def extrapolate_dry_run_kudos(self, extra_source_images_count=0, kudos_adjustment=0):
        kudos = self.calculate_kudos()
        if len(self.models) > 0:
            model_name = self.models[0].model
        else:
            model_name = "SDXL 1.0"
        # The horde tax has to match the one _activate() charges, or the quote underpromises
        # what the same request costs when it's not a dry run. It is a flat per-request cost,
        # so the baseline multipliers do not apply to it.
        horde_tax = 1 + (5 * extra_source_images_count) + kudos_adjustment
        baseline_multiplier = kudos_multiplier(
            model_reference.get_model_baseline(model_name),
            hires_fix=bool(self.params.get("hires_fix", False)),
            qr_code=self.params.get("workflow") == "qr_code",
        )
        return (self.calculate_extra_kudos_burn(kudos) * self.n * baseline_multiplier) + horde_tax

    def get_amount_calculation_things(self):
        return self.width * self.height

    def has_heavy_operations(self):
        for pp in self.params.get("post_processing", []):
            if pp in HEAVY_POST_PROCESSORS:
                return True
        if self.params.get("transparent", False):
            return True
        return False

    def get_highest_model_batching_multiplier(self):
        baselines = model_reference.get_all_model_baselines(self.get_model_names())
        # The job can be dispatched for any requested model, so the batch count has to suit the heaviest.
        return max((policy(baseline).batching for baseline in baselines), default=1)

    def count_pp(self):
        return len(self.params.get("post_processing", []))
