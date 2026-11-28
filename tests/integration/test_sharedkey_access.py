# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Test shared key roles through the API, from the side of owners and key holders.

Each test performs an action of an owner or a key holder, and checks the result seen by the other. The generation
requests run against an empty queue, so a 202 response only means that the request was allowed.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from flask import Flask
from flask.testing import FlaskClient

from tests.fixture_types import ApiUser, MakeApiUser, SetSupporterCaches
from tests.integration.test_request_parameters import IMAGE_REQUEST, TEXT_REQUEST

AGENT: str = "aihorde_ci_client:1.0:(test)ci"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Disable rate limits and outside notices, and use a fake Redis for the address suspicion cache."""
    import fakeredis

    from horde import countermeasures
    from horde.apis.v2 import base
    from horde.classes.base import user
    from horde.limiter import limiter

    previous = limiter.enabled
    limiter.enabled = False
    monkeypatch.setattr(countermeasures, "ip_s_r", fakeredis.FakeStrictRedis())
    monkeypatch.setattr(base, "upload_prompt", lambda *_: None)
    monkeypatch.setattr(base, "send_problem_user_notification", lambda *_: None)
    monkeypatch.setattr(user, "send_problem_user_notification", lambda *_: None)
    yield
    limiter.enabled = previous


def _headers(api_key: str) -> dict[str, str]:
    return {"apikey": api_key, "Client-Agent": AGENT}


def _unique_ip() -> str:
    raw = uuid.uuid4().bytes
    return f"10.{raw[0]}.{raw[1]}.{raw[2]}"


def _create_key(client: FlaskClient, owner: ApiUser, **policy: Any) -> str:
    body = {"kudos": 5000, "name": f"key {uuid.uuid4().hex[:6]}", **policy}
    response = client.put("/api/v2/sharedkeys", json=body, headers=_headers(owner.api_key))
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()["id"]


def _patch_key(client: FlaskClient, owner: ApiUser, key_id: str, **changes: Any):
    return client.patch(f"/api/v2/sharedkeys/{key_id}", json=changes, headers=_headers(owner.api_key))


FILTERED: dict[str, Any] = {"replacement_filter": False}
"""Request overrides that turn off the replacement filter.

With these overrides, a prompt marked as suspicious by the patched checker is refused and not rewritten.
"""


def _submit(
    client: FlaskClient,
    api_key: str,
    *,
    ipaddr: str | None = None,
    body: dict[str, Any] | None = None,
    text: bool = False,
    **overrides: Any,
):
    request_body = copy.deepcopy(body or (TEXT_REQUEST if text else IMAGE_REQUEST))
    request_body.update(overrides)
    path = "/api/v2/generate/text/async" if text else "/api/v2/generate/async"
    return client.post(path, json=request_body, headers=_headers(api_key), environ_base={"REMOTE_ADDR": ipaddr or _unique_ip()})


def _cancel(client: FlaskClient, api_key: str, response, *, text: bool = False) -> None:
    if response.status_code != 202:
        return
    path = "/api/v2/generate/text/status" if text else "/api/v2/generate/status"
    client.delete(f"{path}/{response.get_json()['id']}", headers=_headers(api_key))


def _assert_refused(response, status: int, rc: str) -> None:
    assert response.status_code == status, response.get_data(as_text=True)
    assert response.get_json()["rc"] == rc, response.get_json()


def _set_roles(app: Flask, user_id: int, **roles: bool) -> None:
    from horde.classes.base.user import User
    from horde.flask import db

    with app.app_context():
        user = db.session.get(User, user_id)
        for role_name, value in roles.items():
            getattr(user, f"set_{role_name}")(value)
        db.session.commit()
        user.refresh_cache()


@pytest.fixture
def funded(make_api_user: MakeApiUser, settle_kudos: Callable[[], int]) -> Callable[..., ApiUser]:
    """Return a factory of accounts with settled kudos, so only the key's policy can refuse a request."""

    def _make(**roles: bool) -> ApiUser:
        account = make_api_user(kudos=100_000, **roles)
        settle_kudos()
        return account

    return _make


BATCHED_REQUEST: dict[str, Any] = {**IMAGE_REQUEST, "disable_batching": True}
"""An image request with two images and batching disabled, which only trusted accounts and supporters may send."""


class TestOwnerAllowancesStayWithTheOwner:
    """Test effective permissions for shared keys, including moderator and service accounts."""

    def test_a_trusted_owners_key_created_without_roles_has_the_trusted_allowances(self, client: FlaskClient, funded) -> None:
        """A key created without a role list gets ``trusted`` from an owner who may grant it. The key keeps the grant
        through an update that does not send roles, and loses the allowances when the owner removes the grant."""
        owner = funded(trusted=True)
        key_id = _create_key(client, owner)

        renamed = _patch_key(client, owner, key_id, name="renamed key")
        granted = _submit(client, key_id, body=BATCHED_REQUEST)
        _cancel(client, owner.api_key, granted)

        assert renamed.status_code == 200, renamed.get_data(as_text=True)
        assert renamed.get_json()["roles"] == ["trusted"]
        assert granted.status_code == 202, granted.get_data(as_text=True)

        assert _patch_key(client, owner, key_id, roles=[]).status_code == 200
        _assert_refused(_submit(client, key_id, body=BATCHED_REQUEST), 400, "RequiresTrust")

    @pytest.mark.parametrize("service", ["patreon", "stripe"])
    def test_a_supporters_key_created_without_roles_has_the_trusted_allowances(
        self,
        client: FlaskClient,
        funded,
        set_supporter_caches: SetSupporterCaches,
        service: str,
    ) -> None:
        """A current financial supporter who is not a trusted user may grant ``trusted``, so a key created without a role
        list gets it, and requests made with the key get the trusted allowances."""
        owner = funded()
        if service == "patreon":
            set_supporter_caches(patreon_ids=(owner.id,))
        else:
            set_supporter_caches(stripe_ids=(owner.id,))

        created = client.put("/api/v2/sharedkeys", json={"kudos": 5000}, headers=_headers(owner.api_key))
        granted = _submit(client, created.get_json()["id"], body=BATCHED_REQUEST)
        _cancel(client, owner.api_key, granted)

        assert created.status_code == 200, created.get_data(as_text=True)
        assert created.get_json()["roles"] == ["trusted"]
        assert granted.status_code == 202, granted.get_data(as_text=True)

    def test_a_key_created_without_roles_by_an_owner_who_may_not_grant_trusted_does_not_get_any_role(
        self,
        app: Flask,
        client: FlaskClient,
        funded,
    ) -> None:
        """The owner's other roles apply to a key only when granted explicitly, and the key is still created."""
        owner = funded()
        _set_roles(app, owner.id, education=True, special=True, service=True)

        response = client.put("/api/v2/sharedkeys", json={"kudos": 10}, headers=_headers(owner.api_key))

        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.get_json()["roles"] == []

    def test_a_granted_role_ends_the_moment_a_moderator_removes_it_from_the_owner(self, app: Flask, client: FlaskClient, funded) -> None:
        owner = funded(trusted=True)
        key_id = _create_key(client, owner, roles=["trusted"])

        _set_roles(app, owner.id, trusted=False)
        response = _submit(client, key_id, body=BATCHED_REQUEST)

        _assert_refused(response, 400, "RequiresTrust")

    def test_an_owner_cannot_grant_a_role_their_account_lacks(self, client: FlaskClient, funded) -> None:
        owner = funded()

        response = client.put("/api/v2/sharedkeys", json={"kudos": 10, "roles": ["trusted"]}, headers=_headers(owner.api_key))

        _assert_refused(response, 403, "SharedKeyRoleNotHeld")

    def test_a_moderators_key_is_timed_out_for_a_filtered_prompt_like_anyone_else(
        self,
        client: FlaskClient,
        funded,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Moderators are exempt from the timeout so that they can test the filter.

        Requests through a key handed out by a moderator are not such tests.
        """
        from horde import countermeasures
        from tests.integration.test_prompt_moderation import _patch_checker

        owner = funded(moderator=True)
        key_id = _create_key(client, owner)
        _patch_checker(monkeypatch, 2)
        key_ip, moderator_ip = _unique_ip(), _unique_ip()

        _assert_refused(_submit(client, key_id, ipaddr=key_ip, **FILTERED), 400, "CorruptPrompt")
        _assert_refused(_submit(client, owner.api_key, ipaddr=moderator_ip, **FILTERED), 400, "CorruptPrompt")

        assert countermeasures.ip_s_r.get(key_ip) is not None
        assert countermeasures.ip_s_r.get(moderator_ip) is None

    def test_a_service_accounts_key_cannot_set_a_proxied_account(self, app: Flask, client: FlaskClient, funded) -> None:
        """Only the service account's own key may attribute requests to the service's users. A holder of a shared key
        cannot, even when the key's stored role list includes the service role."""
        from horde.classes.base.user import UserSharedKey
        from horde.flask import db

        owner = funded()
        _set_roles(app, owner.id, service=True)
        key_id = _create_key(client, owner)
        with app.app_context():
            db.session.get(UserSharedKey, uuid.UUID(key_id)).roles = ["service"]
            db.session.commit()

        through_key = _submit(client, key_id, proxied_account="someone_else")
        personal = _submit(client, owner.api_key, proxied_account="someone_else")
        _cancel(client, owner.api_key, personal)

        _assert_refused(through_key, 400, "OnlyServiceAccountProxy")
        assert personal.status_code == 202, personal.get_data(as_text=True)

    def test_a_special_accounts_key_cannot_send_the_special_payload(self, app: Flask, client: FlaskClient, funded) -> None:
        """Only the special account's own key may send the ``special`` payload. A holder of a shared key cannot, even
        when the key's stored role list includes the special role."""
        from horde.classes.base.user import UserSharedKey
        from horde.flask import db

        owner = funded()
        _set_roles(app, owner.id, special=True)
        key_id = _create_key(client, owner)
        with app.app_context():
            db.session.get(UserSharedKey, uuid.UUID(key_id)).roles = ["special"]
            db.session.commit()
        special_params = {**IMAGE_REQUEST["params"], "special": {"reason": "testing"}}

        through_key = _submit(client, key_id, params=special_params)
        personal = _submit(client, owner.api_key, params=special_params)
        _cancel(client, owner.api_key, personal)

        _assert_refused(through_key, 400, "SpecialFieldNeedsSpecialUser")
        assert personal.status_code == 202, personal.get_data(as_text=True)

    @pytest.mark.parametrize("role", ["special", "service"])
    def test_the_special_and_service_roles_cannot_be_granted(self, app: Flask, client: FlaskClient, funded, role: str) -> None:
        """An owner who holds the role still cannot grant it, when creating a key or when updating one."""
        owner = funded()
        _set_roles(app, owner.id, special=True, service=True)
        key_id = _create_key(client, owner)

        created = client.put("/api/v2/sharedkeys", json={"kudos": 10, "roles": [role]}, headers=_headers(owner.api_key))
        updated = _patch_key(client, owner, key_id, roles=[role])

        _assert_refused(created, 400, "InvalidSharedKeyPolicy")
        _assert_refused(updated, 400, "InvalidSharedKeyPolicy")

    def test_a_key_with_every_role_keeps_its_owners_allowances_and_nothing_more(self, app: Flask, client: FlaskClient, funded) -> None:
        """A grant applies only while the owner holds the role, so a key granted every role keeps the owner's
        allowances and does not gain a role that its owner lacks."""
        from horde.classes.base.user import UserSharedKey
        from horde.flask import db

        owner = funded(trusted=True)
        key_id = _create_key(client, owner)
        with app.app_context():
            db.session.get(UserSharedKey, uuid.UUID(key_id)).roles = ["trusted", "education", "special", "service"]
            db.session.commit()

        batched = _submit(client, key_id, body=BATCHED_REQUEST)
        _cancel(client, owner.api_key, batched)
        proxied = _submit(client, key_id, proxied_account="someone_else")

        assert batched.status_code == 202, batched.get_data(as_text=True)
        _assert_refused(proxied, 400, "OnlyServiceAccountProxy")
