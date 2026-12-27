# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from unittest.mock import Mock

import pytest

from tests import dependency_runtime
from tests.dependency_runtime import AUTO_DEPS_MODE, EXTERNAL_DEPS_MODE, HordeTestRuntime, configure_object_store


def _set_complete_object_store_env(monkeypatch) -> None:
    for name in ("KUDOS_ARCHIVE_ACCOUNT", "R2_EVIDENCE_ACCOUNT", "R2_PERMANENT_ACCOUNT", "SHARED_AWS_ACCESS_ID", "SHARED_AWS_ACCESS_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-id")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("R2_TRANSIENT_ACCOUNT", "http://127.0.0.1:1")


def test_external_storage_only_needs_the_delivery_endpoint_and_credentials(monkeypatch) -> None:
    _set_complete_object_store_env(monkeypatch)
    monkeypatch.setenv("R2_TRANSIENT_ACCOUNT", "https://store.example")
    monkeypatch.setattr(dependency_runtime, "object_store_endpoint_reachable", lambda endpoint: True)
    runtime = HordeTestRuntime(deps_mode=EXTERNAL_DEPS_MODE, needs_object_store=True)
    configure_object_store(runtime)
    assert runtime.object_store_available


@pytest.mark.parametrize("account", ["R2_TRANSIENT_ACCOUNT", "R2_EVIDENCE_ACCOUNT", "KUDOS_ARCHIVE_ACCOUNT"])
def test_auto_storage_ignores_remote_credentials(monkeypatch, account: str) -> None:
    _set_complete_object_store_env(monkeypatch)
    monkeypatch.setenv(account, "https://store.example")
    monkeypatch.setattr(dependency_runtime, "object_store_endpoint_reachable", lambda endpoint: True)
    started = []
    monkeypatch.setattr(dependency_runtime, "start_managed_object_store", started.append)
    runtime = HordeTestRuntime(deps_mode=AUTO_DEPS_MODE, needs_object_store=True)
    configure_object_store(runtime)
    assert started == [runtime]


def test_archive_cleanup_only_deletes_its_own_objects_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from horde.kudos_archive import ARCHIVE_PREFIX_ENV, ARCHIVE_REQUIRED_ENV

    for key in ARCHIVE_REQUIRED_ENV:
        monkeypatch.setenv(key, "fake")
    monkeypatch.setenv(ARCHIVE_PREFIX_ENV, "deployment")
    client = Mock()
    monkeypatch.setattr("boto3.client", Mock(return_value=client))
    listing = client.get_paginator.return_value.paginate
    client.delete_objects.return_value = {}

    with pytest.raises(RuntimeError, match="interrupted"):
        with dependency_runtime.isolated_archive() as archive:
            assert archive.prefix.startswith("deployment/pytest/")
            owned = {"Key": f"{archive.prefix}currency/export"}
            foreign = {"Key": "deployment/currency/export"}
            listing.return_value = [{"Contents": [foreign]}, {"Contents": [owned, foreign]}]
            raise RuntimeError("interrupted")

    listing.assert_called_once_with(Bucket=archive.bucket, Prefix=archive.prefix)
    client.delete_objects.assert_called_once_with(Bucket=archive.bucket, Delete={"Objects": [owned]})


def test_auto_object_store_falls_back_when_complete_env_is_unreachable(monkeypatch) -> None:
    _set_complete_object_store_env(monkeypatch)
    monkeypatch.setattr(dependency_runtime, "object_store_endpoint_reachable", lambda endpoint: False)

    started = False

    def fake_start_managed_object_store(runtime: HordeTestRuntime) -> None:
        nonlocal started
        started = True
        runtime.object_store_available = True
        runtime.set_env("R2_TRANSIENT_ACCOUNT", "http://127.0.0.1:3900")

    monkeypatch.setattr(dependency_runtime, "start_managed_object_store", fake_start_managed_object_store)

    runtime = HordeTestRuntime(deps_mode=AUTO_DEPS_MODE, needs_object_store=True)
    configure_object_store(runtime)

    assert started is True
    assert runtime.object_store_available is True
    assert runtime.object_store_skip_reason is None


def test_external_object_store_reports_unreachable_complete_env(monkeypatch) -> None:
    _set_complete_object_store_env(monkeypatch)
    monkeypatch.setattr(dependency_runtime, "object_store_endpoint_reachable", lambda endpoint: False)

    runtime = HordeTestRuntime(deps_mode=EXTERNAL_DEPS_MODE, needs_object_store=True)
    configure_object_store(runtime)

    assert runtime.object_store_available is False
    assert runtime.object_store_skip_reason is not None
    assert "cannot reach R2_TRANSIENT_ACCOUNT" in runtime.object_store_skip_reason
