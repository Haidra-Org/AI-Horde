# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Endpoint characterization for request-activation kudos effects.

Submitting an image request charges the requester an up-front horde tax at
activation and seeds the request's queue priority from the requester's current
balance. The anonymous user is charged the same tax as a registered user, and a
request applying someone else's style pays a surcharge on top of it. When
a request needs kudos up front and the requester cannot cover the estimated
cost, activation is refused and nothing is charged.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from flask import Flask
from flask.testing import FlaskClient

from tests.fixture_types import MakeApiUser

AGENT: str = "aihorde_ci_client:1.0:(test)ci"
ANON_API_KEY: str = "0000000000"

SMALL_REQUEST: dict[str, object] = {
    "prompt": "a horde of small test robots",
    "nsfw": False,
    "params": {"width": 512, "height": 512, "steps": 8, "cfg_scale": 1.5, "sampler_name": "k_euler_a"},
    "models": ["stable_diffusion"],
    "allow_downgrade": False,
}

# A request whose step count exceeds the free-tier ceiling always needs kudos
# up front, so the upfront gate turns purely on whether the requester can cover it.
GATED_REQUEST: dict[str, object] = {
    "prompt": "a horde of demanding test robots",
    "nsfw": False,
    "params": {"width": 512, "height": 512, "steps": 50, "cfg_scale": 1.5, "sampler_name": "k_euler_a"},
    "models": ["stable_diffusion"],
    "allow_downgrade": False,
}

# A style owned by someone other than the requester. The surcharge applies only when
# the applied style belongs to another user.
BORROWED_STYLE: dict[str, object] = {
    "name": "activation tax test style",
    "info": "a style owned by another user",
    "public": True,
    "prompt": "{p}, as a test###{np}",
    "nsfw": False,
    "params": {"width": 512, "height": 512, "steps": 8, "cfg_scale": 1.5, "sampler_name": "k_euler_a"},
    "models": ["stable_diffusion"],
}

# The up-front horde tax charged at activation for a minimal single-image request.
BASE_ACTIVATION_TAX: int = 1

# Applying another user's style costs the requester this much on top of the base tax.
STYLE_SURCHARGE: int = 2


@pytest.fixture(autouse=True)
def _no_rate_limit() -> Iterator[None]:
    """Disable the rate limiter for the duration of a test."""
    from horde.limiter import limiter

    previous = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = previous


def _headers(api_key: str) -> dict[str, str]:
    """Return request headers carrying the given API key and the test client agent."""
    return {"apikey": api_key, "Client-Agent": AGENT}


class TestActivationDebit:
    """Submitting a request charges an up-front horde tax against the requester's balance."""

    def test_registered_request_debits_the_requester(
        self, client: FlaskClient, app: Flask, api_key: str, settle_kudos: Callable[[], int]
    ) -> None:
        """A registered requester's balance drops by the activation tax when a request is submitted."""
        from horde.database import functions as database

        # The bootstrap balance is seeded through the ledger; fold it so the
        # observed starting balance is the materialized value.
        settle_kudos()
        with app.app_context():
            uid = database.find_user_by_api_key(api_key).id
            before = database.find_user_by_id(uid).kudos

        resp = client.post("/api/v2/generate/async", json=SMALL_REQUEST, headers=_headers(api_key))
        assert resp.status_code == 202, resp.get_data(as_text=True)

        settle_kudos()
        with app.app_context():
            after = database.find_user_by_id(uid).kudos
        assert after == before - BASE_ACTIVATION_TAX

    def test_anonymous_request_debits_the_anonymous_user(self, client: FlaskClient, app: Flask, settle_kudos: Callable[[], int]) -> None:
        """The anonymous user is charged the same activation tax as a registered requester."""
        from horde.database import functions as database
        from horde.flask import db

        with app.app_context():
            anon = database.find_user_by_id(0)
            # Pin the anonymous balance clear of its floor so the debit is observable.
            anon.kudos = 100
            db.session.commit()

        resp = client.post("/api/v2/generate/async", json=SMALL_REQUEST, headers=_headers(ANON_API_KEY))
        assert resp.status_code == 202, resp.get_data(as_text=True)

        settle_kudos()
        with app.app_context():
            after = database.find_user_by_id(0).kudos
        assert after == 100 - BASE_ACTIVATION_TAX

    def test_styled_request_debits_the_style_surcharge_as_well(
        self,
        client: FlaskClient,
        app: Flask,
        api_key: str,
        make_api_user: MakeApiUser,
        settle_kudos: Callable[[], int],
    ) -> None:
        """A request applying another user's style is charged the surcharge on top of the base tax."""
        from horde.database import functions as database

        style_owner = make_api_user(trusted=True)
        style_resp = client.post("/api/v2/styles/image", json=BORROWED_STYLE, headers=_headers(style_owner.api_key))
        assert style_resp.status_code == 200, style_resp.get_data(as_text=True)
        style_id = style_resp.get_json()["id"]

        settle_kudos()
        with app.app_context():
            uid = database.find_user_by_api_key(api_key).id
            before = database.find_user_by_id(uid).kudos

        styled_request = dict(SMALL_REQUEST, style=style_id)
        resp = client.post("/api/v2/generate/async", json=styled_request, headers=_headers(api_key))
        assert resp.status_code == 202, resp.get_data(as_text=True)

        settle_kudos()
        with app.app_context():
            after = database.find_user_by_id(uid).kudos
        assert after == before - (BASE_ACTIVATION_TAX + STYLE_SURCHARGE)


class TestPrioritySeeding:
    """A request's queue priority is derived from the requester's balance at activation."""

    def test_priority_is_seeded_from_the_requester_balance(
        self,
        client: FlaskClient,
        app: Flask,
        api_key: str,
    ) -> None:
        """A request's queue priority is seeded from the requester's balance before the tax is deducted."""
        from horde.database import functions as database

        with app.app_context():
            balance = database.find_user_by_api_key(api_key).kudos

        resp = client.post("/api/v2/generate/async", json=SMALL_REQUEST, headers=_headers(api_key))
        assert resp.status_code == 202, resp.get_data(as_text=True)
        wp_id = resp.get_json()["id"]

        with app.app_context():
            wp = database.get_wp_by_id(wp_id)
            # The queue priority is seeded from the balance held at activation time
            # (before the horde tax is deducted).
            assert wp.extra_priority == balance


class TestUpfrontGate:
    """A request needing up-front kudos is admitted only when the requester can cover the estimated cost."""

    def test_insufficient_balance_is_refused_and_charges_nothing(
        self,
        client: FlaskClient,
        app: Flask,
        make_api_user: MakeApiUser,
    ) -> None:
        """A request needing up-front kudos is refused and charges nothing when the requester cannot cover it."""
        from horde.database import functions as database

        requester = make_api_user(kudos=0)

        resp = client.post("/api/v2/generate/async", json=GATED_REQUEST, headers=_headers(requester.api_key))
        assert resp.status_code == 403
        assert resp.get_json()["rc"] == "KudosUpfront"

        with app.app_context():
            # The refusal charges nothing.
            assert database.find_user_by_id(requester.id).kudos == 0

    def test_sufficient_balance_is_accepted(
        self,
        client: FlaskClient,
        app: Flask,
        make_api_user: MakeApiUser,
        settle_kudos: Callable[[], int],
    ) -> None:
        """A request needing up-front kudos is accepted when the requester can cover the estimated cost."""
        requester = make_api_user(kudos=100000)
        # The seeded balance reaches the upfront gate only once folded.
        settle_kudos()
        resp = client.post("/api/v2/generate/async", json=GATED_REQUEST, headers=_headers(requester.api_key))
        assert resp.status_code == 202, resp.get_data(as_text=True)

    def test_a_cancel_releases_the_upfront_hold(
        self,
        client: FlaskClient,
        app: Flask,
        make_api_user: MakeApiUser,
        settle_kudos: Callable[[], int],
    ) -> None:
        """Cancelling a request that held kudos upfront releases the hold, so the requester's available kudos do not
        stay reduced until the request expires."""
        from horde.classes.base.kudos import KudosReservation
        from horde.classes.base.waiting_prompt import upfront_hold_id
        from horde.flask import db

        requester = make_api_user(kudos=100000)
        settle_kudos()
        resp = client.post("/api/v2/generate/async", json=GATED_REQUEST, headers=_headers(requester.api_key))
        assert resp.status_code == 202, resp.get_data(as_text=True)
        request_id = resp.get_json()["id"]

        cancel = client.delete(f"/api/v2/generate/status/{request_id}", headers=_headers(requester.api_key))

        assert cancel.status_code == 200, cancel.get_data(as_text=True)
        with app.app_context():
            reservation = db.session.query(KudosReservation).filter_by(business_id=upfront_hold_id(request_id)).one()
            assert reservation.released_at is not None
            assert reservation.remaining_amount == 0


KNOWN_TEXT_MODEL: str = "elinas/chronos-70b-v2"
"""A text model listed in the model reference."""

UNKNOWN_TEXT_MODEL: str = "pricing-test/unlisted-model"
"""A text model missing from the model reference."""

VALIDATED_TEXT_AGENT: str = "KoboldCppEmbedWorker:1.0:https://example.invalid"
"""A bridge agent listed in the validated LLM backends, so the charge is not cut to 30%."""


class TestTextChargeWithinHold:
    """A text request that holds kudos upfront is never charged more than the hold."""

    @pytest.mark.parametrize(
        ("model", "max_length", "max_context_length", "n"),
        [
            pytest.param(KNOWN_TEXT_MODEL, 8192, 16384, 1, id="known-model-long-context"),
            pytest.param(UNKNOWN_TEXT_MODEL, 700, 2048, 1, id="unknown-model-700"),
            pytest.param(UNKNOWN_TEXT_MODEL, 800, 2048, 1, id="unknown-model-800"),
            pytest.param(KNOWN_TEXT_MODEL, 2048, 4096, 2, id="known-model-two-generations"),
        ],
    )
    def test_full_length_generations_on_a_long_prompt_are_charged_within_the_hold(
        self,
        client: FlaskClient,
        app: Flask,
        make_api_user: MakeApiUser,
        settle_kudos: Callable[[], int],
        monkeypatch: pytest.MonkeyPatch,
        model: str,
        max_length: int,
        max_context_length: int,
        n: int,
    ) -> None:
        """Generations filling ``max_length`` on a prompt of at least ``max_length`` tokens are the costliest outcome
        of a request, so their charge must fit in the hold. The hold is the quote returned by a dry run of the same
        request."""
        from horde.classes.base.kudos import KudosReservation
        from horde.classes.base.waiting_prompt import upfront_hold_id
        from horde.classes.kobold.waiting_prompt import TextWaitingPrompt
        from horde.config import Config
        from horde.flask import db
        from horde.model_reference import model_reference

        assert model_reference.is_known_text_model(model) == (model == KNOWN_TEXT_MODEL)
        # A zero output allowance makes every request hold its kudos upfront, whatever the queue.
        monkeypatch.setattr(Config, "text_free_output_ceiling", 0)
        monkeypatch.setattr(Config, "text_free_output_floor", 0)
        requester = make_api_user(kudos=1_000_000)
        # With a trusted owner, the unknown-model charge uses the trusted path and the speed check is skipped.
        worker_owner = make_api_user(trusted=True)
        settle_kudos()
        # The charge counts one token per 4 characters.
        full_length_text = "x" * (max_length * 4)

        request_body = {
            "prompt": full_length_text,
            "models": [model],
            "allow_downgrade": False,
            "params": {"max_length": max_length, "max_context_length": max_context_length, "n": n},
        }
        dry_run = client.post(
            "/api/v2/generate/text/async",
            json={**request_body, "dry_run": True},
            headers=_headers(requester.api_key),
        )
        assert dry_run.status_code == 200, dry_run.get_data(as_text=True)
        resp = client.post("/api/v2/generate/text/async", json=request_body, headers=_headers(requester.api_key))
        assert resp.status_code == 202, resp.get_data(as_text=True)
        assert resp.get_json()["kudos"] == dry_run.get_json()["kudos"]
        request_id = resp.get_json()["id"]
        for _generation in range(n):
            pop = client.post(
                "/api/v2/generate/text/pop",
                json={
                    "name": f"pricing test worker {worker_owner.username}",
                    "models": [model],
                    "bridge_agent": VALIDATED_TEXT_AGENT,
                    "amount": 1,
                    "max_length": max_length,
                    "max_context_length": max_context_length,
                },
                headers=_headers(worker_owner.api_key),
            )
            assert pop.status_code == 200, pop.get_data(as_text=True)
            job_id = pop.get_json()["id"]
            assert job_id is not None, pop.get_json()
            submit = client.post(
                "/api/v2/generate/text/submit",
                json={"id": job_id, "generation": full_length_text, "state": "ok", "seed": 0},
                headers=_headers(worker_owner.api_key),
            )
            assert submit.status_code == 200, submit.get_data(as_text=True)

        with app.app_context():
            request = db.session.get(TextWaitingPrompt, request_id)
            hold = db.session.query(KudosReservation).filter_by(business_id=upfront_hold_id(request_id)).one()
            # A dry run returns its quote rounded to whole kudos.
            assert round(hold.original_amount) == dry_run.get_json()["kudos"]
            assert request.consumed_kudos <= hold.original_amount
