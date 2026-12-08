"""Caso de uso de disponibilidade com PostgreSQL real e porta Pluggy controlada."""

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config

from fall.application.connection_reads import ConnectionSuspended
from fall.application.connections import (
    ConnectionEnvironment,
    ConnectionNotFound,
    ConnectionStatus,
    PluggyConnection,
)
from fall.application.ownership import OwnerScope
from fall.application.resource_availability import (
    AvailabilityProduct,
    AvailabilityReason,
    AvailabilitySource,
    AvailabilityState,
    ProviderAvailabilityEvidence,
)
from fall.application.resource_availability_reads import observe_resource_availability_for_owner
from fall.persistence.access import PostgresUserRepository
from fall.persistence.connections import PostgresConnectionRepository
from fall.persistence.database import create_database_engine
from fall.persistence.resource_availability import PostgresResourceAvailabilityRepository


_NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
_PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$synthetic-salt$synthetic-hash"


@pytest.fixture
def availability_database(disposable_database, monkeypatch):
    # Ticket 03: o caso de uso persiste no PostgreSQL com migrações aplicadas.
    monkeypatch.setenv("FALL_ENVIRONMENT", "test")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "head")
    engine = create_database_engine(disposable_database)
    try:
        yield engine
    finally:
        engine.dispose()


class _Clock:
    def now(self) -> datetime:
        return _NOW


class _Provider:
    def __init__(self, evidence: tuple[ProviderAvailabilityEvidence, ...]) -> None:
        self.evidence = evidence
        self.item_ids = []

    def get_resource_availability(self, item_id):
        self.item_ids.append(item_id)
        return self.evidence


def _user(engine):
    user_id = uuid4()
    created = PostgresUserRepository(engine).create_active(
        user_id,
        login=f"availability-{user_id}",
        password_hash=_PASSWORD_HASH,
        created_at=_NOW,
    )
    assert created
    return user_id


def _connection(engine, user_id, *, status=ConnectionStatus.ACTIVE):
    connection = PluggyConnection(
        id=uuid4(),
        user_id=user_id,
        external_item_id=uuid4(),
        environment=ConnectionEnvironment.SANDBOX,
        status=status,
        created_at=_NOW,
        updated_at=_NOW,
    )
    PostgresConnectionRepository(engine).associate(connection)
    return connection


def _evidence() -> tuple[ProviderAvailabilityEvidence, ...]:
    return (
        ProviderAvailabilityEvidence(
            product=AvailabilityProduct.INVESTMENTS,
            state=AvailabilityState.FAILED,
            source=AvailabilitySource.PRODUCT_STATUS,
            reason=AvailabilityReason.COLLECTION_FAILED,
        ),
        ProviderAvailabilityEvidence(
            product=AvailabilityProduct.ACCOUNTS,
            state=AvailabilityState.AVAILABLE,
            source=AvailabilitySource.PRODUCT_COLLECTION,
        ),
    )


def test_active_connection_is_read_and_observation_history_is_appended(availability_database):
    # Ticket 03: leitura externa ativa persiste estado normalizado no histórico.
    user_id = _user(availability_database)
    connection = _connection(availability_database, user_id)
    provider = _Provider(_evidence())
    repository = PostgresResourceAvailabilityRepository(availability_database)
    connections = PostgresConnectionRepository(availability_database)
    owner = OwnerScope(user_id)

    observations = observe_resource_availability_for_owner(
        connection.id,
        owner,
        availability_reader=provider,
        connections=connections,
        availability=repository,
        clock=_Clock(),
    )

    assert provider.item_ids == [connection.external_item_id]
    assert len(observations) == 2
    assert all(observation.connection_id == connection.id for observation in observations)
    assert all(observation.observed_at == _NOW for observation in observations)
    stored = repository.list_for_owner(connection.id, owner)
    assert {observation.id: observation for observation in stored} == {
        observation.id: observation for observation in observations
    }


def test_suspended_connection_does_not_call_provider_or_append_observations(availability_database):
    # Ticket 03: suspensão local bloqueia qualquer leitura Pluggy do caso de uso.
    user_id = _user(availability_database)
    connection = _connection(availability_database, user_id, status=ConnectionStatus.SUSPENDED)
    provider = _Provider(_evidence())
    repository = PostgresResourceAvailabilityRepository(availability_database)

    with pytest.raises(ConnectionSuspended):
        observe_resource_availability_for_owner(
            connection.id,
            OwnerScope(user_id),
            availability_reader=provider,
            connections=PostgresConnectionRepository(availability_database),
            availability=repository,
            clock=_Clock(),
        )

    assert provider.item_ids == []
    assert repository.list_for_owner(connection.id, OwnerScope(user_id)) == []


def test_non_owner_cannot_trigger_provider_read(availability_database):
    # Ticket 03: escopo do proprietário é verificado antes de chamar o provedor.
    user_id = _user(availability_database)
    connection = _connection(availability_database, user_id)
    provider = _Provider(_evidence())
    repository = PostgresResourceAvailabilityRepository(availability_database)

    with pytest.raises(ConnectionNotFound):
        observe_resource_availability_for_owner(
            connection.id,
            OwnerScope(uuid4()),
            availability_reader=provider,
            connections=PostgresConnectionRepository(availability_database),
            availability=repository,
            clock=_Clock(),
        )

    assert provider.item_ids == []
    assert repository.list_for_owner(connection.id, OwnerScope(user_id)) == []
