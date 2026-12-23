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
from tests.fixture_types import ApiUser, MakeApiUser
from tests.integration.test_prompt_moderation import TEST_IP_SUBJECT_SECRET, _policy, _record_aged, _stored

if TYPE_CHECKING:
    from flask import Flask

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

    def test_each_decision_is_emitted_without_the_users_id_or_the_reason(
        self, service_account: ApiUser, restrict: Restrict, events: list[tuple[str, dict[str, Any]]]
    ) -> None:
        for level in (FLAGGED, NONE):
            restrict(service_account.id, "ana", level)

        assert [(name, attributes["level"]) for name, attributes in events] == [
            (proxied_accounts.RESTRICTION_EVENT, "flagged"),
            (proxied_accounts.RESTRICTION_EVENT, "none"),
        ]
        assert "ana" not in str(events)
        assert "repeated rejections" not in str(events)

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
