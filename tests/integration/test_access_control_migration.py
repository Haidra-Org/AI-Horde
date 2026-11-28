# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Verify that the 6.1.0 migration keeps existing shared keys working, can be run again, and matches the ORM models."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy
import sqlparse

from tests.dependency_runtime import create_schema, drop_schema, new_test_schema_name

MIGRATION_PATH = Path(__file__).resolve().parents[2] / "sql_statements" / "6.1.0.txt"
"""The production migration for shared key policies and account links."""
USERS_STUB = "CREATE TABLE users (id INTEGER PRIMARY KEY)"
"""The table referenced by the new tables."""
USER_ROLES_STUBS = (
    "CREATE TYPE userroletypes AS ENUM "
    "('MODERATOR', 'TRUSTED', 'FLAGGED', 'CUSTOMIZER', 'VPN', 'SPECIAL', 'SERVICE', 'EDUCATION', 'DELETED')",
    "CREATE TABLE user_roles (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE, "
    "user_role userroletypes NOT NULL, value BOOLEAN NOT NULL, CONSTRAINT user_id_role UNIQUE (user_id, user_role))",
)
"""The account roles read by the backfill of existing keys' roles. The enum labels are the member names."""
SHAREDKEYS_STUB = (
    "CREATE TABLE user_sharedkeys (id UUID PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE, "
    "kudos BIGINT NOT NULL, created TIMESTAMP NOT NULL, expiry TIMESTAMP, name VARCHAR(255), utilized BIGINT NOT NULL, "
    "max_image_pixels INTEGER NOT NULL, max_image_steps INTEGER NOT NULL, max_text_tokens INTEGER NOT NULL)"
)
"""The columns of ``user_sharedkeys`` before 6.1.0."""
EXISTING_KEY_ID = "00000000-0000-0000-0000-0000000000aa"
"""A key that existed before the migration, owned by a trusted account."""
OTHER_KEY_ID = "00000000-0000-0000-0000-0000000000bb"
"""A key that existed before the migration, owned by a service account whose trusted role was removed."""
EVERY_SCOPE = ["image_generation", "text_generation"]
"""The scopes of every key that existed before the migration, and of a new key."""
NEW_TABLES = ("ip_subject_account_links",)
"""The tables created by the migration."""
NEW_SHAREDKEY_COLUMNS = (
    "scopes",
    "roles",
    "allowed_models",
    "max_concurrency",
    "allowed_networks",
    "allowed_workers",
    "status",
    "status_reason",
    "status_changed",
)
"""The columns added to ``user_sharedkeys`` by the migration."""
ABSENT = "<absent>"


def _schema_engine(pg_dsn: str, schema_name: str) -> sqlalchemy.Engine:
    return sqlalchemy.create_engine(
        pg_dsn,
        isolation_level="AUTOCOMMIT",
        connect_args={"options": f"-c search_path={schema_name}"},
    )


def _create_pre_migration_tables(connection: sqlalchemy.Connection) -> None:
    for statement in (USERS_STUB, *USER_ROLES_STUBS, SHAREDKEYS_STUB):
        connection.execute(sqlalchemy.text(statement))


def _apply_migration(connection: sqlalchemy.Connection) -> None:
    for statement in sqlparse.split(MIGRATION_PATH.read_text()):
        connection.execute(sqlalchemy.text(statement))


@pytest.fixture
def migrated_schema(pg_dsn: str) -> Iterator[sqlalchemy.Connection]:
    """Yield a connection to a schema holding pre-6.1.0 tables and two existing keys, with the migration applied twice.

    Account 1 holds the trusted role. Account 2 holds the service role and a trusted role row set to false.
    """
    schema_name = new_test_schema_name("horde_access_migration")
    create_schema(pg_dsn, schema_name)
    engine = _schema_engine(pg_dsn, schema_name)
    try:
        with engine.connect() as connection:
            _create_pre_migration_tables(connection)
            connection.execute(sqlalchemy.text("INSERT INTO users (id) VALUES (1), (2)"))
            connection.execute(
                sqlalchemy.text(
                    "INSERT INTO user_roles (user_id, user_role, value) VALUES (1, 'TRUSTED', true), (2, 'TRUSTED', false), "
                    "(2, 'SERVICE', true)",
                ),
            )
            connection.execute(
                sqlalchemy.text(
                    f"INSERT INTO user_sharedkeys VALUES ('{EXISTING_KEY_ID}', 1, 100, now(), NULL, 'old key', 0, -1, -1, -1), "
                    f"('{OTHER_KEY_ID}', 2, 100, now(), NULL, 'other key', 0, -1, -1, -1)",
                ),
            )
            for _ in range(2):
                _apply_migration(connection)
            yield connection
    finally:
        engine.dispose()
        drop_schema(pg_dsn, schema_name)


def _scopes_and_roles_of(connection: sqlalchemy.Connection, sharedkey_id: str) -> tuple[Any, Any]:
    scopes, roles = connection.execute(
        sqlalchemy.text("SELECT scopes, roles FROM user_sharedkeys WHERE id = CAST(:sharedkey_id AS uuid)"),
        {"sharedkey_id": sharedkey_id},
    ).one()
    return scopes, roles


def test_a_trusted_owners_existing_key_keeps_working_with_every_scope_and_the_trusted_role(
    migrated_schema: sqlalchemy.Connection,
) -> None:
    """Keys in use on the day of the deploy must stay active and unlimited, and a trusted owner's key keeps the trusted
    allowances."""
    row = migrated_schema.execute(
        sqlalchemy.text(
            "SELECT scopes, roles, allowed_models, allowed_networks, allowed_workers, max_concurrency, status, status_reason "
            "FROM user_sharedkeys WHERE id = CAST(:sharedkey_id AS uuid)",
        ),
        {"sharedkey_id": EXISTING_KEY_ID},
    ).one()

    assert tuple(row) == (EVERY_SCOPE, ["trusted"], None, None, None, -1, "active", None)


def test_an_existing_key_of_an_owner_without_the_trusted_role_does_not_get_any_role(migrated_schema: sqlalchemy.Connection) -> None:
    """The migration grants only ``trusted``, and only for a trusted role row with a true value. The owner's other roles
    apply to the key only when the owner grants them."""
    assert _scopes_and_roles_of(migrated_schema, OTHER_KEY_ID) == (EVERY_SCOPE, [])


def test_a_key_created_after_the_migration_does_not_have_any_role(migrated_schema: sqlalchemy.Connection) -> None:
    """Handing out a new key shares only its kudos until the owner grants a role, whatever writes the row."""
    new_key_id = "00000000-0000-0000-0000-0000000000dd"
    migrated_schema.execute(
        sqlalchemy.text(
            "INSERT INTO user_sharedkeys (id, user_id, kudos, created, utilized, max_image_pixels, max_image_steps, max_text_tokens) "
            "VALUES (CAST(:sharedkey_id AS uuid), 2, 100, now(), 0, -1, -1, -1)",
        ),
        {"sharedkey_id": new_key_id},
    )

    assert _scopes_and_roles_of(migrated_schema, new_key_id) == (EVERY_SCOPE, [])


def test_running_the_migration_again_keeps_an_owner_role_list(migrated_schema: sqlalchemy.Connection) -> None:
    """An owner who removed the trusted grant from the migrated key after the deploy must keep the empty list if the
    migration runs again."""
    migrated_schema.execute(
        sqlalchemy.text("UPDATE user_sharedkeys SET roles = CAST(:roles AS jsonb) WHERE id = CAST(:sharedkey_id AS uuid)"),
        {"roles": "[]", "sharedkey_id": EXISTING_KEY_ID},
    )

    _apply_migration(migrated_schema)

    assert _scopes_and_roles_of(migrated_schema, EXISTING_KEY_ID) == (EVERY_SCOPE, [])


@dataclass
class _StubOwner:
    """Represents the account roles read by the request principal, without a database row."""

    id: int = 1
    trusted: bool = False
    education: bool = False
    special: bool = False
    moderator: bool = False
    service: bool = False

    def has_role(self, role_type: Any) -> bool:
        """Return whether the account holds the role, read from the field with the role's name."""
        return bool(getattr(self, role_type.value))


@dataclass
class _StoredRolesKey:
    """Represents a shared key with the role list read from the migrated row."""

    roles: list[str]

    def get_roles(self) -> list[Any]:
        from horde.enums import UserRoleTypes

        return [UserRoleTypes(role) for role in self.roles]


def test_an_existing_key_acts_with_the_trusted_role_and_not_with_the_service_role(migrated_schema: sqlalchemy.Connection) -> None:
    """A trusted owner's existing key acts with the trusted role after the deploy. A service account's existing key does
    not act with the service role, because the migration grants only ``trusted`` and a shared key cannot be granted
    the service role."""
    from horde.access_control import RequestPrincipal

    _, trusted_owner_roles = _scopes_and_roles_of(migrated_schema, EXISTING_KEY_ID)
    _, service_owner_roles = _scopes_and_roles_of(migrated_schema, OTHER_KEY_ID)
    trusted_principal = RequestPrincipal(user=_StubOwner(trusted=True), sharedkey=_StoredRolesKey(trusted_owner_roles))
    service_principal = RequestPrincipal(user=_StubOwner(id=2, service=True), sharedkey=_StoredRolesKey(service_owner_roles))

    assert trusted_principal.trusted
    assert not service_principal.service


def test_an_account_is_stored_once_per_network(migrated_schema: sqlalchemy.Connection) -> None:
    """Recording an account again on the same network updates its one row, which the upsert relies on."""
    migrated_schema.execute(sqlalchemy.text("INSERT INTO ip_subject_account_links (subject_key, user_id) VALUES ('k', 2)"))

    with pytest.raises(sqlalchemy.exc.IntegrityError):
        migrated_schema.execute(sqlalchemy.text("INSERT INTO ip_subject_account_links (subject_key, user_id) VALUES ('k', 2)"))


def test_deleting_an_account_removes_its_links(migrated_schema: sqlalchemy.Connection) -> None:
    """Links are personal data and are deleted with the account."""
    migrated_schema.execute(sqlalchemy.text("INSERT INTO ip_subject_account_links (subject_key, user_id) VALUES ('k', 2)"))

    migrated_schema.execute(sqlalchemy.text("DELETE FROM users WHERE id = 2"))

    assert migrated_schema.execute(sqlalchemy.text("SELECT count(*) FROM ip_subject_account_links")).scalar_one() == 0


def _catalog(connection: sqlalchemy.Connection, schema_name: str) -> dict[str, Any]:
    """Return the column attributes, constraints and indexes of the migrated tables and columns, as PostgreSQL renders them."""
    items: dict[str, Any] = {}
    for table in (*NEW_TABLES, "user_sharedkeys"):
        relation = {"table": table}
        for name, type_name, not_null, default in connection.execute(
            sqlalchemy.text(
                "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, pg_get_expr(d.adbin, d.adrelid) "
                "FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
                "WHERE a.attrelid = CAST(:table AS regclass) AND a.attnum > 0 AND NOT a.attisdropped",
            ),
            relation,
        ):
            if table == "user_sharedkeys" and name not in NEW_SHAREDKEY_COLUMNS:
                continue
            items[f"{table} column {name} type"] = type_name
            items[f"{table} column {name} not null"] = not_null
            items[f"{table} column {name} server default"] = default
        if table == "user_sharedkeys":
            continue
        for name, definition in connection.execute(
            sqlalchemy.text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = CAST(:table AS regclass)"),
            relation,
        ):
            items[f"{table} constraint {name}"] = definition.replace(f"{schema_name}.", "")
        for name, definition in connection.execute(
            sqlalchemy.text(
                "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE i.indrelid = CAST(:table AS regclass)",
            ),
            relation,
        ):
            items[f"{table} index {name}"] = definition.replace(f"{schema_name}.", "")
    return items


def test_orm_models_build_the_same_schema_as_the_migration(pg_dsn: str) -> None:
    """The behavior tests create their schema from the ORM models, and production uses the migration, so the two must match."""
    from horde.classes.base.account_link import IpSubjectAccountLink
    from horde.classes.base.user import UserSharedKey

    migration_schema = new_test_schema_name("horde_access_parity_sql")
    orm_schema = new_test_schema_name("horde_access_parity_orm")
    engines: list[sqlalchemy.Engine] = []
    for schema_name in (migration_schema, orm_schema):
        create_schema(pg_dsn, schema_name)
        engines.append(_schema_engine(pg_dsn, schema_name))
    migration_engine, orm_engine = engines
    try:
        with migration_engine.connect() as connection:
            _create_pre_migration_tables(connection)
            _apply_migration(connection)
            migration_catalog = _catalog(connection, migration_schema)
        with orm_engine.connect() as connection:
            connection.execute(sqlalchemy.text(USERS_STUB))
            for table in (
                UserSharedKey.__table__,
                IpSubjectAccountLink.__table__,
            ):
                table.create(connection)
            orm_catalog = _catalog(connection, orm_schema)
    finally:
        for engine in engines:
            engine.dispose()
        for schema_name in (migration_schema, orm_schema):
            drop_schema(pg_dsn, schema_name)

    assert any(" index " in item for item in migration_catalog), "the catalog query did not return any index"
    differences = [
        f"{item}: migration {migration_catalog.get(item, ABSENT)!r}, ORM {orm_catalog.get(item, ABSENT)!r}"
        for item in sorted(migration_catalog.keys() | orm_catalog.keys())
        if migration_catalog.get(item, ABSENT) != orm_catalog.get(item, ABSENT)
    ]
    assert not differences, "\n".join(differences)
