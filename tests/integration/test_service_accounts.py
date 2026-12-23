# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Exercise service accounts through the API: the proxy passkey, the forwarded address and ``proxied_account``."""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from horde.classes.base.waiting_prompt import MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS
from horde.database.prompt_moderation import apply_evidence_retention
from tests.fixture_types import ApiUser, MakeApiUser
from tests.integration.test_prompt_moderation import EVENTS_URL, TEST_IP_SUBJECT_SECRET, _patch_checker, _policy, _record_aged, _stored
from tests.integration.test_request_parameters import IMAGE_REQUEST, TEXT_REQUEST

if TYPE_CHECKING:
    from flask import Flask
    from flask.testing import FlaskClient

AGENT: str = "aihorde_ci_client:1.0:(test)ci"


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from horde.limiter import limiter

    monkeypatch.setattr(limiter, "enabled", False)


def _headers(api_key: str) -> dict[str, str]:
    return {"apikey": api_key, "Client-Agent": AGENT}


def _modify(client: FlaskClient, actor_api_key: str, user_id: int, **changes: Any):
    return client.put(f"/api/v2/users/{user_id}", json=changes, headers=_headers(actor_api_key))


def _accepted_passkeys(app: Flask) -> dict[int, str]:
    from horde.database.functions import get_all_users_passkeys

    with app.app_context():
        return get_all_users_passkeys()


PROXY_ADDRESS: str = "198.51.100.77"
"""The address of the service's server, from which every forwarded request arrives."""

SUBMIT_PATH: str = "/api/v2/generate/async"
TEXT_SUBMIT_PATH: str = "/api/v2/generate/text/async"


def _submit_forwarded(client: FlaskClient, api_key: str, passkey: str, address: str, **overrides: Any):
    """Submit an image request with a proxy passkey and an end user's address."""
    return client.post(
        SUBMIT_PATH,
        json={**IMAGE_REQUEST, **overrides},
        headers={**_headers(api_key), "Proxy-Authorization": passkey, "Proxied-For": address},
        environ_base={"REMOTE_ADDR": PROXY_ADDRESS},
    )


@pytest.fixture
def accepted_passkeys(app: Flask, monkeypatch: pytest.MonkeyPatch, passkey: str) -> None:
    """Load the accepted passkeys once, in place of the refresh thread that the test application does not start."""
    from horde.apis import request_utils
    from horde.database.classes import CachedPasskeys

    cache = CachedPasskeys.__new__(CachedPasskeys)
    cache.passkeys = _accepted_passkeys(app)
    monkeypatch.setattr(request_utils, "get_cached_passkeys", lambda: cache)


@pytest.fixture
def passkey(client: FlaskClient, service_account: ApiUser) -> str:
    """Return the proxy passkey created by the service account."""
    created = _modify(client, service_account.api_key, service_account.id, generate_proxy_passkey=True)
    assert created.status_code == 200, created.get_data(as_text=True)
    return created.get_json()["proxy_passkey"]


class TestPasskeyCreation:
    def test_a_moderator_can_create_a_passkey_only_for_a_service_account(
        self, app: Flask, client: FlaskClient, api_key: str, service_account: ApiUser, make_api_user: MakeApiUser
    ) -> None:
        """The check uses the role of the passkey's account, because a passkey of any other account is not accepted."""
        created = _modify(client, api_key, service_account.id, generate_proxy_passkey=True)
        refused = _modify(client, api_key, make_api_user().id, generate_proxy_passkey=True)

        assert _accepted_passkeys(app)[service_account.id] == created.get_json()["proxy_passkey"]
        assert (refused.status_code, refused.get_json()["rc"]) == (403, "NonServiceForbidden")

    def test_an_explicit_false_keeps_the_passkey(self, app: Flask, client: FlaskClient, service_account: ApiUser, passkey: str) -> None:
        response = _modify(client, service_account.api_key, service_account.id, generate_proxy_passkey=False, public_workers=True)

        assert response.status_code == 200, response.get_data(as_text=True)
        assert "proxy_passkey" not in response.get_json()
        assert _accepted_passkeys(app)[service_account.id] == passkey

    def test_true_replaces_the_passkey(self, app: Flask, client: FlaskClient, service_account: ApiUser, passkey: str) -> None:
        replaced = _modify(client, service_account.api_key, service_account.id, generate_proxy_passkey=True).get_json()["proxy_passkey"]

        assert replaced != passkey
        assert _accepted_passkeys(app)[service_account.id] == replaced


class TestAcceptedPasskeys:
    """A passkey lets its holder choose a request's address, so it works only while its account may create one."""

    def test_a_service_accounts_passkey_is_accepted(self, app: Flask, service_account: ApiUser, passkey: str) -> None:
        assert _accepted_passkeys(app)[service_account.id] == passkey

    @pytest.mark.parametrize(
        ("revoked", "restored"),
        [
            ({"service": False}, {"service": True}),
            ({"flagged": True}, {"flagged": False}),
        ],
        ids=["role removed", "flagged"],
    )
    def test_a_revoked_accounts_passkey_is_refused_until_access_is_restored(
        self,
        app: Flask,
        client: FlaskClient,
        api_key: str,
        service_account: ApiUser,
        passkey: str,
        revoked: dict[str, bool],
        restored: dict[str, bool],
    ) -> None:
        _modify(client, api_key, service_account.id, **revoked)
        assert service_account.id not in _accepted_passkeys(app)

        _modify(client, api_key, service_account.id, **restored)
        assert _accepted_passkeys(app)[service_account.id] == passkey

    def test_a_deleted_accounts_passkey_is_refused(self, app: Flask, client: FlaskClient, service_account: ApiUser, passkey: str) -> None:
        deleted = client.delete(f"/api/v2/users/{service_account.id}", headers=_headers(service_account.api_key))
        assert deleted.status_code == 200, deleted.get_data(as_text=True)

        assert service_account.id not in _accepted_passkeys(app)


@pytest.mark.usefixtures("accepted_passkeys")
class TestForwardedSubmitLimits:
    """All users of a service submit through one API key, so that key needs a higher limit than one person's key."""

    @pytest.fixture(autouse=True)
    def _empty_whitelists(self) -> Iterator[None]:
        from horde.apis import limiter_api

        limiter_api.dynamic_ip_whitelist.expiry_by_entry.clear()
        limiter_api.service_apikey_whitelist.expiry_by_entry.clear()
        yield
        limiter_api.dynamic_ip_whitelist.expiry_by_entry.clear()
        limiter_api.service_apikey_whitelist.expiry_by_entry.clear()

    @staticmethod
    def _limits(app: Flask, api_key: str, passkey: str, address: str) -> tuple[str, str]:
        """Return the per-key and the per-address limit of the next forwarded submit."""
        from horde.apis import limiter_api

        headers = {**_headers(api_key), "Proxy-Authorization": passkey, "Proxied-For": address}
        with app.test_request_context(SUBMIT_PATH, method="POST", headers=headers, environ_base={"REMOTE_ADDR": PROXY_ADDRESS}):
            return limiter_api.get_request_limit_per_apikey(), limiter_api.get_request_2sec_limit_per_ip()

    def test_a_service_accounts_key_gets_the_higher_limit_and_its_users_addresses_do_not(
        self, app: Flask, client: FlaskClient, service_account: ApiUser, passkey: str
    ) -> None:
        assert self._limits(app, service_account.api_key, passkey, "203.0.113.1") == ("2/second", "2/second")

        accepted = _submit_forwarded(client, service_account.api_key, passkey, "203.0.113.1")
        assert accepted.status_code == 202, accepted.get_data(as_text=True)

        assert self._limits(app, service_account.api_key, passkey, "203.0.113.1") == ("60/second", "2/second")
        assert self._limits(app, service_account.api_key, passkey, "203.0.113.2") == ("60/second", "2/second")

    def test_a_users_own_key_behind_the_service_keeps_the_ordinary_limit(
        self, app: Flask, client: FlaskClient, make_api_user: MakeApiUser, settle_kudos: Callable[[], int], passkey: str
    ) -> None:
        end_user = make_api_user(kudos=100_000, trusted=True)
        settle_kudos()

        accepted = _submit_forwarded(client, end_user.api_key, passkey, "203.0.113.3")
        assert accepted.status_code == 202, accepted.get_data(as_text=True)

        assert self._limits(app, end_user.api_key, passkey, "203.0.113.3") == ("2/second", "2/second")

    def test_users_at_different_addresses_can_submit_at_the_same_moment(
        self, client: FlaskClient, service_account: ApiUser, passkey: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from horde.limiter import limiter

        _submit_forwarded(client, service_account.api_key, passkey, "203.0.113.10")
        monkeypatch.setattr(limiter, "enabled", True)

        statuses = [
            _submit_forwarded(client, service_account.api_key, passkey, f"203.0.113.{20 + index}").status_code for index in range(6)
        ]

        assert statuses == [202] * 6


class TestStorableProxiedAccount:
    @pytest.mark.parametrize("path", [SUBMIT_PATH, TEXT_SUBMIT_PATH], ids=["image", "text"])
    def test_a_value_longer_than_its_column_is_refused(self, client: FlaskClient, service_account: ApiUser, path: str) -> None:
        body = IMAGE_REQUEST if path == SUBMIT_PATH else TEXT_REQUEST
        headers = _headers(service_account.api_key)
        longest_value = "a" * MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS

        longest = client.post(path, json={**body, "proxied_account": longest_value}, headers=headers)
        too_long = client.post(path, json={**body, "proxied_account": longest_value + "a"}, headers=headers)

        assert longest.status_code == 202, longest.get_data(as_text=True)
        assert too_long.status_code == 400, too_long.get_data(as_text=True)
        assert too_long.get_json()["rc"] == "TooLongProxiedAccount"

    def test_a_value_that_cannot_be_encoded_is_refused(self, client: FlaskClient, service_account: ApiUser) -> None:
        body = {**IMAGE_REQUEST, "proxied_account": "a\ud800b"}
        refused = client.post(SUBMIT_PATH, json=body, headers=_headers(service_account.api_key))

        assert (refused.status_code, refused.get_json()["rc"]) == (400, "InvalidProxiedAccountEncoding")


@pytest.mark.usefixtures("accepted_passkeys")
class TestForwardedTextOrigin:
    """The service controls ``Proxied-For``, so a value that is not a short address must not make its requests fail."""

    @pytest.fixture(autouse=True)
    def _active_range_block(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Block a range, because every origin is compared with the ranges only while one is blocked."""
        import fakeredis

        from horde import countermeasures

        monkeypatch.setattr(countermeasures, "ip_t_r", fakeredis.FakeStrictRedis())
        countermeasures.CounterMeasures.set_block_timeout("192.0.2.0/24", minutes=5)

    @staticmethod
    def _stored_origin(app: Flask, client: FlaskClient, api_key: str, passkey: str, origin: str) -> str:
        from horde.classes.stable.waiting_prompt import ImageWaitingPrompt
        from horde.flask import db

        accepted = _submit_forwarded(client, api_key, passkey, origin)
        assert accepted.status_code == 202, accepted.get_data(as_text=True)
        with app.app_context():
            return db.session.get(ImageWaitingPrompt, uuid.UUID(accepted.get_json()["id"])).ipaddr

    @pytest.mark.parametrize("origin", ["203.0.113.5, 10.0.0.1", "x" * 60], ids=["address list", "long text"])
    def test_text_is_stored_up_to_the_length_of_its_column(
        self, app: Flask, client: FlaskClient, service_account: ApiUser, passkey: str, origin: str
    ) -> None:
        assert self._stored_origin(app, client, service_account.api_key, passkey, origin) == origin[:39]

    def test_the_long_form_of_an_address_is_stored_as_the_same_address(
        self, app: Flask, client: FlaskClient, service_account: ApiUser, passkey: str
    ) -> None:
        long_form = "0000:0000:0000:0000:0000:ffff:203.0.113.225"

        stored = self._stored_origin(app, client, service_account.api_key, passkey, long_form)

        assert ipaddress.ip_address(stored) == ipaddress.ip_address(long_form)


@pytest.mark.usefixtures("accepted_passkeys")
class TestProxyServiceNotice:
    """Moderators get at most one notice an hour about each user of a service, from the user's third rejection."""

    @pytest.fixture
    def notices(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        """Count rejections in fakeredis and capture the notices. Timeouts are off, so that every prompt is checked."""
        import fakeredis

        from horde import countermeasures, end_user
        from horde.apis.v2 import base

        sent: list[str] = []
        monkeypatch.setattr(countermeasures, "ip_s_r", fakeredis.FakeStrictRedis())
        monkeypatch.setattr(countermeasures, "ip_t_r", None)
        monkeypatch.setattr(countermeasures, "IP_SUBJECT_KEY_SECRET", TEST_IP_SUBJECT_SECRET)
        monkeypatch.setattr(base, "upload_prompt", lambda *_: None)
        monkeypatch.setattr(end_user, "send_problem_user_notification", sent.append)
        return sent

    @pytest.mark.parametrize(
        ("suspicion", "checker_results"),
        [
            (2, {}),
            (0, {"check_nsfw_model_block": True, "nsfw_model_prompt_replace": None}),
        ],
        ids=["prompt filter", "model rejection"],
    )
    def test_a_users_third_rejection_sends_the_only_notice_of_the_hour(
        self,
        client: FlaskClient,
        service_account: ApiUser,
        passkey: str,
        monkeypatch: pytest.MonkeyPatch,
        notices: list[str],
        suspicion: int,
        checker_results: dict[str, Any],
    ) -> None:
        from horde.countermeasures import CounterMeasures

        _patch_checker(monkeypatch, suspicion, **checker_results)

        def reject(user: str) -> None:
            rejected = _submit_forwarded(
                client, service_account.api_key, passkey, "203.0.113.100", proxied_account=user, replacement_filter=False
            )
            assert rejected.get_json()["rc"] == "CorruptPrompt"

        for user in ("ana", "ben", "ana", "ben"):
            reject(user)
        assert notices == []

        for _ in range(8):
            reject("ana")
        (notice,) = notices
        user_key = CounterMeasures.proxied_account_key(service_account.id, "ana")
        assert f"service account #{service_account.id}\nProxied account {user_key[:12]} had 3 rejected prompts" in notice
        assert "ana" not in notice

        reject("ben")
        assert len(notices) == 2

    def test_many_users_with_one_rejection_each_send_one_notice_about_the_service(
        self, client: FlaskClient, service_account: ApiUser, monkeypatch: pytest.MonkeyPatch, notices: list[str]
    ) -> None:
        """A service that sends a new ID with each request causes this pattern. Timeouts do not work for such a service."""
        from horde.end_user import ServiceNoticeThresholds

        _patch_checker(monkeypatch, 2)

        def reject(user: str) -> None:
            body = {**IMAGE_REQUEST, "proxied_account": user, "replacement_filter": False}
            assert client.post(SUBMIT_PATH, json=body, headers=_headers(service_account.api_key)).get_json()["rc"] == "CorruptPrompt"

        for index in range(ServiceNoticeThresholds.REJECTED_USERS - 1):
            reject(f"visit-{index}")
        reject("visit-0")
        assert notices == []

        for index in range(10):
            reject(f"later-visit-{index}")
        (notice,) = notices
        assert f"service account #{service_account.id}\n{ServiceNoticeThresholds.REJECTED_USERS} different users" in notice

    def test_users_without_a_proxied_account_are_told_apart_by_address(
        self, client: FlaskClient, service_account: ApiUser, passkey: str, monkeypatch: pytest.MonkeyPatch, notices: list[str]
    ) -> None:
        _patch_checker(monkeypatch, 2)

        for address in ("203.0.113.101", "203.0.113.102", "203.0.113.103", "203.0.113.101", "203.0.113.101"):
            _submit_forwarded(client, service_account.api_key, passkey, address, replacement_filter=False)

        (notice,) = notices
        assert f"service account #{service_account.id}" in notice
        assert "203.0.113.101" not in notice


class TestProxiedAccountTimeout:
    """A service that cannot forward addresses sends every request from one address, so a timeout applies to its user."""

    @pytest.fixture(autouse=True)
    def _countermeasures(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import fakeredis

        from horde import countermeasures, end_user
        from horde.apis.v2 import base

        monkeypatch.setattr(countermeasures, "ip_s_r", fakeredis.FakeStrictRedis())
        monkeypatch.setattr(countermeasures, "ip_t_r", fakeredis.FakeStrictRedis())
        monkeypatch.setattr(base, "upload_prompt", lambda *_: None)
        monkeypatch.setattr(end_user, "send_problem_user_notification", lambda *_: None)

    @staticmethod
    def _submit(client: FlaskClient, api_key: str, user: str | None, path: str = SUBMIT_PATH) -> tuple[int, str | None]:
        body = dict(IMAGE_REQUEST if path == SUBMIT_PATH else TEXT_REQUEST)
        if user is not None:
            body["proxied_account"] = user
        if path == SUBMIT_PATH:
            body["replacement_filter"] = False
        response = client.post(path, json=body, headers=_headers(api_key), environ_base={"REMOTE_ADDR": PROXY_ADDRESS})
        return response.status_code, response.get_json().get("rc")

    def test_a_rejected_prompt_times_out_its_user_and_not_the_others(
        self, client: FlaskClient, service_account: ApiUser, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with monkeypatch.context() as rejecting:
            _patch_checker(rejecting, 2)
            assert self._submit(client, service_account.api_key, "ana") == (400, "CorruptPrompt")

        assert self._submit(client, service_account.api_key, "ana") == (403, "TimeoutProxiedAccount")
        assert self._submit(client, service_account.api_key, "ana", TEXT_SUBMIT_PATH)[1] == "TimeoutProxiedAccount"
        assert self._submit(client, service_account.api_key, "ben") == (202, None)
        assert self._submit(client, service_account.api_key, None) == (202, None)

    def test_a_rejected_prompt_is_recorded_for_its_user_and_does_not_add_a_suspicion_to_the_service(
        self, app: Flask, client: FlaskClient, api_key: str, service_account: ApiUser, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from horde.classes.base.user import User
        from horde.flask import db

        def suspicions() -> int:
            with app.app_context():
                return db.session.get(User, service_account.id).get_suspicion()

        _patch_checker(monkeypatch, 2)
        self._submit(client, service_account.api_key, "ana")
        query = {"user_id": service_account.id, "proxied_account": "ana"}
        events = client.get(EVENTS_URL, query_string=query, headers=_headers(api_key)).get_json()["events"]
        assert [event["reason"] for event in events] == ["filter_rejection"]
        assert suspicions() == 0

        self._submit(client, service_account.api_key, None)
        assert suspicions() == 1

    def test_repeated_model_rejections_time_out_their_user_and_not_the_others(
        self, client: FlaskClient, service_account: ApiUser, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from horde.database import prompt_moderation

        monkeypatch.setattr(prompt_moderation, "MODEL_REJECTION_TIMEOUT_THRESHOLD", 1)
        with monkeypatch.context() as rejecting:
            _patch_checker(rejecting, 0, check_nsfw_model_block=True, nsfw_model_prompt_replace=None)
            for _ in range(2):
                assert self._submit(client, service_account.api_key, "ana") == (400, "CorruptPrompt")

        assert self._submit(client, service_account.api_key, "ana") == (403, "TimeoutProxiedAccount")
        assert self._submit(client, service_account.api_key, "ben") == (202, None)

    def test_a_rejected_prompt_without_a_user_times_out_the_services_address(
        self, client: FlaskClient, service_account: ApiUser, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with monkeypatch.context() as rejecting:
            _patch_checker(rejecting, 2)
            self._submit(client, service_account.api_key, None)

        assert self._submit(client, service_account.api_key, "ben") == (403, "TimeoutIP")

    @pytest.mark.usefixtures("accepted_passkeys")
    @pytest.mark.parametrize("forwarded", ["unknown", "", "203.0.113.9:443"], ids=["text", "empty", "address with a port"])
    def test_a_forwarded_value_that_is_not_an_address_does_not_time_out_the_other_users(
        self, client: FlaskClient, service_account: ApiUser, passkey: str, monkeypatch: pytest.MonkeyPatch, forwarded: str
    ) -> None:
        def submit(user: str) -> str | None:
            sent = _submit_forwarded(client, service_account.api_key, passkey, forwarded, proxied_account=user, replacement_filter=False)
            return sent.get_json().get("rc")

        with monkeypatch.context() as rejecting:
            _patch_checker(rejecting, 2)
            submit("ana")

        assert submit("ana") == "TimeoutProxiedAccount"
        assert submit("ben") is None

    @pytest.mark.usefixtures("accepted_passkeys")
    def test_a_forwarded_text_does_not_time_out_the_users_of_another_service(
        self,
        app: Flask,
        client: FlaskClient,
        service_account: ApiUser,
        passkey: str,
        make_api_user: MakeApiUser,
        settle_kudos: Callable[[], int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Without a ``proxied_account``, the timeout applies to all users of the service who have the same forwarded text."""
        from horde.apis import request_utils

        other_service = make_api_user(kudos=100_000, service=True)
        settle_kudos()
        created = _modify(client, other_service.api_key, other_service.id, generate_proxy_passkey=True)
        other_passkey = created.get_json()["proxy_passkey"]
        request_utils.get_cached_passkeys().passkeys = _accepted_passkeys(app)

        def submit(service: ApiUser, service_passkey: str) -> str | None:
            sent = _submit_forwarded(client, service.api_key, service_passkey, "unknown", replacement_filter=False)
            return sent.get_json().get("rc")

        with monkeypatch.context() as rejecting:
            _patch_checker(rejecting, 2)
            submit(service_account, passkey)

        assert submit(service_account, passkey) == "TimeoutIP"
        assert submit(other_service, other_passkey) is None

    @pytest.mark.usefixtures("accepted_passkeys")
    def test_a_forwarded_request_times_out_the_forwarded_address(
        self, client: FlaskClient, service_account: ApiUser, passkey: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def submit(address: str) -> str | None:
            sent = _submit_forwarded(client, service_account.api_key, passkey, address, proxied_account="ana", replacement_filter=False)
            return sent.get_json().get("rc")

        with monkeypatch.context() as rejecting:
            _patch_checker(rejecting, 2)
            submit("203.0.113.120")

        assert submit("203.0.113.120") == "TimeoutIP"
        assert submit("203.0.113.121") is None


class TestProxiedConcurrency:
    """The optional limit per user keeps one user from filling the service's concurrency limit. It does not raise that limit."""

    @staticmethod
    def _submit(client: FlaskClient, api_key: str, user: str | None) -> str | None:
        """Submit a request for two generations and return its return code."""
        body = {**IMAGE_REQUEST, **({"proxied_account": user} if user is not None else {})}
        return client.post(SUBMIT_PATH, json=body, headers=_headers(api_key)).get_json().get("rc")

    def test_the_limit_per_user_is_off_until_a_moderator_sets_it(self, client: FlaskClient, api_key: str, service_account: ApiUser) -> None:
        assert [self._submit(client, service_account.api_key, "ana") for _ in range(3)] == [None] * 3

        assert _modify(client, service_account.api_key, service_account.id, proxied_concurrency=6).status_code == 403
        assert _modify(client, api_key, service_account.id, proxied_concurrency=6).get_json() == {"proxied_concurrency": 6}
        assert self._submit(client, service_account.api_key, "ana") == "TooManyProxiedPrompts"

        assert _modify(client, api_key, service_account.id, proxied_concurrency=0).status_code == 200
        assert self._submit(client, service_account.api_key, "ana") is None

    def test_the_limit_per_user_applies_within_the_services_limit(
        self, client: FlaskClient, api_key: str, service_account: ApiUser
    ) -> None:
        _modify(client, api_key, service_account.id, proxied_concurrency=2, concurrency=6)

        assert self._submit(client, service_account.api_key, "ana") is None
        assert self._submit(client, service_account.api_key, "ana") == "TooManyProxiedPrompts"
        assert self._submit(client, service_account.api_key, "ben") is None
        assert self._submit(client, service_account.api_key, None) is None
        assert self._submit(client, service_account.api_key, "cem") == "TooManyPrompts"


class TestRequestsPaidByAStyle:
    """A style's shared key pays for the request, so the paying account is not the service that sent it.

    The service account is recorded with ``proxied_account``, because the ID is meaningful only to that service.
    """

    @pytest.fixture
    def style_owner(self, make_api_user: MakeApiUser, settle_kudos: Callable[[], int]) -> ApiUser:
        owner = make_api_user(kudos=100_000, customizer=True)
        settle_kudos()
        return owner

    @pytest.fixture
    def paid_style(self, create_paid_style: Callable[[ApiUser], str], style_owner: ApiUser) -> str:
        return create_paid_style(style_owner)

    @staticmethod
    def _submit(client: FlaskClient, api_key: str, style_id: str, **overrides: Any):
        body = {**IMAGE_REQUEST, "style": style_id, "proxied_account": "user-4821", **overrides}
        return client.post(SUBMIT_PATH, json=body, headers=_headers(api_key))

    @staticmethod
    def _stored_accounts(app: Flask, request_id: str) -> tuple[int, int | None, str | None]:
        """Return the paying account, the service account and the proxied account stored for a request."""
        from horde.classes.stable.waiting_prompt import ImageWaitingPrompt
        from horde.flask import db

        with app.app_context():
            waiting_prompt = db.session.get(ImageWaitingPrompt, uuid.UUID(request_id))
            return waiting_prompt.user_id, waiting_prompt.service_user_id, waiting_prompt.proxied_account

    @pytest.mark.usefixtures("accepted_passkeys")
    def test_the_senders_key_gets_the_higher_submit_limit(
        self, client: FlaskClient, service_account: ApiUser, passkey: str, paid_style: str
    ) -> None:
        from horde.apis import limiter_api
        from horde.utils import hash_api_key

        limiter_api.service_apikey_whitelist.expiry_by_entry.clear()
        accepted = _submit_forwarded(client, service_account.api_key, passkey, "203.0.113.130", style=paid_style)

        assert accepted.status_code == 202, accepted.get_data(as_text=True)
        assert hash_api_key(service_account.api_key) in limiter_api.service_apikey_whitelist

    @pytest.mark.parametrize("sender_is_service", [True, False], ids=["service", "ordinary account"])
    def test_an_address_gets_the_higher_submit_limit_from_its_sender_and_not_from_the_payer(
        self,
        client: FlaskClient,
        service_account: ApiUser,
        make_api_user: MakeApiUser,
        settle_kudos: Callable[[], int],
        create_paid_style: Callable[[ApiUser], str],
        sender_is_service: bool,
    ) -> None:
        from horde.apis import limiter_api

        trusted_owner = make_api_user(kudos=100_000, customizer=True, trusted=True)
        settle_kudos()
        style_id = create_paid_style(trusted_owner)
        sender = service_account if sender_is_service else make_api_user()
        limiter_api.dynamic_ip_whitelist.expiry_by_entry.clear()

        body = {**IMAGE_REQUEST, "style": style_id}
        accepted = client.post(SUBMIT_PATH, json=body, headers=_headers(sender.api_key), environ_base={"REMOTE_ADDR": PROXY_ADDRESS})

        assert accepted.status_code == 202, accepted.get_data(as_text=True)
        assert (PROXY_ADDRESS in limiter_api.dynamic_ip_whitelist) is sender_is_service
        limiter_api.dynamic_ip_whitelist.expiry_by_entry.clear()

    def test_a_sender_must_have_a_usable_account(self, client: FlaskClient, make_api_user: MakeApiUser, paid_style: str) -> None:
        deleted = make_api_user()
        assert client.delete(f"/api/v2/users/{deleted.id}", headers=_headers(deleted.api_key)).status_code == 200
        body = {**IMAGE_REQUEST, "style": paid_style}

        outcomes = [
            client.post(SUBMIT_PATH, json=body, headers=_headers(key)).get_json().get("rc")
            for key in (deleted.api_key, "not-a-registered-key", "0000000000")
        ]

        assert outcomes == ["DeletedUser", "InvalidAPIKey", None]

    def test_a_sender_cannot_use_a_suspended_shared_key(
        self, client: FlaskClient, api_key: str, make_api_user: MakeApiUser, paid_style: str
    ) -> None:
        holder = make_api_user()
        shared_key = client.put("/api/v2/sharedkeys", json={"kudos": 10}, headers=_headers(holder.api_key)).get_json()["id"]
        body = {**IMAGE_REQUEST, "style": paid_style}

        def submit() -> str | None:
            return client.post(SUBMIT_PATH, json=body, headers=_headers(shared_key)).get_json().get("rc")

        assert submit() is None
        suspended = client.patch(
            f"/api/v2/operations/moderation/sharedkeys/{shared_key}",
            json={"status": "suspended_by_moderator", "reason": "abuse"},
            headers=_headers(api_key),
        )
        assert suspended.status_code == 200, suspended.get_data(as_text=True)
        assert submit() == "SharedKeySuspended"

    def test_a_flagged_senders_prompt_is_filtered(
        self, client: FlaskClient, api_key: str, make_api_user: MakeApiUser, paid_style: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The patched filter removes the whole prompt, so a request is rejected only when the filter runs."""
        _patch_checker(monkeypatch, 0, nsfw_model_prompt_replace=None)
        flagged = make_api_user()
        _modify(client, api_key, flagged.id, flagged=True)
        body = {**IMAGE_REQUEST, "style": paid_style}

        outcomes = [
            client.post(SUBMIT_PATH, json=body, headers=_headers(key)).get_json().get("rc")
            for key in (make_api_user().api_key, flagged.api_key)
        ]

        assert outcomes == [None, "CorruptPrompt"]

    def test_the_service_account_is_stored_when_the_style_pays(
        self, app: Flask, client: FlaskClient, service_account: ApiUser, style_owner: ApiUser, paid_style: str
    ) -> None:
        accepted = self._submit(client, service_account.api_key, paid_style)

        assert accepted.status_code == 202, accepted.get_data(as_text=True)
        assert self._stored_accounts(app, accepted.get_json()["id"]) == (style_owner.id, service_account.id, "user-4821")

    def test_the_style_owner_cannot_read_the_services_user_id(
        self, client: FlaskClient, service_account: ApiUser, style_owner: ApiUser, paid_style: str
    ) -> None:
        request_id = self._submit(client, service_account.api_key, paid_style).get_json()["id"]

        stored = client.get(f"/api/v2/generate/request/{request_id}", headers=_headers(style_owner.api_key))

        assert stored.status_code == 200, stored.get_data(as_text=True)
        assert "user-4821" not in stored.get_data(as_text=True)

    def test_a_service_account_is_not_stored_when_the_service_pays(
        self, app: Flask, client: FlaskClient, api_key: str, style_owner: ApiUser, create_paid_style: Callable[[ApiUser], str]
    ) -> None:
        """A service account can also pay through the shared key of its own style."""
        _modify(client, api_key, style_owner.id, service=True)

        accepted = self._submit(client, style_owner.api_key, create_paid_style(style_owner))

        assert accepted.status_code == 202, accepted.get_data(as_text=True)
        assert self._stored_accounts(app, accepted.get_json()["id"]) == (style_owner.id, None, "user-4821")

    def test_an_account_without_the_role_and_a_service_accounts_shared_key_are_refused(
        self, client: FlaskClient, service_account: ApiUser, make_api_user: MakeApiUser, paid_style: str
    ) -> None:
        shared_key = client.put("/api/v2/sharedkeys", json={"kudos": 10}, headers=_headers(service_account.api_key)).get_json()["id"]

        for refused_key in (make_api_user().api_key, shared_key):
            refused = self._submit(client, refused_key, paid_style)
            assert refused.status_code == 400, refused.get_data(as_text=True)
            assert refused.get_json()["rc"] == "OnlyServiceAccountProxy"

    def test_moderators_find_a_rejected_prompt_by_the_service_and_by_the_paying_account(
        self,
        client: FlaskClient,
        api_key: str,
        service_account: ApiUser,
        style_owner: ApiUser,
        paid_style: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from horde.apis.v2 import base

        monkeypatch.setattr(base, "upload_prompt", lambda *_: None)
        _patch_checker(monkeypatch, 2)
        rejected = self._submit(client, service_account.api_key, paid_style, replacement_filter=False)
        assert rejected.get_json()["rc"] == "CorruptPrompt"

        for user_id in (service_account.id, style_owner.id):
            query = {"user_id": user_id, "proxied_account": "user-4821"}
            events = client.get(EVENTS_URL, query_string=query, headers=_headers(api_key)).get_json()["events"]
            assert [(event["user_id"], event["service_user_id"]) for event in events] == [(style_owner.id, service_account.id)]

    def test_worker_reports_alert_on_the_services_user_and_not_on_the_paying_account(
        self, app: Flask, service_account: ApiUser, style_owner: ApiUser, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reports are counted for the service's user, including those on requests paid for by a style's owner."""
        from horde.classes.base import user as user_module
        from horde.classes.base.user import User, UserProblemJobs
        from horde.classes.stable.worker import ImageWorker
        from horde.flask import db

        alerts: list[str] = []
        monkeypatch.setattr(user_module, "send_problem_user_notification", alerts.append)
        monkeypatch.setattr(user_module.hr, "horde_r_get", lambda *_: None)
        monkeypatch.setattr(user_module.hr, "horde_r_setex", lambda *_: None)

        def report(payer: User, worker: ImageWorker, service_user_id: int | None) -> None:
            waiting = SimpleNamespace(
                id=str(uuid.uuid4()),
                read_privileged_submitted_prompt=lambda **_: "submitted",
                proxied_account="user-4821",
                service_user_id=service_user_id,
                params={},
                get_model_names=lambda: ["model a"],
            )
            payer.record_problem_job(SimpleNamespace(id=str(uuid.uuid4()), wp=waiting), None, worker, "effective")

        with app.app_context():
            payer = db.session.get(User, style_owner.id)
            service = db.session.get(User, service_account.id)
            worker = ImageWorker(user_id=style_owner.id, name=f"reporter {uuid.uuid4().hex[:8]}", bridge_agent=AGENT)
            db.session.add(worker)
            db.session.commit()
            db.session.add_all(
                UserProblemJobs(
                    user_id=style_owner.id,
                    service_user_id=service_account.id,
                    proxied_account="user-4821",
                    job_id=str(uuid.uuid4()),
                    worker_id=worker.id,
                )
                for _ in range(49)
            )
            db.session.commit()

            report(payer, worker, service_account.id)
            assert alerts == []
            report(service, worker, None)

        assert len(alerts) == 1
        assert alerts[0].startswith(f"CSAM censor threshold: account {service_account.alias}:user-4821")
        assert "51 worker reports" in alerts[0]

    def test_a_restriction_on_the_service_keeps_the_evidence(
        self, app: Flask, client: FlaskClient, api_key: str, service_account: ApiUser, style_owner: ApiUser
    ) -> None:
        """Evidence of a restricted account is kept past the ceiling, whether that account paid or sent the request."""
        event_id = _record_aged(app, user_id=style_owner.id, age_days=31, service_user_id=service_account.id)
        _modify(client, api_key, service_account.id, flagged=True)
        policy = _policy(text=1, ipaddr=1, ceiling=30)

        with app.app_context():
            apply_evidence_retention(policy)
        assert _stored(app, event_id).service_user_id == service_account.id

        _modify(client, api_key, service_account.id, flagged=False)
        with app.app_context():
            apply_evidence_retention(policy)
        anonymized = _stored(app, event_id)
        assert (anonymized.user_id, anonymized.service_user_id, anonymized.proxied_account) == (None, None, None)
