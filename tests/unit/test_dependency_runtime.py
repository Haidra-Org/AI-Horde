# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from docker.context import ContextAPI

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


@pytest.mark.parametrize("strict", [False, True])
def test_missing_dependency_report(tmp_path: Path, strict: bool) -> None:
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        """import pytest

@pytest.mark.parametrize("case", [1, 2])
def test_database(pg_dsn, case):
    pass

def test_other():
    pytest.skip("unrelated")
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.conftest", "--test-deps=external", "-q", str(probe)],
        cwd=Path(__file__).resolve().parents[2],
        env={
            **os.environ,
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "POSTGRES_URL": "127.0.0.1:invalid/postgres",
            "PGUSER": "private-user",
            "PGPASSWORD": "private-password",
            dependency_runtime.REQUIRE_TEST_DEPS_ENV: str(int(strict)),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == int(strict), output
    assert "private-user" not in output
    assert "private-password" not in output
    if strict:
        assert "Postgres unreachable" in output
        assert "2 errors" in output
        assert "Missing test dependencies" not in output
    else:
        assert "Missing test dependencies (2 skipped)" in output
        assert output.count("[2] Postgres unreachable") == 1
        assert "3 skipped" in output


def test_failed_provisioning_reports_cause_without_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_start(runtime: HordeTestRuntime) -> None:
        raise RuntimeError("pull denied at https://user:token@registry.example/image with secret-value")

    monkeypatch.setenv("PGPASSWORD", "secret-value")
    monkeypatch.setattr(dependency_runtime, "postgres_reachable", lambda dsn: False)
    monkeypatch.setattr(dependency_runtime, "start_managed_postgres", fail_start)
    runtime = HordeTestRuntime("auto", False)
    dependency_runtime.configure_postgres(runtime)
    reason = runtime.postgres_skip_reason
    assert reason and "pull denied" in reason and dependency_runtime.TEST_POSTGRES_IMAGE in reason
    assert "secret-value" not in reason and "user:token" not in reason


def test_docker_permission_hint_is_specific_to_daemon_access() -> None:
    denied = PermissionError(13, "Permission denied")
    error = RuntimeError(f"Error while fetching server API version: {denied!r}")
    message = dependency_runtime.provisioning_error(error)
    assert "Permission denied" in message
    assert "DOCKER_HOST" in message
    assert "CONTRIBUTING.md#troubleshoot-docker-access" in message
    assert "DOCKER_HOST" not in dependency_runtime.provisioning_error(denied)


def test_local_docker_context_and_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"currentContext": "desktop", "credsStore": "available"}), encoding="utf-8")
    ContextAPI.create_context("desktop", host="unix:///tmp/desktop.sock")
    monkeypatch.setattr(dependency_runtime.shutil, "which", lambda name: name)
    runtime = HordeTestRuntime("auto", False)
    try:
        dependency_runtime.prepare_managed_docker_env(runtime)
        assert os.environ["DOCKER_HOST"] == "unix:///tmp/desktop.sock"
        assert os.environ["DOCKER_CONFIG"] == str(tmp_path)
    finally:
        runtime.close()
    assert "DOCKER_HOST" not in os.environ


def test_docker_host_override_and_missing_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/override.sock")
    monkeypatch.setenv("DOCKER_CONTEXT", "unused")
    original = {"credsStore": "missing", "credHelpers": {"ghcr.io": "working", "example.org": "missing"}}
    config = tmp_path / "config.json"
    config.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr(dependency_runtime.shutil, "which", lambda name: name if name == "docker-credential-working" else None)
    runtime = HordeTestRuntime("auto", False)
    try:
        dependency_runtime.prepare_managed_docker_env(runtime)
        assert os.environ["DOCKER_HOST"] == "unix:///tmp/override.sock"
        isolated = Path(os.environ["DOCKER_CONFIG"]) / "config.json"
        assert json.loads(isolated.read_text(encoding="utf-8")) == {"credHelpers": {"ghcr.io": "working"}}
    finally:
        runtime.close()
    assert os.environ["DOCKER_CONFIG"] == str(tmp_path)
    assert json.loads(config.read_text(encoding="utf-8")) == original
    assert not isolated.exists()
