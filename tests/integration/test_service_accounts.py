# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Exercise service accounts through the API: the proxy passkey, the forwarded address and ``proxied_account``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from tests.fixture_types import ApiUser, MakeApiUser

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
