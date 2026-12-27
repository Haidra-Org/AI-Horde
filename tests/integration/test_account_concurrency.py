# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Account concurrency at the generation and interrogation admission boundaries."""

import pytest
from flask.testing import FlaskClient

from horde.classes.base.user import User
from horde.database import functions as database


@pytest.mark.parametrize("anonymous", [False, True])
def test_generation_limit_counts_the_whole_batch(
    client: FlaskClient, request_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch, anonymous: bool
) -> None:
    """Only anonymous requests scope the waiting count to the requested models."""
    headers = {**request_headers, "apikey": "0000000000"} if anonymous else request_headers
    requested = ["Fustercluck"]

    def waiting(user: User, models: list[str] | None = None, request_type: str = "image") -> int:
        assert models == (requested if anonymous else None)
        return user.concurrency - 1

    monkeypatch.setattr(database, "count_waiting_requests", waiting)
    response = client.post(
        "/api/v2/generate/async",
        headers=headers,
        json={"prompt": "a balloon", "models": requested, "params": {"n": 2}},
    )
    assert response.status_code == 429, response.get_json()
    assert response.get_json()["rc"] == "TooManyPrompts"


def test_interrogation_allows_ten_forms_per_concurrency_slot(
    client: FlaskClient, request_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one form slot left, two forms exceed the advertised limit by one."""
    user = database.find_user_by_api_key(request_headers["apikey"])
    assert user is not None
    limit = user.concurrency * 10
    monkeypatch.setattr(database, "count_waiting_interrogations", lambda user: limit - 1)
    response = client.post(
        "/api/v2/interrogate/async",
        headers=request_headers,
        json={"forms": [{"name": "caption"}, {"name": "interrogation"}], "source_image": "unused"},
    )
    assert response.status_code == 429, response.get_json()
    assert response.get_json()["rc"] == "TooManyPrompts"
    assert f"({limit + 1}) exceeded user limit ({limit})" in response.get_json()["message"]
