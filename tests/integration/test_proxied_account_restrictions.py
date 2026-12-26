# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Exercise the restrictions that moderators set on single users of a service."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from horde.classes.base.proxied_account import ProxiedAccountRestriction, RestrictionLevel
from horde.classes.base.user import UserProblemJobs
from horde.database import proxied_accounts
from horde.database.prompt_moderation import apply_evidence_retention
from horde.end_user import blocked_refusals_key
from tests.fixture_types import ApiUser, MakeApiUser
from tests.integration.test_prompt_moderation import EVENTS_URL, TEST_IP_SUBJECT_SECRET, _patch_checker, _policy, _record_aged, _stored
from tests.integration.test_request_parameters import IMAGE_REQUEST, TEXT_REQUEST
from tests.integration.test_service_accounts import SUBMIT_PATH, TEXT_SUBMIT_PATH, _headers

if TYPE_CHECKING:
    from flask import Flask
    from flask.testing import FlaskClient

FLAGGED = RestrictionLevel.FLAGGED
BLOCKED = RestrictionLevel.BLOCKED
NONE = RestrictionLevel.NONE

Restrict = Callable[..., int]
"""Record a decision about a user of a service and return its ID."""


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the deployment a private secret and empty countermeasure stores. A pseudonym is not stored without a secret."""
    import fakeredis

    from horde import countermeasures
    from horde.apis.v2 import base
    from horde.limiter import limiter

    monkeypatch.setattr(countermeasures, "IP_SUBJECT_KEY_SECRET", TEST_IP_SUBJECT_SECRET)
    monkeypatch.setattr(countermeasures, "ip_s_r", fakeredis.FakeStrictRedis())
    monkeypatch.setattr(countermeasures, "ip_t_r", fakeredis.FakeStrictRedis())
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(base, "upload_prompt", lambda *_: None)


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Record structured events in place of emitting them."""
    recorded: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(proxied_accounts, "emit_log_event", lambda name, attributes: recorded.append((name, dict(attributes))))
    return recorded


@pytest.fixture
def restrict(app: Flask) -> Restrict:
    def _restrict(service_user_id: int, user: str, level: RestrictionLevel = FLAGGED) -> int:
        with app.app_context():
            return proxied_accounts.restrict_proxied_account(
                service_user_id=service_user_id,
                proxied_account=user,
                level=level,
                reason="repeated rejections",
                moderator_id=1,
            ).id

    return _restrict


def _history(app: Flask, service_user_id: int, user: str) -> list[tuple[str, str | None]]:
    """Return the level and the stored ID of each decision about the user, newest first."""
    with app.app_context():
        decisions = proxied_accounts.list_restrictions(limit=10, service_user_id=service_user_id, proxied_account=user, history=True)
        return [(decision.level, decision.proxied_account) for decision in decisions]


class TestDecisions:
    def test_the_newest_decision_applies_and_the_earlier_ones_are_kept(
        self, app: Flask, service_account: ApiUser, restrict: Restrict
    ) -> None:
        def current() -> list[str]:
            with app.app_context():
                return [decision.level for decision in proxied_accounts.list_restrictions(limit=10, service_user_id=service_account.id)]

        for level, expected in ((FLAGGED, ["flagged"]), (BLOCKED, ["blocked"]), (NONE, []), (FLAGGED, ["flagged"])):
            restrict(service_account.id, "ana", level)
            assert current() == expected

        assert _history(app, service_account.id, "ana") == [("flagged", "ana"), ("none", "ana"), ("blocked", "ana"), ("flagged", "ana")]

    def test_each_decision_is_emitted_with_the_users_id_and_the_reason(
        self, service_account: ApiUser, restrict: Restrict, events: list[tuple[str, dict[str, Any]]]
    ) -> None:
        for level in (FLAGGED, NONE):
            restrict(service_account.id, "ana", level)

        emitted = [
            (name, attributes["restriction_level"], attributes["proxied_account"], attributes["reason"]) for name, attributes in events
        ]
        assert emitted == [
            (proxied_accounts.RESTRICTION_EVENT, "flagged", "ana", "repeated rejections"),
            (proxied_accounts.RESTRICTION_EVENT, "none", "ana", "repeated rejections"),
        ]
        # A log backend reads an attribute with this name as the severity of the record.
        assert all("level" not in attributes for _, attributes in events)

    def test_a_search_by_user_finds_an_old_decision_after_the_id_is_cleared(
        self, app: Flask, service_account: ApiUser, restrict: Restrict
    ) -> None:
        """The ID stays for as long as the user is restricted, however old the decision is."""
        from horde.flask import db

        for user in ("ana", "ben"):
            restrict(service_account.id, user)
        restrict(service_account.id, "ben", NONE)
        with app.app_context():
            db.session.query(ProxiedAccountRestriction).update({"created": datetime.utcnow() - timedelta(days=31)})
            db.session.commit()
            assert apply_evidence_retention(_policy(text=None, ipaddr=None, ceiling=30)).restriction_ids_cleared >= 2
            current = proxied_accounts.list_restrictions(limit=10, service_user_id=service_account.id)
            assert [decision.proxied_account for decision in current] == ["ana"]

        assert _history(app, service_account.id, "ana") == [("flagged", "ana")]
        assert _history(app, service_account.id, "ben") == [("none", None), ("flagged", None)]

    def test_without_a_secret_a_search_does_not_find_other_users(
        self, app: Flask, service_account: ApiUser, restrict: Restrict, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from horde import countermeasures

        monkeypatch.setattr(countermeasures, "IP_SUBJECT_KEY_SECRET", None)
        restrict(service_account.id, "ana")

        assert _history(app, service_account.id, "ben") == []


class TestRetention:
    @staticmethod
    def _report(app: Flask, user_id: int, proxied_account: str) -> int:
        """Record a worker report past the ceiling and return its ID."""
        from horde.flask import db

        with app.app_context():
            report = UserProblemJobs(
                user_id=user_id,
                proxied_account=proxied_account,
                job_id=uuid.uuid4(),
                worker_id=uuid.uuid4(),
                created=datetime.utcnow() - timedelta(days=40),
            )
            db.session.add(report)
            db.session.commit()
            return report.id

    @pytest.mark.parametrize("level", [FLAGGED, BLOCKED])
    def test_only_the_restricted_users_records_are_kept_until_the_restriction_is_lifted(
        self, app: Flask, service_account: ApiUser, restrict: Restrict, level: RestrictionLevel
    ) -> None:
        from horde.flask import db

        policy = _policy(text=1, ipaddr=1, ceiling=30)
        kept, expired = (
            _record_aged(app, user_id=service_account.id, age_days=40, proxied_account=user, service_user_id=None)
            for user in ("ana", "ben")
        )
        kept_report, expired_report = self._report(app, service_account.id, "ana"), self._report(app, service_account.id, "ben")
        restrict(service_account.id, "ana", level)

        with app.app_context():
            apply_evidence_retention(policy)
            assert db.session.get(UserProblemJobs, kept_report) is not None
            assert db.session.get(UserProblemJobs, expired_report) is None
        assert (_stored(app, kept).proxied_account, _stored(app, kept).submitted_prompt) == ("ana", "submitted")
        assert _stored(app, expired).anonymized

        restrict(service_account.id, "ana", NONE)
        with app.app_context():
            apply_evidence_retention(policy)
            assert db.session.get(UserProblemJobs, kept_report) is None
        assert _stored(app, kept).anonymized

    def test_the_restriction_belongs_to_the_service_that_sent_the_request(
        self, app: Flask, service_account: ApiUser, make_api_user: MakeApiUser, restrict: Restrict
    ) -> None:
        """A style's owner can pay for the request. The same ID at another service identifies another user."""
        style_owner, other_service = make_api_user(), make_api_user()
        restrict(service_account.id, "ana")
        paid_by_style = _record_aged(app, user_id=style_owner.id, age_days=40, proxied_account="ana", service_user_id=service_account.id)
        elsewhere = _record_aged(app, user_id=other_service.id, age_days=40, proxied_account="ana", service_user_id=None)

        with app.app_context():
            apply_evidence_retention(_policy(text=1, ipaddr=1, ceiling=30))

        assert not _stored(app, paid_by_style).anonymized
        assert _stored(app, elsewhere).anonymized


class TestRequests:
    @staticmethod
    def _submit(client: FlaskClient, api_key: str, user: str, path: str = SUBMIT_PATH, **overrides: Any) -> dict[str, Any]:
        body = {**(IMAGE_REQUEST if path == SUBMIT_PATH else TEXT_REQUEST), "proxied_account": user, **overrides}
        return client.post(path, json=body, headers=_headers(api_key)).get_json()

    @staticmethod
    def _queued(app: Flask, path: str, request_id: str) -> tuple[str, int]:
        """Return the prompt and the priority of a request on the queue."""
        from horde.classes.kobold.waiting_prompt import TextWaitingPrompt
        from horde.classes.stable.waiting_prompt import ImageWaitingPrompt
        from horde.flask import db

        with app.app_context():
            waiting = db.session.get(ImageWaitingPrompt if path == SUBMIT_PATH else TextWaitingPrompt, uuid.UUID(request_id))
            return waiting.prompt, waiting.extra_priority

    @pytest.mark.parametrize("path", [SUBMIT_PATH, TEXT_SUBMIT_PATH], ids=["image", "text"])
    def test_a_blocked_user_is_refused_without_evidence_and_others_are_not(
        self,
        app: Flask,
        client: FlaskClient,
        service_account: ApiUser,
        make_api_user: MakeApiUser,
        settle_kudos: Callable[[], int],
        restrict: Restrict,
        path: str,
    ) -> None:
        from horde.classes.base.prompt_moderation import PromptModerationEvent
        from horde.countermeasures import CounterMeasures
        from horde.flask import db

        other_service = make_api_user(kudos=100_000, service=True)
        settle_kudos()
        restriction_id = restrict(service_account.id, "ana", BLOCKED)

        assert [self._submit(client, service_account.api_key, "ana", path)["rc"] for _ in range(2)] == ["ProxiedAccountBlocked"] * 2
        assert "id" in self._submit(client, service_account.api_key, "ben", path)
        assert "id" in self._submit(client, other_service.api_key, "ana", path)

        assert CounterMeasures.read_counts([blocked_refusals_key(restriction_id)]) == [2]
        with app.app_context():
            assert db.session.query(PromptModerationEvent).filter_by(user_id=service_account.id).count() == 0

        restrict(service_account.id, "ana", NONE)
        assert "id" in self._submit(client, service_account.api_key, "ana", path)

    def test_a_flagged_users_image_prompts_are_filtered_and_queued_last(
        self, app: Flask, client: FlaskClient, service_account: ApiUser, restrict: Restrict, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_checker(monkeypatch, 0, nsfw_model_prompt_replace="filtered")
        restrict(service_account.id, "ana")

        flagged = self._queued(app, SUBMIT_PATH, self._submit(client, service_account.api_key, "ana")["id"])
        other_prompt, other_priority = self._queued(app, SUBMIT_PATH, self._submit(client, service_account.api_key, "ben")["id"])

        assert flagged == ("filtered", -100)
        assert other_prompt == IMAGE_REQUEST["prompt"]
        assert other_priority > 0

    @pytest.mark.usefixtures("image_prompt_filter_forbidden")
    def test_a_flagged_users_text_prompts_are_not_filtered_and_are_queued_last(
        self, app: Flask, client: FlaskClient, service_account: ApiUser, restrict: Restrict
    ) -> None:
        """The image prompt filter would reject this common prompt format, so the request fails if any part of it runs."""
        prompt = "### Instruction:\nWrite `is_small(n: int) -> bool`.\n\n### Response:\n"
        restrict(service_account.id, "ana")

        accepted = self._submit(client, service_account.api_key, "ana", TEXT_SUBMIT_PATH, prompt=prompt)

        assert self._queued(app, TEXT_SUBMIT_PATH, accepted["id"]) == (prompt, -100)

    def test_a_restriction_applies_when_a_style_pays(
        self,
        app: Flask,
        client: FlaskClient,
        service_account: ApiUser,
        make_api_user: MakeApiUser,
        settle_kudos: Callable[[], int],
        create_paid_style: Callable[[ApiUser], str],
        restrict: Restrict,
    ) -> None:
        owner = make_api_user(kudos=100_000, customizer=True)
        settle_kudos()
        style = create_paid_style(owner)

        restrict(service_account.id, "ana")
        flagged = self._submit(client, service_account.api_key, "ana", style=style)
        assert self._queued(app, SUBMIT_PATH, flagged["id"])[1] == -100

        restrict(service_account.id, "ana", BLOCKED)
        assert self._submit(client, service_account.api_key, "ana", style=style)["rc"] == "ProxiedAccountBlocked"

    def test_a_notice_about_a_flagged_user_refers_to_the_restriction(
        self, client: FlaskClient, service_account: ApiUser, restrict: Restrict, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from horde import countermeasures, end_user

        notices: list[str] = []
        monkeypatch.setattr(countermeasures, "ip_t_r", None)
        monkeypatch.setattr(end_user, "send_problem_user_notification", notices.append)
        _patch_checker(monkeypatch, 2)
        restriction_id = restrict(service_account.id, "ana")

        for _ in range(3):
            self._submit(client, service_account.api_key, "ana", replacement_filter=False)

        (notice,) = notices
        assert f"already flagged (restriction {restriction_id})" in notice


RESTRICTIONS_URL: str = "/api/v2/operations/moderation/proxied_accounts"


class TestModeratorApi:
    @staticmethod
    def _put(client: FlaskClient, api_key: str, service_user_id: int, **overrides: Any):
        body = {"service_user_id": service_user_id, "proxied_account": "ana", "level": "flagged", "reason": "why", **overrides}
        return client.put(RESTRICTIONS_URL, json=body, headers=_headers(api_key))

    @staticmethod
    def _list(client: FlaskClient, api_key: str, **query: Any) -> list[dict[str, Any]]:
        response = client.get(RESTRICTIONS_URL, query_string=query, headers=_headers(api_key))
        assert response.status_code == 200, response.get_json()
        assert response.headers["Cache-Control"] == "private, no-store"
        return response.get_json()

    @staticmethod
    def _submit(client: FlaskClient, service_account: ApiUser) -> str | None:
        body = {**IMAGE_REQUEST, "proxied_account": "ana", "replacement_filter": False}
        return client.post(SUBMIT_PATH, json=body, headers=_headers(service_account.api_key)).get_json().get("rc")

    def test_a_user_can_be_blocked_and_cleared(self, client: FlaskClient, api_key: str, service_account: ApiUser) -> None:
        blocked = self._put(client, api_key, service_account.id, level="blocked")
        assert blocked.status_code == 200, blocked.get_json()
        assert [self._submit(client, service_account) for _ in range(2)] == ["ProxiedAccountBlocked"] * 2
        (current,) = self._list(client, api_key, service_user_id=service_account.id)
        assert (current["id"], current["level"], current["recent_refusals"]) == (blocked.get_json()["id"], "blocked", 2)

        assert self._put(client, api_key, service_account.id, level="none", reason="resolved").status_code == 200
        assert self._submit(client, service_account) is None
        assert self._list(client, api_key, service_user_id=service_account.id) == []
        history = self._list(client, api_key, service_user_id=service_account.id, proxied_account="ana", history=True)
        assert [(decision["level"], decision["reason"]) for decision in history] == [("none", "resolved"), ("blocked", "why")]

    def test_clearing_a_user_ends_only_that_users_timeout(
        self, client: FlaskClient, api_key: str, service_account: ApiUser, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with monkeypatch.context() as rejecting:
            _patch_checker(rejecting, 2)
            self._submit(client, service_account)
        assert self._submit(client, service_account) == "TimeoutProxiedAccount"

        self._put(client, api_key, service_account.id, proxied_account="ben", level="none")
        self._put(client, api_key, service_account.id, level="flagged")
        assert self._submit(client, service_account) == "TimeoutProxiedAccount"

        self._put(client, api_key, service_account.id, level="none")
        assert self._submit(client, service_account) is None

    def test_an_event_shows_its_users_restriction_when_a_style_paid(
        self, app: Flask, client: FlaskClient, api_key: str, service_account: ApiUser, make_api_user: MakeApiUser
    ) -> None:
        event_id = _record_aged(app, user_id=make_api_user().id, age_days=1, proxied_account="ana", service_user_id=service_account.id)

        def listed() -> tuple[str, str | None]:
            (event,) = client.get(EVENTS_URL, query_string={"event_id": event_id}, headers=_headers(api_key)).get_json()["events"]
            return event["proxied_account_level"], event["hold_source"]

        assert listed() == ("none", None)
        self._put(client, api_key, service_account.id)
        assert listed() == ("flagged", "account_status")

    def test_pages(self, client: FlaskClient, api_key: str, service_account: ApiUser, restrict: Restrict) -> None:
        first, second, third = (restrict(service_account.id, user) for user in ("ana", "ben", "cem"))

        page = self._list(client, api_key, service_user_id=service_account.id, limit=2)
        assert [decision["id"] for decision in page] == [third, second]
        assert [decision["id"] for decision in self._list(client, api_key, service_user_id=service_account.id, before_id=second)] == [first]

    @pytest.mark.parametrize(
        ("overrides", "status"),
        [
            ({"level": "banned"}, 400),
            ({"reason": "  "}, 400),
            ({"proxied_account": ""}, 400),
            ({"proxied_account": "a" * 256}, 400),
            ({"proxied_account": "a\ud800b"}, 400),
            ({"service_user_id": 2_000_000_000}, 404),
        ],
        ids=["level", "reason", "no user", "long user", "encoding", "unknown service"],
    )
    def test_invalid_requests_are_refused(
        self, client: FlaskClient, api_key: str, service_account: ApiUser, overrides: dict[str, Any], status: int
    ) -> None:
        body = {"service_user_id": service_account.id, **overrides}
        assert self._put(client, api_key, body.pop("service_user_id"), **body).status_code == status

    def test_only_moderators_have_access(self, client: FlaskClient, service_account: ApiUser) -> None:
        """The service account is refused too, because a flag is not disclosed to the service."""
        assert client.get(RESTRICTIONS_URL, headers=_headers(service_account.api_key)).status_code == 403
        assert self._put(client, service_account.api_key, service_account.id).status_code == 403
