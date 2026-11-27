# SPDX-FileCopyrightText: 2026 Tazlin <tazlin@haidra.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Semantic coverage for the worker-operations endpoints.

Covers the highest-traffic worker paths - pop, submit, and worker details/modify
- asserting *behaviour* (auth gating, the owner/moderator permission matrix,
state transitions, kudos accounting) rather than restating field plumbing. The
text product line is used because it needs no object storage, so a full
pop→submit cycle runs in-process.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from tests.fixture_types import ApiUser

TEXT_MODEL = "elinas/chronos-70b-v2"
AGENT = "aihorde_ci_client:1.0:(test)ci"


@pytest.fixture(autouse=True)
def _no_rate_limit():
    """Disable Flask-Limiter for these tests so the per-endpoint limits
    (e.g. 30/min on worker PUT) don't turn into spurious 429s under a fast suite."""
    from horde.limiter import limiter

    previous = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = previous


def _headers(api_key: str) -> dict[str, str]:
    return {"apikey": api_key, "Client-Agent": AGENT}


def _expire_caches() -> None:
    """Flush the (fake) redis caches to simulate the 30s worker/user cache TTL
    elapsing, so a read-after-write reflects committed DB state rather than a
    cached snapshot taken before the mutation."""
    from horde import horde_redis as horde_redis_module

    redis_conn = horde_redis_module.horde_redis
    seen: dict[int, object] = {}
    for client in [redis_conn.horde_r, redis_conn.horde_local_r, *redis_conn.all_horde_redis]:
        if client is not None:
            seen[id(client)] = client
    for client in seen.values():
        try:
            client.flushdb()
        except Exception:
            continue


def _pop_text(client, api_key: str, worker_name: str, models=(TEXT_MODEL,)):
    """Pop a text job, which registers + checks in the worker as a side effect."""
    payload = {
        "name": worker_name,
        "models": list(models),
        "bridge_agent": AGENT,
        "amount": 10,
        "max_context_length": 4096,
        "max_length": 512,
    }
    return client.post("/api/v2/generate/text/pop", json=payload, headers=_headers(api_key))


def _worker_id_by_name(client, api_key: str, worker_name: str) -> str:
    resp = client.get(f"/api/v2/workers/name/{worker_name}", headers=_headers(api_key))
    assert resp.status_code == 200, resp.get_data(as_text=True)
    return resp.get_json()["id"]


# --------------------------------------------------------------------------- #
# Pop auth + empty-horde semantics                                            #
# --------------------------------------------------------------------------- #


class TestPopAuth:
    def test_anonymous_worker_forbidden(self, client):
        resp = _pop_text(client, "0000000000", "anon worker")
        assert resp.status_code == 403
        assert resp.get_json()["rc"] == "AnonForbiddenWorker"

    def test_invalid_api_key_rejected(self, client):
        resp = _pop_text(client, "definitely-not-a-real-key", "ghost worker")
        assert resp.status_code == 401

    def test_empty_horde_returns_no_job_but_registers_worker(self, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        resp = _pop_text(client, owner.api_key, "Lonely Scribe")
        assert resp.status_code == 200
        body = resp.get_json()
        # No waiting prompts queued -> explicit "no job" shape, not an error.
        assert body["id"] is None
        assert body["ids"] == []
        # The worker was nonetheless created and is now discoverable by name.
        assert _worker_id_by_name(client, owner.api_key, "Lonely Scribe")


# --------------------------------------------------------------------------- #
# Concurrent worker registration                                              #
# --------------------------------------------------------------------------- #


def _store_worker(app, user_id: int, name: str, worker_kind: str = "text") -> None:
    """Commit a worker row directly, standing in for a concurrent pop that registered it."""
    from horde.classes.kobold.worker import TextWorker
    from horde.classes.stable.worker import ImageWorker
    from horde.flask import db

    worker_class = {"text": TextWorker, "image": ImageWorker}[worker_kind]
    with app.app_context():
        db.session.add(worker_class(user_id=user_id, name=name))
        db.session.commit()


def _count_workers_named(app, name: str) -> int:
    from horde.classes.base.worker import WorkerTemplate
    from horde.flask import db

    with app.app_context():
        return db.session.query(WorkerTemplate).filter(WorkerTemplate.name == name).count()


def _hide_first_calls(monkeypatch, function_name: str, hidden_calls: int, hidden_result) -> None:
    """Make the first lookups of a pop miss a committed row, as they do when the row commits after them."""
    from horde.database import functions as database

    real_function = getattr(database, function_name)
    calls = {"count": 0}

    def _lookup(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] <= hidden_calls:
            return hidden_result
        return real_function(*args, **kwargs)

    monkeypatch.setattr(database, function_name, _lookup)


def _allow_untrusted_ip(monkeypatch) -> None:
    from horde.apis.v2 import base as api_base

    monkeypatch.setattr(api_base.CounterMeasures, "is_ip_safe", staticmethod(lambda ipaddr: True))


def _commit_worker_before_lock(monkeypatch, name: str) -> None:
    """Commit a worker for the popping user just before the pop takes the registration lock.

    This is the order of events when another pop by the same user registers while this one waits on the lock: the
    limits this pop checked before the lock did not count that worker.
    """
    from horde.classes.kobold.worker import TextWorker
    from horde.database import functions as database
    from horde.flask import db

    real_lock = database.acquire_worker_registration_lock

    def _lock_after_concurrent_registration(user_id):
        db.session.add(TextWorker(user_id=user_id, name=name))
        db.session.commit()
        real_lock(user_id)

    monkeypatch.setattr(database, "acquire_worker_registration_lock", _lock_after_concurrent_registration)


class TestPopWorkerRegistration:
    def test_sibling_registration_while_waiting_is_reused_at_the_limit(self, app, client, make_api_user, monkeypatch):
        owner = make_api_user(trusted=False, kudos=100)
        for index in range(3):
            _store_worker(app, owner.id, f"Sibling Scribe {index}")
        _allow_untrusted_ip(monkeypatch)
        _commit_worker_before_lock(monkeypatch, "Sibling Scribe 3")

        resp = _pop_text(client, owner.api_key, "Sibling Scribe 3")

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert _count_workers_named(app, "Sibling Scribe 3") == 1

    def test_insert_collision_with_another_users_worker_is_wrong_credentials(self, app, client, make_api_user, monkeypatch):
        owner = make_api_user(trusted=True, kudos=100)
        rival = make_api_user(trusted=True, kudos=100)
        _store_worker(app, rival.id, "Contested Scribe")
        _hide_first_calls(monkeypatch, "find_worker_by_name", hidden_calls=2, hidden_result=None)
        _hide_first_calls(monkeypatch, "worker_name_exists", hidden_calls=2, hidden_result=False)

        resp = _pop_text(client, owner.api_key, "Contested Scribe")

        assert resp.status_code == 403, resp.get_data(as_text=True)
        assert resp.get_json()["rc"] == "WrongCredentials"
        assert _count_workers_named(app, "Contested Scribe") == 1

    def test_insert_collision_with_another_worker_type_is_polymorphic_conflict(self, app, client, make_api_user, monkeypatch):
        owner = make_api_user(trusted=True, kudos=100)
        _store_worker(app, owner.id, "Painter Scribe", worker_kind="image")
        _hide_first_calls(monkeypatch, "worker_name_exists", hidden_calls=2, hidden_result=False)

        resp = _pop_text(client, owner.api_key, "Painter Scribe")

        assert resp.status_code == 400, resp.get_data(as_text=True)
        assert resp.get_json()["rc"] == "PolymorphicNameConflict"

    def test_worker_limit_counts_registrations_committed_while_waiting(self, app, client, make_api_user, monkeypatch):
        owner = make_api_user(trusted=False, kudos=100)
        for index in range(3):
            _store_worker(app, owner.id, f"Untrusted Scribe {index}")
        _allow_untrusted_ip(monkeypatch)
        _commit_worker_before_lock(monkeypatch, "Untrusted Scribe 3")

        resp = _pop_text(client, owner.api_key, "Untrusted Scribe 4")

        assert resp.status_code == 403, resp.get_data(as_text=True)
        assert resp.get_json()["rc"] == "TooManyWorkers"
        assert _count_workers_named(app, "Untrusted Scribe 4") == 0

    def test_worker_limit_counts_workers_of_every_type(self, app, client, make_api_user, monkeypatch):
        owner = make_api_user(trusted=False, kudos=100)
        for index in range(2):
            _store_worker(app, owner.id, f"Mixed Scribe {index}")
            _store_worker(app, owner.id, f"Mixed Painter {index}", worker_kind="image")
        _allow_untrusted_ip(monkeypatch)

        resp = _pop_text(client, owner.api_key, "Mixed Scribe 2")

        assert resp.status_code == 403, resp.get_data(as_text=True)
        assert resp.get_json()["rc"] == "TooManyWorkers"
        assert _count_workers_named(app, "Mixed Scribe 2") == 0

    def test_worker_limit_ignores_workers_of_other_users(self, app, client, make_api_user, monkeypatch):
        owner = make_api_user(trusted=False, kudos=100)
        rival = make_api_user(trusted=False, kudos=100)
        for index in range(4):
            _store_worker(app, rival.id, f"Rival Scribe {index}")
        _allow_untrusted_ip(monkeypatch)

        resp = _pop_text(client, owner.api_key, "Newcomer Scribe")

        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert _count_workers_named(app, "Newcomer Scribe") == 1

    def test_name_longer_than_the_column_is_rejected_before_lookup(self, app, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        long_name = "Verbose Scribe " + "x" * 100

        resp = _pop_text(client, owner.api_key, long_name)

        assert resp.status_code == 400, resp.get_data(as_text=True)
        assert resp.get_json()["rc"] == "TooLongWorkerName"
        assert _count_workers_named(app, long_name[:100]) == 0


def _stored_model_rows(app, worker_id: str) -> list[tuple[int, str]]:
    """Return the worker's model rows as (row id, model), in row order."""
    from horde.classes.base.worker import WorkerModel
    from horde.flask import db

    with app.app_context():
        return [(row.id, row.model) for row in db.session.query(WorkerModel).filter_by(worker_id=worker_id).order_by(WorkerModel.id)]


def _cache_model_list(worker_id: str, models: list[str]) -> None:
    """Store a model list in the worker's Redis model cache, like the copy left on a host by an earlier declaration."""
    import json

    from horde import horde_redis as horde_redis_module

    horde_redis_module.horde_redis.horde_r_setex(f"worker_{worker_id}_model_cache", timedelta(seconds=600), json.dumps(models))


class TestPopDeclarationAgainstStaleCache:
    """A pop compares its declared models with the stored rows, so a cached list that differs from them is ignored."""

    def test_a_declaration_matching_the_stale_cache_rewrites_the_rows(self, app, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        worker_name = f"stale-cache-{uuid.uuid4().hex[:8]}"
        cached_models = [TEXT_MODEL, f"koboldcpp/stale-probe-{uuid.uuid4().hex[:8]}"]
        assert _pop_text(client, owner.api_key, worker_name, models=[TEXT_MODEL]).status_code == 200
        worker_id = _worker_id_by_name(client, owner.api_key, worker_name)
        _cache_model_list(worker_id, cached_models)

        assert _pop_text(client, owner.api_key, worker_name, models=cached_models).status_code == 200

        assert sorted(model for _, model in _stored_model_rows(app, worker_id)) == sorted(cached_models)

    def test_a_declaration_matching_the_rows_leaves_them_unchanged(self, app, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        worker_name = f"stale-cache-{uuid.uuid4().hex[:8]}"
        assert _pop_text(client, owner.api_key, worker_name, models=[TEXT_MODEL]).status_code == 200
        worker_id = _worker_id_by_name(client, owner.api_key, worker_name)
        rows_before = _stored_model_rows(app, worker_id)
        _cache_model_list(worker_id, [TEXT_MODEL, f"koboldcpp/stale-probe-{uuid.uuid4().hex[:8]}"])

        assert _pop_text(client, owner.api_key, worker_name, models=[TEXT_MODEL]).status_code == 200

        assert _stored_model_rows(app, worker_id) == rows_before


def _queue_text_request(client, api_key: str, prompt: str, **request_fields) -> str:
    """Queue a text request for trusted workers and return its id."""
    request_body = {
        "prompt": prompt,
        "trusted_workers": True,
        "validated_backends": False,
        "max_length": 80,
        "max_context_length": 1024,
        **request_fields,
    }
    response = client.post("/api/v2/generate/text/async", json=request_body, headers=_headers(api_key))
    assert response.status_code < 400, response.get_data(as_text=True)
    return response.get_json()["id"]


class TestPopJudgedWithItsOwnDeclaration:
    """A pop that changes its declaration is judged with the changed declaration on that same pop."""

    def test_a_pop_that_adds_a_model_receives_a_request_for_it(self, client, api_key, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        worker_name = f"declaration-{uuid.uuid4().hex[:8]}"
        added_model = f"koboldcpp/added-{uuid.uuid4().hex[:8]}"
        assert _pop_text(client, owner.api_key, worker_name, models=[TEXT_MODEL]).status_code == 200
        prompt = f"a prompt for the added model {uuid.uuid4().hex[:8]}"
        request_id = _queue_text_request(client, api_key, prompt, models=[added_model])

        try:
            pop_response = _pop_text(client, owner.api_key, worker_name, models=[TEXT_MODEL, added_model])

            assert pop_response.status_code == 200, pop_response.get_data(as_text=True)
            assert (pop_response.get_json()["payload"] or {}).get("prompt") == prompt, pop_response.get_json()
        finally:
            client.delete(f"/api/v2/generate/text/status/{request_id}", headers=_headers(api_key))


# --------------------------------------------------------------------------- #
# Worker details + modify permission matrix                                   #
# --------------------------------------------------------------------------- #


class TestWorkerDetails:
    def test_unknown_worker_id_404(self, client, api_key):
        resp = client.get("/api/v2/workers/00000000-0000-0000-0000-000000000000", headers=_headers(api_key))
        assert resp.status_code == 404
        assert resp.get_json()["rc"] == "WorkerNotFound"

    OWNER_FIELDS = ("owner", "messages", "ipaddr", "contact")
    """Fields that the owner's key and a moderator's key add to a worker that is not public."""
    MODERATOR_FIELDS = ("paused", "suspicious")
    """Fields that only a moderator's key adds."""

    @staticmethod
    def _register_private_worker(client, make_api_user) -> tuple[ApiUser, str, str]:
        """Register a worker for a new account that has a contact and has not made its workers public.

        The details response omits null fields, so the account sets a contact to make ``contact`` observable.

        Returns:
            The owning account, the worker's name and the worker's ID.
        """
        owner = make_api_user(trusted=True, kudos=100)
        contact_response = client.put(f"/api/v2/users/{owner.id}", json={"contact": "owner@example.com"}, headers=_headers(owner.api_key))
        assert contact_response.status_code == 200, contact_response.get_data(as_text=True)
        worker_name = f"Private Worker {uuid.uuid4().hex[:8]}"
        assert _pop_text(client, owner.api_key, worker_name).status_code == 200
        worker_id = _worker_id_by_name(client, owner.api_key, worker_name)
        _expire_caches()
        return owner, worker_name, worker_id

    @staticmethod
    def _anonymous_details(client, path: str) -> dict:
        response = client.get(path, headers={"Client-Agent": AGENT})
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    @staticmethod
    def _keyed_details(client, path: str, api_key: str) -> dict:
        response = client.get(path, headers=_headers(api_key))
        assert response.status_code == 200, response.get_data(as_text=True)
        return response.get_json()

    def test_owner_key_returns_owner_fields_without_moderator_fields(self, client, make_api_user):
        """The owner's key shows the owner fields of a worker that is not public, but not the moderator fields."""
        owner, _, worker_id = self._register_private_worker(client, make_api_user)

        details = self._keyed_details(client, f"/api/v2/workers/{worker_id}", owner.api_key)

        for field in self.OWNER_FIELDS:
            assert field in details, field
        for field in self.MODERATOR_FIELDS:
            assert field not in details, field
        assert details["owner"] == owner.alias
        assert details["contact"] == "owner@example.com"

    def test_owner_key_returns_owner_fields_by_worker_name(self, client, make_api_user):
        """The lookup by name gives the owner's key the same owner fields as the lookup by ID."""
        owner, worker_name, _ = self._register_private_worker(client, make_api_user)

        details = self._keyed_details(client, f"/api/v2/workers/name/{worker_name}", owner.api_key)

        for field in self.OWNER_FIELDS:
            assert field in details, field
        for field in self.MODERATOR_FIELDS:
            assert field not in details, field

    def test_other_account_key_returns_public_fields_only(self, client, make_api_user):
        """Another account's key gets the public row, even right after the owner's read cached the owner row."""
        owner, _, worker_id = self._register_private_worker(client, make_api_user)
        stranger = make_api_user(trusted=True, kudos=100)
        path = f"/api/v2/workers/{worker_id}"

        self._keyed_details(client, path, owner.api_key)
        details = self._keyed_details(client, path, stranger.api_key)

        for field in (*self.OWNER_FIELDS, *self.MODERATOR_FIELDS):
            assert field not in details, field

    def test_anonymous_read_after_owner_read_returns_public_fields(self, client, make_api_user):
        """An anonymous read inside the cache lifetime of the owner row still gets the public row."""
        owner, _, worker_id = self._register_private_worker(client, make_api_user)
        path = f"/api/v2/workers/{worker_id}"

        self._keyed_details(client, path, owner.api_key)
        details = self._anonymous_details(client, path)

        for field in (*self.OWNER_FIELDS, *self.MODERATOR_FIELDS):
            assert field not in details, field

    def test_owner_read_after_anonymous_read_returns_owner_fields(self, client, make_api_user):
        """The owner's read inside the cache lifetime of the public row still gets the owner row."""
        owner, _, worker_id = self._register_private_worker(client, make_api_user)
        path = f"/api/v2/workers/{worker_id}"

        self._anonymous_details(client, path)
        details = self._keyed_details(client, path, owner.api_key)

        for field in self.OWNER_FIELDS:
            assert field in details, field

    def test_moderator_key_returns_moderator_fields(self, client, make_api_user, api_key):
        """A moderator's key on another account's worker gets the owner fields and the moderator fields."""
        owner, _, worker_id = self._register_private_worker(client, make_api_user)
        path = f"/api/v2/workers/{worker_id}"

        self._keyed_details(client, path, owner.api_key)
        details = self._keyed_details(client, path, api_key)

        for field in (*self.OWNER_FIELDS, *self.MODERATOR_FIELDS):
            assert field in details, field

    def test_anonymous_read_does_not_look_up_accounts_or_ownership(self, client, make_api_user, assert_query_count, monkeypatch):
        """An anonymous read reads only the public cache entry, and runs no SQL when that entry is cached.

        On a cache miss it loads the worker but does not look up an account or the worker's owner, since only a keyed
        request can be the owner's.
        """
        from horde.horde_redis import horde_redis

        _, _, worker_id = self._register_private_worker(client, make_api_user)
        path = f"/api/v2/workers/{worker_id}"
        redis_keys_read: list[str] = []
        original_get = horde_redis.horde_r_get

        def _recording_get(key):
            redis_keys_read.append(key)
            return original_get(key)

        monkeypatch.setattr(horde_redis, "horde_r_get", _recording_get)

        with assert_query_count() as cold_queries:
            self._anonymous_details(client, path)
        cold_origins = [frame for recorded in cold_queries.recorded_statements for frame in recorded.origin]
        assert not [frame for frame in cold_origins if "find_worker_owner_id" in frame or "find_user_by_api_key" in frame]
        assert redis_keys_read == [f"cached_worker_{worker_id}"]

        redis_keys_read.clear()
        with assert_query_count() as warm_queries:
            self._anonymous_details(client, path)
        assert len(warm_queries) == 0, warm_queries.describe()
        assert redis_keys_read == [f"cached_worker_{worker_id}"]


class TestWorkerModify:
    def test_owner_can_toggle_maintenance(self, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        _pop_text(client, owner.api_key, "Maint Worker")
        wid = _worker_id_by_name(client, owner.api_key, "Maint Worker")

        resp = client.put(f"/api/v2/workers/{wid}", json={"maintenance": True}, headers=_headers(owner.api_key))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["maintenance"] is True

        # Semantic: the state actually persisted, observable on a fresh (cache-expired) read.
        _expire_caches()
        details = client.get(f"/api/v2/workers/{wid}", headers=_headers(owner.api_key)).get_json()
        assert details["maintenance_mode"] is True

    def test_non_owner_non_mod_cannot_set_maintenance(self, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        _pop_text(client, owner.api_key, "Owned Worker")
        wid = _worker_id_by_name(client, owner.api_key, "Owned Worker")

        stranger = make_api_user(trusted=True, kudos=100)
        resp = client.put(f"/api/v2/workers/{wid}", json={"maintenance": True}, headers=_headers(stranger.api_key))
        assert resp.status_code == 403
        assert resp.get_json()["rc"] == "NotOwner"

    def test_pause_requires_moderator_not_just_owner(self, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)  # owner but NOT a moderator
        _pop_text(client, owner.api_key, "Pause Worker")
        wid = _worker_id_by_name(client, owner.api_key, "Pause Worker")

        resp = client.put(f"/api/v2/workers/{wid}", json={"paused": True}, headers=_headers(owner.api_key))
        assert resp.status_code == 403
        assert resp.get_json()["rc"] == "NotModerator"

    def test_moderator_can_pause_any_worker(self, client, make_api_user, api_key):
        owner = make_api_user(trusted=True, kudos=100)
        _pop_text(client, owner.api_key, "Mod Pause Worker")
        wid = _worker_id_by_name(client, owner.api_key, "Mod Pause Worker")

        # api_key fixture user is a moderator; pausing someone else's worker is allowed.
        resp = client.put(f"/api/v2/workers/{wid}", json={"paused": True}, headers=_headers(api_key))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["paused"] is True

    def test_empty_modify_is_rejected(self, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        _pop_text(client, owner.api_key, "NoOp Worker")
        wid = _worker_id_by_name(client, owner.api_key, "NoOp Worker")

        resp = client.put(f"/api/v2/workers/{wid}", json={}, headers=_headers(owner.api_key))
        assert resp.status_code == 400
        assert resp.get_json()["rc"] == "NoWorkerModSelected"


class TestWorkerDelete:
    def test_stranger_cannot_delete(self, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        _pop_text(client, owner.api_key, "Victim Worker")
        wid = _worker_id_by_name(client, owner.api_key, "Victim Worker")

        stranger = make_api_user(trusted=True, kudos=100)
        resp = client.delete(f"/api/v2/workers/{wid}", headers=_headers(stranger.api_key))
        assert resp.status_code == 403
        assert resp.get_json()["rc"] == "NotModerator"

    def test_owner_can_delete_and_worker_disappears(self, client, make_api_user):
        owner = make_api_user(trusted=True, kudos=100)
        _pop_text(client, owner.api_key, "Doomed Worker")
        wid = _worker_id_by_name(client, owner.api_key, "Doomed Worker")

        resp = client.delete(f"/api/v2/workers/{wid}", headers=_headers(owner.api_key))
        assert resp.status_code == 200, resp.get_data(as_text=True)
        assert resp.get_json()["deleted_name"] == "Doomed Worker"

        # Semantic: it is gone, not merely flagged (read past the details cache).
        _expire_caches()
        gone = client.get(f"/api/v2/workers/{wid}", headers=_headers(owner.api_key))
        assert gone.status_code == 404


# --------------------------------------------------------------------------- #
# Submit semantics (full pop -> submit cycle + negative paths)                #
# --------------------------------------------------------------------------- #


class TestSubmit:
    def test_invalid_job_id_rejected(self, client, make_api_user):
        worker_user = make_api_user(trusted=True, kudos=100)
        resp = client.post(
            "/api/v2/generate/text/submit",
            json={"id": "00000000-0000-0000-0000-000000000000", "generation": "hi", "state": "ok"},
            headers=_headers(worker_user.api_key),
        )
        assert resp.status_code == 404
        assert resp.get_json()["rc"] == "InvalidJobID"

    def test_full_cycle_awards_kudos_and_rejects_duplicate(self, client, api_key, make_api_user):
        # Requester (moderator fixture user, has kudos) queues a text request.
        async_dict = {
            "prompt": "a quiet test prompt",
            "trusted_workers": True,
            "validated_backends": False,
            "max_length": 80,
            "max_context_length": 1024,
            "models": [TEXT_MODEL],
        }
        async_resp = client.post("/api/v2/generate/text/async", json=async_dict, headers=_headers(api_key))
        assert async_resp.status_code < 400, async_resp.get_data(as_text=True)
        req_id = async_resp.get_json()["id"]

        # Worker pops the job.
        worker_user = make_api_user(trusted=True, kudos=100)
        pop_resp = _pop_text(client, worker_user.api_key, "Cycle Scribe")
        assert pop_resp.status_code == 200, pop_resp.get_data(as_text=True)
        job_id = pop_resp.get_json()["id"]
        assert job_id is not None, "worker should have received the queued job"

        # A *different* user cannot submit a job they did not pop.
        stranger = make_api_user(trusted=True, kudos=100)
        wrong = client.post(
            "/api/v2/generate/text/submit",
            json={"id": job_id, "generation": "stolen", "state": "ok"},
            headers=_headers(stranger.api_key),
        )
        assert wrong.status_code == 403
        assert wrong.get_json()["rc"] == "WrongCredentials"

        # The owning worker submits -> positive kudos reward.
        submit = client.post(
            "/api/v2/generate/text/submit",
            json={"id": job_id, "generation": "a generated answer", "state": "ok"},
            headers=_headers(worker_user.api_key),
        )
        assert submit.status_code == 200, submit.get_data(as_text=True)
        assert submit.get_json()["reward"] > 0

        # Re-submitting the same finished job is a duplicate, not a second reward.
        dup = client.post(
            "/api/v2/generate/text/submit",
            json={"id": job_id, "generation": "again", "state": "ok"},
            headers=_headers(worker_user.api_key),
        )
        assert dup.status_code == 400
        assert dup.get_json()["rc"] == "DuplicateGen"

        # Clean up the queued request.
        client.delete(f"/api/v2/generate/text/status/{req_id}", headers=_headers(api_key))


# --------------------------------------------------------------------------- #
# Worker IP blocks                                                            #
# --------------------------------------------------------------------------- #


class TestWorkerIPBlock:
    @pytest.mark.parametrize(
        ("worker_ipaddr", "timeout_key"),
        [
            ("198.51.100.40", "198.51.100.40"),
            ("::ffff:198.51.100.41", "198.51.100.41"),
            ("2001:db8:7:8::9", "ipblock_2001:db8:7:8::/64"),
        ],
    )
    def test_blocking_a_worker_times_out_its_ip_subject(
        self,
        client,
        app,
        api_key,
        make_api_user,
        monkeypatch,
        worker_ipaddr: str,
        timeout_key: str,
    ):
        """A worker IP block times out the worker's IP subject, and removing it clears that timeout.

        An IPv4-mapped address is the IPv4 client, so its IPv4 address is timed out; an IPv6 address blocks its /64.
        A job pop checks the worker's address as the request reported it, so that address reads as timed out.
        """
        import fakeredis

        from horde import countermeasures
        from horde.classes.kobold.worker import TextWorker
        from horde.flask import db

        timeouts = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(countermeasures, "ip_t_r", timeouts)
        monkeypatch.setattr(countermeasures, "ip_s_r", fakeredis.FakeStrictRedis())
        owner = make_api_user()
        with app.app_context():
            worker = TextWorker(user_id=owner.id, name=f"ci-blocked-worker-{owner.id}", max_context_length=4096, ipaddr=worker_ipaddr)
            db.session.add(worker)
            db.session.commit()
            worker_id = str(worker.id)
        url = f"/api/v2/operations/block_worker_ipaddr/{worker_id}"

        blocked = client.put(url, json={"days": 1}, headers=_headers(api_key))
        assert blocked.status_code == 200, blocked.get_data(as_text=True)
        assert timeouts.keys() == [timeout_key.encode()]
        assert countermeasures.CounterMeasures.retrieve_timeout(worker_ipaddr) > 0

        released = client.delete(url, headers=_headers(api_key))
        assert released.status_code == 200, released.get_data(as_text=True)
        assert timeouts.keys() == []
        assert countermeasures.CounterMeasures.retrieve_timeout(worker_ipaddr) == 0

    def test_a_worker_origin_that_is_not_an_address_is_not_blocked(self, client, app, api_key, make_api_user, monkeypatch):
        """A worker whose recorded origin is not an address has no IP subject, so neither route touches a timeout."""
        import fakeredis

        from horde import countermeasures
        from horde.classes.kobold.worker import TextWorker
        from horde.flask import db

        timeouts = fakeredis.FakeStrictRedis()
        monkeypatch.setattr(countermeasures, "ip_t_r", timeouts)
        monkeypatch.setattr(countermeasures, "ip_s_r", fakeredis.FakeStrictRedis())
        owner = make_api_user()
        with app.app_context():
            worker = TextWorker(user_id=owner.id, name=f"ci-unblockable-worker-{owner.id}", max_context_length=4096, ipaddr="unknown")
            db.session.add(worker)
            db.session.commit()
            worker_id = str(worker.id)
        url = f"/api/v2/operations/block_worker_ipaddr/{worker_id}"

        for response in (client.put(url, json={"days": 1}, headers=_headers(api_key)), client.delete(url, headers=_headers(api_key))):
            assert response.status_code == 200, response.get_data(as_text=True)
            assert timeouts.keys() == []
