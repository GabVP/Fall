"""Persistência da associação e restrições PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event, text

from fall.application.connections import (
    ConnectionAlreadyAssociated,
    ConnectionEnvironment,
    ConnectionPersistenceError,
    ConnectionStatus,
    PluggyConnection,
)
from fall.application.ownership import OwnerScope
from fall.persistence.access import PostgresUserRepository
from fall.persistence.connections import PostgresConnectionRepository
from fall.persistence.database import create_database_engine


_NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
_PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$synthetic-salt$synthetic-hash"


@pytest.fixture
def connection_database(disposable_database, monkeypatch):
    monkeypatch.setenv("FALL_ENVIRONMENT", "test")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "head")
    engine = create_database_engine(disposable_database)
    try:
        yield engine
    finally:
        engine.dispose()


def _user(connection_database) -> UUID:
    user_id = uuid4()
    assert PostgresUserRepository(connection_database).create_active(
        user_id,
        login=f"synthetic-{user_id}",
        password_hash=_PASSWORD_HASH,
        created_at=_NOW,
    )
    return user_id


def _replace_active_user(connection_database, previous_user_id: UUID) -> UUID:
    with connection_database.begin() as database:
        database.execute(
            text("UPDATE users SET is_active = false WHERE id = :user_id"),
            {"user_id": previous_user_id},
        )
    return _user(connection_database)


def _connection(user_id: UUID, item_id: UUID, environment=ConnectionEnvironment.LIVE):
    return PluggyConnection(
        id=uuid4(),
        user_id=user_id,
        external_item_id=item_id,
        environment=environment,
        status=ConnectionStatus.ACTIVE,
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_association_persists_owner_environment_status_and_utc_times(connection_database) -> None:
    user_id = _user(connection_database)
    item_id = uuid4()
    repository = PostgresConnectionRepository(connection_database)

    repository.associate(_connection(user_id, item_id, ConnectionEnvironment.SANDBOX))

    with connection_database.connect() as database:
        saved = database.execute(
            text("SELECT * FROM pluggy_connections WHERE external_item_id = :item_id"),
            {"item_id": item_id},
        ).mappings().one()
    assert saved["user_id"] == user_id
    assert saved["external_item_id"] == item_id
    assert saved["pluggy_environment"] == "sandbox"
    assert saved["status"] == "active"
    assert saved["created_at"] == saved["updated_at"] == _NOW


def test_same_item_cannot_be_associated_twice_in_one_environment(connection_database) -> None:
    first_user = _user(connection_database)
    item_id = uuid4()
    repository = PostgresConnectionRepository(connection_database)
    repository.associate(_connection(first_user, item_id))
    second_user = _replace_active_user(connection_database, first_user)

    with pytest.raises(ConnectionAlreadyAssociated):
        repository.associate(_connection(second_user, item_id))

    with connection_database.connect() as database:
        saved = database.execute(
            text("SELECT user_id FROM pluggy_connections WHERE external_item_id = :item_id"),
            {"item_id": item_id},
        ).scalar_one()
    assert saved == first_user


def test_same_item_can_exist_in_a_distinct_pluggy_environment(connection_database) -> None:
    user_id = _user(connection_database)
    item_id = uuid4()
    repository = PostgresConnectionRepository(connection_database)
    repository.associate(_connection(user_id, item_id, ConnectionEnvironment.LIVE))
    repository.associate(_connection(user_id, item_id, ConnectionEnvironment.SANDBOX))

    with connection_database.connect() as database:
        assert database.scalar(
            text("SELECT count(*) FROM pluggy_connections WHERE external_item_id = :item_id"),
            {"item_id": item_id},
        ) == 2


def test_concurrent_associations_only_insert_one_item(connection_database) -> None:
    first_user = _user(connection_database)
    second_user = _replace_active_user(connection_database, first_user)
    owners = [first_user, second_user]
    item_id = uuid4()
    barrier = Barrier(2, timeout=10)

    def synchronize_checkout(_dbapi_connection, _connection_record, _proxy) -> None:
        barrier.wait()

    def associate(user_id: UUID) -> bool:
        try:
            PostgresConnectionRepository(connection_database).associate(
                _connection(user_id, item_id)
            )
        except ConnectionAlreadyAssociated:
            return False
        return True

    event.listen(connection_database, "checkout", synchronize_checkout)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(associate, owners))
    finally:
        event.remove(connection_database, "checkout", synchronize_checkout)

    assert sorted(results) == [False, True]
    with connection_database.connect() as database:
        assert database.scalar(
            text("SELECT count(*) FROM pluggy_connections WHERE external_item_id = :item_id"),
            {"item_id": item_id},
        ) == 1


def test_persistence_hides_foreign_key_failure(connection_database) -> None:
    connection = _connection(uuid4(), uuid4())

    with pytest.raises(ConnectionPersistenceError) as failure:
        PostgresConnectionRepository(connection_database).associate(connection)

    assert failure.value.__context__ is None


def test_queries_are_limited_to_the_requested_owner(connection_database) -> None:
    first_user = _user(connection_database)
    first_connection = _connection(first_user, uuid4())
    repository = PostgresConnectionRepository(connection_database)
    repository.associate(first_connection)
    second_user = _replace_active_user(connection_database, first_user)
    second_connection = _connection(second_user, uuid4())
    repository.associate(second_connection)

    assert repository.list_for_owner(OwnerScope(first_user)) == [first_connection]
    assert repository.list_for_owner(OwnerScope(second_user)) == [second_connection]
    assert repository.get_for_owner(first_connection.id, OwnerScope(first_user)) == first_connection
    assert repository.get_for_owner(first_connection.id, OwnerScope(second_user)) is None


def test_status_can_be_reversed_without_changing_connection_linkage(connection_database) -> None:
    user_id = _user(connection_database)
    original = _connection(user_id, uuid4(), ConnectionEnvironment.SANDBOX)
    repository = PostgresConnectionRepository(connection_database)
    repository.associate(original)
    owner = OwnerScope(user_id)
    suspended_at = _NOW + timedelta(hours=1)
    reactivated_at = _NOW + timedelta(hours=2)

    suspended = repository.set_status_for_owner(
        original.id, owner, ConnectionStatus.SUSPENDED, suspended_at
    )
    reactivated = repository.set_status_for_owner(
        original.id, owner, ConnectionStatus.ACTIVE, reactivated_at
    )

    assert suspended == PluggyConnection(
        id=original.id,
        user_id=original.user_id,
        external_item_id=original.external_item_id,
        environment=original.environment,
        status=ConnectionStatus.SUSPENDED,
        created_at=original.created_at,
        updated_at=suspended_at,
    )
    assert reactivated == PluggyConnection(
        id=original.id,
        user_id=original.user_id,
        external_item_id=original.external_item_id,
        environment=original.environment,
        status=ConnectionStatus.ACTIVE,
        created_at=original.created_at,
        updated_at=reactivated_at,
    )
    with connection_database.connect() as database:
        saved = database.execute(
            text("SELECT * FROM pluggy_connections WHERE id = :connection_id"),
            {"connection_id": original.id},
        ).mappings().one()
    assert saved["user_id"] == original.user_id
    assert saved["external_item_id"] == original.external_item_id
    assert saved["pluggy_environment"] == "sandbox"
    assert saved["status"] == "active"
    assert saved["created_at"] == original.created_at
    assert saved["updated_at"] == reactivated_at


def test_status_update_hides_foreign_owner_and_keeps_noop_timestamp(connection_database) -> None:
    owner_id = _user(connection_database)
    owner_connection = _connection(owner_id, uuid4())
    repository = PostgresConnectionRepository(connection_database)
    repository.associate(owner_connection)
    other_user_id = _replace_active_user(connection_database, owner_id)

    assert (
        repository.set_status_for_owner(
            owner_connection.id,
            OwnerScope(other_user_id),
            ConnectionStatus.SUSPENDED,
            _NOW + timedelta(hours=1),
        )
        is None
    )
    unchanged = repository.set_status_for_owner(
        owner_connection.id,
        OwnerScope(owner_id),
        ConnectionStatus.ACTIVE,
        _NOW + timedelta(hours=2),
    )

    assert unchanged == owner_connection
