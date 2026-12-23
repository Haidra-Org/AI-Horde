# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Exercise service accounts through the API: the proxy passkey, the forwarded address and ``proxied_account``."""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

import pytest

from horde.classes.base.waiting_prompt import MAX_REQUEST_PROXIED_ACCOUNT_CHARACTERS
from tests.fixture_types import ApiUser, MakeApiUser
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
