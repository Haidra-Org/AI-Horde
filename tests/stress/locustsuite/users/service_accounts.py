# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Locust users for the service account scenario.

One service account sends requests for many simulated end users. Each end user has a stable ``proxied_account`` and, when
the service's proxy passkey is configured, a stable forwarded address.

- ``ServiceRequester`` submits image and text requests for end users and cancels each one a moment later.
- ``ServiceModerator`` flags, blocks and clears a rotating group of end users and reads the restriction listing.

The end users are split by index. The first ones stay blocked for the whole run and the next ones stay flagged. The
``ServiceModerator`` users change the next ``ROTATING_USERS`` end users, and the rest are never restricted.

Decision times, waiting counts and recent requests are kept in this process, so the scenario runs in one Locust process.
Locust runs its users as greenlets of one thread. A method without I/O or a sleep is therefore not interrupted by another
user, and the state below does not need locks.
"""

from __future__ import annotations

import logging
import math
import random
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from enum import StrEnum
from ipaddress import IPv4Address
from typing import Any

import requests
from locust import HttpUser, between, tag, task
from locust.clients import ResponseContextManager
from locust.env import Environment
from locust.runners import MasterRunner, WorkerRunner

from ..config import _config
from ..helpers import _headers, _random_prompt, _record_expected, _safe_json

logger = logging.getLogger(__name__)

SUBMIT_PATHS: dict[str, str] = {"image": "/api/v2/generate/async", "text": "/api/v2/generate/text/async"}
STATUS_PATHS: dict[str, str] = {"image": "/api/v2/generate/status", "text": "/api/v2/generate/text/status"}
RESTRICTIONS_PATH: str = "/api/v2/operations/moderation/proxied_accounts"

BLOCKED_RC: str = "ProxiedAccountBlocked"
PROXIED_CONCURRENCY_RC: str = "TooManyProxiedPrompts"
SUBMIT_REFUSALS: frozenset[str] = frozenset(
    {
        BLOCKED_RC,
        PROXIED_CONCURRENCY_RC,
        "TooManyPrompts",
        "KudosUpfront",
        "NoEligibleWorker",
        "SharedKeyInsufficientKudos",
    },
)
"""The refusals expected for a submit. The invariant checks decide whether the first two were correct."""

FIRST_FORWARDED_ADDRESS: IPv4Address = IPv4Address("198.18.0.1")
"""The first end user's address. The range 198.18.0.0/15 is reserved for benchmarks."""
MAX_END_USERS: int = 100_000
ROTATING_USERS: int = 5
"""The number of end users that are flagged, blocked and cleared in turn. It is small so that each one changes often."""
ROTATING_USER_SHARE: float = 0.25
"""The share of single requests sent for the rotating group, so that changed restrictions are checked often."""
NEXT_LEVEL: dict[str, str] = {"none": "flagged", "flagged": "blocked", "blocked": "none"}
"""The level given to a rotating end user, by the current level."""

ORDINARY_SECOND_LIMIT: int = 2
"""The ordinary number of submits per second, for one address and for one API key."""
ORDINARY_SECOND_LIMIT_MESSAGE: str = "2 per 1 second"
"""The body's message when either of the two ordinary limits is exceeded."""
SERVICE_KEY_LIMIT_MESSAGE: str = "60 per 1 second"
"""The body's message when the higher limit of a service account's key is exceeded."""
LIMIT_WINDOW_SECONDS: float = 1.5
"""How long an earlier request can count toward the limit per second. It is the limit's window with a margin."""

FILL_PAUSE_SECONDS: float = 0.6
"""The pause between submits for one end user. It keeps one address below two submits per second."""
MAX_FILLED_LIMIT: int = 20
"""``fill_one_end_user`` is skipped above this limit per end user, because the task would take too long."""
CALL_TIMEOUT_SECONDS: float = 30.0
CALL_RETRY_SECONDS: float = 180.0
"""How long a setup or cleanup call is repeated while it gets a 429. Moderator writes are limited to 30 a minute."""


class RateLimitKind(StrEnum):
    """Lists the submit rate limits that can cause a 429 without a return code."""

    ADDRESS = "per-address limit"
    ORDINARY_KEY = "ordinary per-key limit"
    SERVICE_KEY = "service per-key limit"
    UNKNOWN = "other rate limit"


@dataclass
class EndUserLevel:
    """Holds the latest moderator decision about one end user."""

    level: str | None = "none"
    """The restriction level, or None when the result of a decision is not known."""
    decided_at: float = -math.inf
    """When the response to the latest decision arrived."""
    is_changing: bool = False
    """Whether a decision was sent and its response has not arrived."""
    revision: int = 0
    """The number of decisions sent."""


@dataclass
class WaitingCount:
    """Counts one end user's requests of one type that can be waiting on the target."""

    active: int = 0
    """The requests that were sent and are not known to be refused or cancelled."""
    begun: int = 0
    """The number of submits started since the start of the run."""


@dataclass(eq=False)
class SentRequest:
    """Holds what was known when a submit was sent, for the checks of its response."""

    index: int
    kind: str
    started_at: float
    level: str | None
    """The end user's settled level, or None when a recent decision may not apply yet."""
    level_revision: int
    waiting_before: int
    begun_before: int
    finished_at: float = math.inf


@dataclass
class ServiceScenario:
    """Holds the scenario's settings and the state shared by the users of this process."""

    host: str = ""
    service_api_key: str = ""
    proxy_passkey: str = ""
    moderator_api_key: str = ""
    service_user_id: int = 0
    end_users: int = 0
    blocked_users: int = 0
    flagged_users: int = 0
    proxied_limit: int | None = None
    """The service account's limit per end user during the run, or None when it is off."""
    limit_to_restore: int | None = None
    """The limit per end user to set again at the end of the run, with 0 for off. None when the run did not change it."""
    style: str = ""
    style_kind: str = "image"
    style_share: float = 0.0
    text_share: float = 0.0
    grace_seconds: float = 0.0
    warmup_ends_at: float = math.inf
    run_token: str = ""
    is_ready: bool = False
    next_rotation: int = 0
    levels: dict[int, EndUserLevel] = field(default_factory=lambda: defaultdict(EndUserLevel))
    waiting: dict[tuple[int, str], WaitingCount] = field(default_factory=lambda: defaultdict(WaitingCount))
    recent: dict[tuple[str, str], list[SentRequest]] = field(default_factory=lambda: defaultdict(list))
    """The latest submits for each address and request type."""
    outstanding: dict[str, tuple[int, str]] = field(default_factory=dict)
    """The end user and type of each accepted request that is not cancelled yet, by request ID."""

    @property
    def rotating_indexes(self) -> range:
        """Return the indexes of the end users whose restriction changes during the run."""
        first = self.blocked_users + self.flagged_users
        return range(first, min(first + ROTATING_USERS, self.end_users))

    def proxied_account(self, index: int) -> str:
        """Return the end user's ID. It contains the run's token, so a later run does not reuse it."""
        return f"locust-{self.run_token}-{index}"

    def forwarded_address(self, index: int) -> str:
        """Return the end user's address, or an empty string when addresses are not forwarded."""
        return str(FIRST_FORWARDED_ADDRESS + index) if self.proxy_passkey else ""

    def request_headers(self, index: int) -> dict[str, str]:
        """Return the request headers for the end user."""
        headers = _headers(self.service_api_key)
        if self.proxy_passkey:
            headers["Proxy-Authorization"] = self.proxy_passkey
            headers["Proxied-For"] = self.forwarded_address(index)
        return headers

    def settled_level(self, index: int) -> str | None:
        """Return the end user's level, or None within the grace period and while a decision is in progress."""
        state = self.levels[index]
        if state.is_changing or time.monotonic() - state.decided_at < self.grace_seconds:
            return None
        return state.level

    def begin_submit(self, index: int, kind: str) -> SentRequest:
        """Record that a submit starts now and count it as waiting."""
        now = time.monotonic()
        count = self.waiting[(index, kind)]
        sent = SentRequest(
            index=index,
            kind=kind,
            started_at=now,
            level=self.settled_level(index),
            level_revision=self.levels[index].revision,
            waiting_before=count.active,
            begun_before=count.begun,
        )
        count.active += 1
        count.begun += 1
        address_key = (self.forwarded_address(index), kind)
        same_address = [*self.recent[address_key], sent]
        # Submits in an unfinished submit's window are kept for its rate limit check.
        oldest_start = min(other.started_at for other in same_address if other.finished_at == math.inf)
        self.recent[address_key] = [other for other in same_address if other.finished_at >= oldest_start - LIMIT_WINDOW_SECONDS]
        return sent

    def release(self, index: int, kind: str) -> None:
        """Record that one of the end user's requests is not waiting any more."""
        self.waiting[(index, kind)].active -= 1

    def most_waiting_during(self, sent: SentRequest) -> int:
        """Return an upper bound on the end user's other waiting requests during the submit.

        Every request that was active when the submit started, or was started before its response arrived, is counted.
        The number is therefore never below the count on the target.
        """
        started_later = self.waiting[(sent.index, sent.kind)].begun - sent.begun_before - 1
        return sent.waiting_before + started_later

    def others_on_address(self, sent: SentRequest) -> int:
        """Return how many other submits can share the submit's one-second window for its address and route."""
        since = sent.started_at - LIMIT_WINDOW_SECONDS
        address_key = (self.forwarded_address(sent.index), sent.kind)
        return sum(1 for other in self.recent[address_key] if other is not sent and other.finished_at >= since)

    def classify_rate_limit(self, sent: SentRequest, message: str) -> RateLimitKind:
        """Return the limit that caused a 429 without a return code.

        The limits of two submits per second for an address and for a key have the same message and headers. An address
        can only reach its limit after two other submits in the same second, so the key's limit is the cause when there
        were fewer. With two or more, the address limit is assumed, and a refusal by the key's limit can be missed.
        """
        if message == SERVICE_KEY_LIMIT_MESSAGE:
            return RateLimitKind.SERVICE_KEY
        if message == ORDINARY_SECOND_LIMIT_MESSAGE and self.others_on_address(sent) < ORDINARY_SECOND_LIMIT:
            return RateLimitKind.ORDINARY_KEY
        if " per " in message:
            return RateLimitKind.ADDRESS
        return RateLimitKind.UNKNOWN


scenario = ServiceScenario()
"""The scenario of the current run. ``configure_service_accounts`` replaces it at test start."""


def _call(method: str, path: str, api_key: str, **kwargs: Any) -> requests.Response:
    """Send a setup or cleanup call outside the statistics, and repeat it while it gets a 429.

    Returns:
        The response, which can be an error.
    """
    give_up_at = time.monotonic() + CALL_RETRY_SECONDS
    while True:
        resp = requests.request(method, f"{scenario.host}{path}", headers=_headers(api_key), timeout=CALL_TIMEOUT_SECONDS, **kwargs)
        if resp.status_code != 429 or time.monotonic() >= give_up_at:
            return resp
        retry_after = resp.headers.get("Retry-After", "")
        time.sleep(min(int(retry_after), 60) + 1 if retry_after.isdigit() else 5)


def _call_or_raise(method: str, path: str, api_key: str, **kwargs: Any) -> dict[str, Any]:
    """Send a call with ``_call`` and return its JSON body.

    Raises:
        RuntimeError: The response is an error.
    """
    resp = _call(method, path, api_key, **kwargs)
    if not resp.ok:
        raise RuntimeError(f"{method} {path} failed: {resp.status_code} {resp.text[:200]}")
    body: dict[str, Any] = resp.json()
    return body


def _restriction_body(index: int, level: str) -> dict[str, Any]:
    return {
        "service_user_id": scenario.service_user_id,
        "proxied_account": scenario.proxied_account(index),
        "level": level,
        "reason": f"locust service account scenario {scenario.run_token}",
    }


def _begin_decision(index: int) -> None:
    state = scenario.levels[index]
    state.is_changing = True
    state.revision += 1


def _finish_decision(index: int, level: str | None) -> None:
    state = scenario.levels[index]
    state.level = level
    state.decided_at = time.monotonic()
    state.is_changing = False


def _restrict_outside_statistics(index: int, level: str) -> None:
    """Record a decision during setup or cleanup.

    Raises:
        RuntimeError: The target did not accept the decision.
    """
    _begin_decision(index)
    _call_or_raise("PUT", RESTRICTIONS_PATH, scenario.moderator_api_key, json=_restriction_body(index, level))
    _finish_decision(index, level)


def _read_options(environment: Environment) -> None:
    """Replace the state of an earlier run with the settings from the command line.

    Raises:
        RuntimeError: A required key is missing or the end users cannot be split as requested.
    """
    global scenario
    options = environment.parsed_options
    scenario = ServiceScenario(
        host=(environment.host or "").rstrip("/"),
        service_api_key=options.service_account_api_key,
        proxy_passkey=options.service_proxy_passkey,
        moderator_api_key=options.service_moderator_api_key,
        end_users=options.service_end_users,
        blocked_users=round(options.service_end_users * options.service_blocked_share),
        flagged_users=round(options.service_end_users * options.service_flagged_share),
        style=options.service_style,
        style_kind=options.service_style_kind,
        style_share=options.service_style_share if options.service_style else 0.0,
        text_share=options.service_text_share,
        grace_seconds=options.service_grace_seconds,
        run_token=uuid.uuid4().hex[:8],
    )
    if not scenario.service_api_key or not scenario.moderator_api_key:
        raise RuntimeError("--service-account-api-key and --service-moderator-api-key are required.")
    if min(options.service_blocked_share, options.service_flagged_share) < 0 or not scenario.rotating_indexes:
        raise RuntimeError("The blocked and flagged shares must leave at least one end user without a fixed restriction.")
    if scenario.end_users > MAX_END_USERS:
        raise RuntimeError(f"--service-end-users can be at most {MAX_END_USERS}.")


def _set_up_target(proxied_concurrency: int) -> None:
    """Check the accounts, set the limit per end user and restrict the configured shares of end users.

    Raises:
        RuntimeError: The accounts are not usable for the scenario or a call failed.
    """
    service_user = _call_or_raise("GET", "/api/v2/find_user", scenario.service_api_key)
    scenario.service_user_id = int(service_user["id"])
    user_path = f"/api/v2/users/{scenario.service_user_id}"
    details = _call_or_raise("GET", user_path, scenario.moderator_api_key)
    if not details.get("service"):
        raise RuntimeError(f"Account {scenario.service_user_id} does not have the service role.")
    # The target ignores an unknown passkey and does not report an error. The run would then use the load host's address.
    if scenario.proxy_passkey and details.get("proxy_passkey") != scenario.proxy_passkey:
        raise RuntimeError("--service-proxy-passkey is not the service account's passkey, or the moderator key cannot read it.")
    scenario.proxied_limit = details.get("proxied_concurrency")
    if proxied_concurrency > 0:
        scenario.limit_to_restore = scenario.proxied_limit or 0
        _call_or_raise("PUT", user_path, scenario.moderator_api_key, json={"proxied_concurrency": proxied_concurrency})
        scenario.proxied_limit = proxied_concurrency
    for index in range(scenario.blocked_users):
        _restrict_outside_statistics(index, "blocked")
    for index in range(scenario.blocked_users, scenario.blocked_users + scenario.flagged_users):
        _restrict_outside_statistics(index, "flagged")


def configure_service_accounts(environment: Environment) -> None:
    """Prepare the target for the run.

    Raises:
        RuntimeError: The run is distributed, an option is not usable, or a setup call failed.
    """
    if isinstance(environment.runner, MasterRunner | WorkerRunner):
        raise RuntimeError("The service account scenario keeps its state in one process. Run it without --master, --worker or --processes.")
    _read_options(environment)
    options = environment.parsed_options
    _set_up_target(options.service_proxied_concurrency)
    scenario.warmup_ends_at = time.monotonic() + options.service_warmup_seconds
    scenario.is_ready = True
    logger.info(
        "Service account scenario %s: account %d, %d end users (%d blocked, %d flagged), limit per end user %s",
        scenario.run_token,
        scenario.service_user_id,
        scenario.end_users,
        scenario.blocked_users,
        scenario.flagged_users,
        scenario.proxied_limit,
    )


def _cancel_outside_statistics(request_id: str, kind: str) -> None:
    """Cancel a request during cleanup.

    Raises:
        RuntimeError: The target did not cancel the request.
    """
    resp = _call("DELETE", f"{STATUS_PATHS[kind]}/{request_id}", scenario.service_api_key)
    if not resp.ok and resp.status_code != 404:
        raise RuntimeError(f"Cancelling {request_id} failed: {resp.status_code} {resp.text[:200]}")


def clean_up_service_accounts() -> list[str]:
    """Cancel the run's requests, clear its restrictions and restore the limit per end user.

    Returns:
        What could not be cleaned up, one line for each item.
    """
    scenario.is_ready = False
    problems: list[str] = []
    for request_id, (_index, kind) in list(scenario.outstanding.items()):
        try:
            _cancel_outside_statistics(request_id, kind)
            scenario.outstanding.pop(request_id, None)
        except (requests.RequestException, RuntimeError) as error:
            problems.append(f"{kind} request {request_id} is not cancelled: {error}")
    for index, state in list(scenario.levels.items()):
        # An interrupted or failed decision may have been recorded. The level is then unknown or marked as changing.
        if state.level == "none" and not state.is_changing:
            continue
        try:
            _restrict_outside_statistics(index, "none")
        except (requests.RequestException, RuntimeError) as error:
            problems.append(f"{scenario.proxied_account(index)} is still restricted: {error}")
    if scenario.limit_to_restore is not None:
        try:
            _call_or_raise(
                "PUT",
                f"/api/v2/users/{scenario.service_user_id}",
                scenario.moderator_api_key,
                json={"proxied_concurrency": scenario.limit_to_restore},
            )
            scenario.limit_to_restore = None
        except (requests.RequestException, RuntimeError) as error:
            problems.append(f"proxied_concurrency was not restored to {scenario.limit_to_restore}: {error}")
    return problems


def _fire_check(environment: Environment, name: str, problem: str | None) -> None:
    """Record one invariant check as a request, and as a failure when a problem is given."""
    environment.events.request.fire(
        request_type="CHECK",
        name=f"[invariant] {name}",
        response_time=0,
        response_length=0,
        exception=AssertionError(problem) if problem else None,
        context={},
    )


def _accept_refusal(environment: Environment, resp: ResponseContextManager, name: str, reason: str) -> None:
    """Count a refusal as success and record it under a separate name with the reason."""
    resp.success()
    _record_expected(
        environment,
        resp.request_meta.get("method", "POST"),
        f"{name} [{reason}]",
        resp.elapsed.total_seconds() * 1000,
        len(resp.content or b""),
    )


def _fail(resp: ResponseContextManager) -> None:
    resp.failure(f"Status {resp.status_code}: {(resp.text or '')[:200]}")


def _check_server_error(environment: Environment, resp: ResponseContextManager, name: str) -> None:
    _fire_check(environment, "no server error", f"{name} got {resp.status_code}" if resp.status_code >= 500 else None)


def _check_restriction(environment: Environment, sent: SentRequest, resp: ResponseContextManager, rc: str | None) -> None:
    """Check the response against the end user's restriction level.

    A submit is not checked when a decision was made shortly before it or while it was in progress.
    """
    if sent.level is None or scenario.levels[sent.index].revision != sent.level_revision:
        return
    is_refused_as_blocked = resp.status_code == 403 and rc == BLOCKED_RC
    if sent.level == "blocked":
        problem = None if is_refused_as_blocked else f"a blocked end user got {resp.status_code} {rc}"
        _fire_check(environment, "blocked end user is refused", problem)
        return
    problem = f"an end user at level {sent.level} was refused as blocked" if is_refused_as_blocked else None
    _fire_check(environment, "unblocked end user is not refused as blocked", problem)


def _check_proxied_concurrency_refusal(environment: Environment, sent: SentRequest) -> None:
    """Check that the end user's waiting requests may have reached the limit when a submit is refused for it."""
    most_waiting = scenario.most_waiting_during(sent)
    limit = scenario.proxied_limit
    problem = None
    if limit is None:
        problem = "an end user was refused while the limit per end user is off"
    elif most_waiting < limit:
        problem = f"an end user with at most {most_waiting} waiting requests was refused at a limit of {limit}"
    _fire_check(environment, "proxied concurrency refusal", problem)


def _handle_rate_limit(environment: Environment, sent: SentRequest, resp: ResponseContextManager, name: str, message: str) -> None:
    """Record a 429 from the rate limiter, and check that the service's key did not get the ordinary limit per key."""
    kind = scenario.classify_rate_limit(sent, message)
    if kind is not RateLimitKind.ORDINARY_KEY or not scenario.proxy_passkey:
        _accept_refusal(environment, resp, name, kind)
    elif sent.started_at < scenario.warmup_ends_at:
        _accept_refusal(environment, resp, name, f"{kind} in warm-up")
    else:
        _accept_refusal(environment, resp, name, kind)
        _fire_check(environment, "service key rate limit", "the service's key got the ordinary limit after the warm-up")


class ServiceRequester(HttpUser):
    """Submit requests for simulated end users with the service account's key and cancel each one a moment later."""

    weight = 9
    fixed_count = 0
    wait_time = between(0.5, 2)

    @staticmethod
    def _payload(index: int, kind: str, *, with_style: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {"prompt": _random_prompt(), "proxied_account": scenario.proxied_account(index)}
        if with_style:
            return {**payload, "style": scenario.style}
        if kind == "text":
            return {**payload, "params": {"max_length": 16, "max_context_length": 1024, "n": 1}, "models": []}
        return {
            **payload,
            "params": {"width": 512, "height": 512, "steps": 1, "n": 1},
            "models": _config.get("models", []),
            "r2": True,
        }

    def _submit(self, index: int, kind: str, *, with_style: bool = False) -> tuple[str | None, str | None]:
        """Submit one request for the end user and check the response against the invariants.

        Returns:
            The ID of the accepted request, and the return code of a refusal. Either can be None.
        """
        name = f"{SUBMIT_PATHS[kind]} [service{'-style' if with_style else ''}]"
        payload = self._payload(index, kind, with_style=with_style)
        sent = scenario.begin_submit(index, kind)
        with self.client.post(
            SUBMIT_PATHS[kind], json=payload, headers=scenario.request_headers(index), catch_response=True, name=name
        ) as resp:
            sent.finished_at = time.monotonic()
            _check_server_error(self.environment, resp, name)
            if resp.status_code == 0 or resp.status_code >= 500:
                # The request may have been stored, so it stays in the end user's waiting count.
                _fail(resp)
                return None, None
            body = _safe_json(resp) or {}
            request_id, rc = body.get("id"), body.get("rc")
            if resp.ok and request_id:
                scenario.outstanding[request_id] = (index, kind)
            else:
                scenario.release(index, kind)
            if resp.status_code == 429 and rc is None:
                _handle_rate_limit(self.environment, sent, resp, name, str(body.get("message", "")))
                return None, None
            _check_restriction(self.environment, sent, resp, rc)
            if rc == PROXIED_CONCURRENCY_RC:
                _check_proxied_concurrency_refusal(self.environment, sent)
            if resp.ok and request_id:
                resp.success()
                if scenario.proxy_passkey and sent.started_at >= scenario.warmup_ends_at:
                    _fire_check(self.environment, "service key rate limit", None)
            elif rc in SUBMIT_REFUSALS:
                _accept_refusal(self.environment, resp, name, str(rc))
            else:
                _fail(resp)
            return request_id, rc

    def _cancel(self, request_id: str) -> bool:
        """Cancel an accepted request.

        Returns:
            True when the request was still waiting for a worker at its cancellation.
        """
        index, kind = scenario.outstanding[request_id]
        name = f"{STATUS_PATHS[kind]}/[id] [service-cancel]"
        with self.client.delete(
            f"{STATUS_PATHS[kind]}/{request_id}", headers=scenario.request_headers(index), catch_response=True, name=name
        ) as resp:
            _check_server_error(self.environment, resp, name)
            body = _safe_json(resp) or {}
            if resp.ok:
                resp.success()
            elif resp.status_code == 404 and body.get("rc") == "RequestNotFound":
                _accept_refusal(self.environment, resp, name, "RequestNotFound")
            else:
                # The request can still be waiting. It stays in the waiting count and is cancelled again after the run.
                _fail(resp)
                return False
        del scenario.outstanding[request_id]
        scenario.release(index, kind)
        return bool(body.get("waiting")) and not body.get("restarted")

    @tag("service_accounts")
    @task(5)
    def submit_for_end_user(self) -> None:
        if not scenario.is_ready:
            return
        if random.random() < ROTATING_USER_SHARE:
            index = random.choice(scenario.rotating_indexes)
        else:
            index = random.randrange(scenario.end_users)
        with_style = random.random() < scenario.style_share
        kind = scenario.style_kind if with_style else "text" if random.random() < scenario.text_share else "image"
        request_id, _rc = self._submit(index, kind, with_style=with_style)
        if request_id is not None:
            time.sleep(random.uniform(0.5, 3.0))
            self._cancel(request_id)

    @tag("service_accounts")
    @task(1)
    def fill_one_end_user(self) -> None:
        """Submit one more request than the limit per end user allows, and check that the limit was not exceeded.

        The submits are sent one after another, so the target counts each accepted request before it checks the next one.
        The accepted requests are cancelled after the last submit. A request that is still waiting at its cancellation
        was also waiting during the last submit.
        """
        limit = scenario.proxied_limit
        if not scenario.is_ready or limit is None or limit > MAX_FILLED_LIMIT:
            return
        index = random.randrange(scenario.blocked_users, scenario.end_users)
        kind = "text" if random.random() < scenario.text_share else "image"
        accepted: list[str] = []
        was_refused = False
        for _attempt in range(limit + 1):
            request_id, rc = self._submit(index, kind)
            if request_id is not None:
                accepted.append(request_id)
            was_refused = was_refused or rc == PROXIED_CONCURRENCY_RC
            time.sleep(FILL_PAUSE_SECONDS)
        still_waiting = sum([self._cancel(request_id) for request_id in accepted])
        if still_waiting > limit:
            _fire_check(self.environment, "proxied concurrency limit", f"{still_waiting} waiting requests, limit {limit}")
        elif was_refused:
            _fire_check(self.environment, "proxied concurrency limit", None)


class ServiceModerator(HttpUser):
    """Change the restrictions of the rotating end users and read the listing."""

    weight = 1
    fixed_count = 0
    wait_time = between(2, 4)

    def _handle_moderator_response(self, resp: ResponseContextManager, name: str) -> None:
        _check_server_error(self.environment, resp, name)
        if resp.ok:
            resp.success()
        elif resp.status_code == 429:
            _accept_refusal(self.environment, resp, name, "moderator rate limit")
        else:
            _fail(resp)

    @tag("service_accounts", "moderation")
    @task(3)
    def change_restriction(self) -> None:
        if not scenario.is_ready:
            return
        rotating = scenario.rotating_indexes
        index = rotating[scenario.next_rotation % len(rotating)]
        scenario.next_rotation += 1
        state = scenario.levels[index]
        if state.is_changing:
            return
        previous_level = state.level
        level = NEXT_LEVEL[previous_level or "blocked"]
        name = f"{RESTRICTIONS_PATH} [{level}]"
        _begin_decision(index)
        with self.client.put(
            RESTRICTIONS_PATH,
            json=_restriction_body(index, level),
            headers=_headers(scenario.moderator_api_key),
            catch_response=True,
            name=name,
        ) as resp:
            if resp.ok:
                _finish_decision(index, level)
            elif 400 <= resp.status_code < 500:
                _finish_decision(index, previous_level)
            else:
                # The decision may have been recorded before the error.
                _finish_decision(index, None)
            self._handle_moderator_response(resp, name)

    def _read_listing(self, name_suffix: str, **params: str) -> None:
        name = f"{RESTRICTIONS_PATH} [{name_suffix}]"
        with self.client.get(
            RESTRICTIONS_PATH,
            params={"service_user_id": scenario.service_user_id, "limit": 100, **params},
            headers=_headers(scenario.moderator_api_key),
            catch_response=True,
            name=name,
        ) as resp:
            self._handle_moderator_response(resp, name)

    @tag("service_accounts", "moderation")
    @task(1)
    def read_current_restrictions(self) -> None:
        if scenario.is_ready:
            self._read_listing("current")

    @tag("service_accounts", "moderation")
    @task(1)
    def read_restriction_history(self) -> None:
        if scenario.is_ready:
            self._read_listing("history", history="true")
