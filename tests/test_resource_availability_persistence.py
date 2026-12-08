"""Persistencia e histórico de disponibilidade usando PostgreSQL real."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from fall.application.connections import (
    ConnectionEnvironment,
    ConnectionStatus,
    PluggyConnection,
)
from fall.application.ownership import OwnerScope
from fall.application.resource_availability import (
    AvailabilityConnectionNotFound,
    AvailabilityPersistenceError,
    AvailabilityProduct,
    AvailabilityReason,
    AvailabilitySource,
    AvailabilityState,
    ResourceAvailabilityObservation,
)
from fall.persistence.access import PostgresUserRepository
from fall.persistence.connections import PostgresConnectionRepository
from fall.persistence.database import create_database_engine
from fall.persistence.resource_availability import PostgresResourceAvailabilityRepository


_NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
_PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$synthetic-salt$synthetic-hash"


@pytest.fixture
def availability_database(disposable_database, monkeypatch):
    monkeypatch.setenv("FALL_ENVIRONMENT", "test")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "head")
    engine = create_database_engine(disposable_database)
    try:
        yield engine
    finally:
        engine.dispose()


def _create_connection(engine, user_id):
    connection = PluggyConnection(
        id=uuid4(),
        user_id=user_id,
        external_item_id=uuid4(),
        environment=ConnectionEnvironment.SANDBOX,
        status=ConnectionStatus.ACTIVE,
        created_at=_NOW,
        updated_at=_NOW,
    )
    PostgresConnectionRepository(engine).associate(connection)
    return connection


def _create_user(engine):
    user_id = uuid4()
    assert PostgresUserRepository(engine).create_active(
        user_id,
        login=f"synthetic-{user_id}",
        password_hash=_PASSWORD_HASH,
        created_at=_NOW,
    )
    return user_id


def _observation(
    connection_id,
    *,
    observed_at,
    state,
    source,
    reason=None,
    product=AvailabilityProduct.INVESTMENTS,
    resource_type="FUND",
):
    return ResourceAvailabilityObservation(
        id=uuid4(),
        connection_id=connection_id,
        product=product,
        resource_type=resource_type,
        state=state,
        source=source,
        observed_at=observed_at,
        reason=reason,
    )


def test_availability_observation_normalizes_time_and_rejects_unsafe_resource_type():
    # Ticket 03: fonte e instante são explícitos; IDs externos não são tipos de recurso.
    observation = _observation(
        uuid4(),
        observed_at=datetime(2026, 12, 7, 9, tzinfo=timezone(timedelta(hours=-3))),
        state=AvailabilityState.PENDING_AUTHORIZATION,
        source=AvailabilitySource.OPEN_FINANCE_RESOURCES,
        reason=AvailabilityReason.AUTHORIZATION_REQUIRED,
    )

    assert observation.observed_at == _NOW

    with pytest.raises(ValueError, match="Instantes exigem fuso explícito"):
        _observation(
            uuid4(),
            observed_at=datetime(2026, 12, 7, 12),
            state=AvailabilityState.NOT_COLLECTED,
            source=AvailabilitySource.NO_EVIDENCE,
        )

    with pytest.raises(ValueError, match="Tipo de recurso inválido"):
        ResourceAvailabilityObservation(
            id=uuid4(),
            connection_id=uuid4(),
            product=AvailabilityProduct.INVESTMENTS,
            resource_type="provider-resource-id-sentinel",
            state=AvailabilityState.NOT_COLLECTED,
            source=AvailabilitySource.NO_EVIDENCE,
            observed_at=_NOW,
        )

    with pytest.raises(ValueError, match="exige evidência de coleta"):
        _observation(
            uuid4(),
            observed_at=_NOW,
            state=AvailabilityState.AVAILABLE,
            source=AvailabilitySource.OPEN_FINANCE_RESOURCES,
        )


def test_availability_reason_must_match_state():
    # Ticket 03: motivo público conhecido precisa corresponder ao estado salvo.
    with pytest.raises(ValueError, match="Motivo incompatível"):
        _observation(
            uuid4(),
            observed_at=_NOW,
            state=AvailabilityState.FAILED,
            source=AvailabilitySource.ITEM_STATUS,
            reason=AvailabilityReason.AUTHORIZATION_REQUIRED,
        )


@pytest.mark.parametrize(
    ("product", "state", "source", "reason"),
    [
        (
            AvailabilityProduct.ACCOUNTS,
            AvailabilityState.AVAILABLE,
            AvailabilitySource.PRODUCT_COLLECTION,
            None,
        ),
        (
            AvailabilityProduct.TRANSACTIONS,
            AvailabilityState.NOT_PROVIDED,
            AvailabilitySource.OPEN_FINANCE_RESOURCES,
            AvailabilityReason.NOT_PROVIDED,
        ),
        (
            AvailabilityProduct.CREDIT_CARDS,
            AvailabilityState.PENDING_AUTHORIZATION,
            AvailabilitySource.OPEN_FINANCE_RESOURCES,
            AvailabilityReason.AUTHORIZATION_REQUIRED,
        ),
        (
            AvailabilityProduct.CREDIT_CARD_BILLS,
            AvailabilityState.TEMPORARILY_UNAVAILABLE,
            AvailabilitySource.OPEN_FINANCE_RESOURCES,
            AvailabilityReason.TEMPORARILY_UNAVAILABLE,
        ),
        (
            AvailabilityProduct.LOANS,
            AvailabilityState.NOT_COLLECTED,
            AvailabilitySource.NO_EVIDENCE,
            None,
        ),
        (
            AvailabilityProduct.INVESTMENTS,
            AvailabilityState.FAILED,
            AvailabilitySource.ITEM_STATUS,
            AvailabilityReason.COLLECTION_FAILED,
        ),
    ],
)
def test_postgres_round_trips_all_availability_states(
    availability_database, product, state, source, reason
):
    # Ticket 03: PostgreSQL persiste os seis estados, fonte, motivo e data observada.
    user_id = _create_user(availability_database)
    connection = _create_connection(availability_database, user_id)
    repository = PostgresResourceAvailabilityRepository(availability_database)
    observation = _observation(
        connection.id,
        observed_at=_NOW,
        state=state,
        source=source,
        reason=reason,
        product=product,
        resource_type=None if source is AvailabilitySource.NO_EVIDENCE else "FUND",
    )

    repository.append_for_owner(OwnerScope(user_id), [observation])

    assert repository.list_for_owner(connection.id, OwnerScope(user_id)) == [observation]


@pytest.mark.parametrize(
    ("product", "resource_type", "state", "source", "reason", "observed_at"),
    [
        ("invalid", None, "available", "product_collection", None, _NOW),
        ("accounts", "account", "available", "product_collection", None, _NOW),
        ("accounts", None, "unknown", "item_status", None, _NOW),
        ("accounts", None, "failed", "unknown", None, _NOW),
        ("accounts", None, "failed", "no_evidence", None, _NOW),
        ("accounts", None, "available", "open_finance_resources", None, _NOW),
        ("accounts", None, "failed", "item_status", "not_provided", _NOW),
        ("accounts", None, "failed", "item_status", None, None),
    ],
)
def test_postgres_constraints_reject_invalid_availability_rows(
    availability_database, product, resource_type, state, source, reason, observed_at
):
    # Ticket 03: constraints garantem vocabulário, evidência e instante observável.
    user_id = _create_user(availability_database)
    connection = _create_connection(availability_database, user_id)

    with pytest.raises(IntegrityError):
        with availability_database.begin() as database:
            database.execute(
                text("""
                    INSERT INTO resource_availability
                        (id, connection_id, product, resource_type, state, source,
                         observed_at, reason)
                    VALUES
                        (:id, :connection_id, :product, :resource_type, :state, :source,
                         :observed_at, :reason)
                """),
                {
                    "id": uuid4(),
                    "connection_id": connection.id,
                    "product": product,
                    "resource_type": resource_type,
                    "state": state,
                    "source": source,
                    "observed_at": observed_at,
                    "reason": reason,
                },
            )


def test_availability_observations_append_and_preserve_state_history(availability_database):
    # Ticket 03: falhas posteriores registram novo estado sem apagar o histórico.
    user_id = _create_user(availability_database)
    connection = _create_connection(availability_database, user_id)
    repository = PostgresResourceAvailabilityRepository(availability_database)
    owner = OwnerScope(user_id)
    first = _observation(
        connection.id,
        observed_at=_NOW,
        state=AvailabilityState.AVAILABLE,
        source=AvailabilitySource.PRODUCT_COLLECTION,
    )
    second = _observation(
        connection.id,
        observed_at=_NOW + timedelta(hours=1),
        state=AvailabilityState.FAILED,
        source=AvailabilitySource.ITEM_STATUS,
        reason=AvailabilityReason.COLLECTION_FAILED,
    )

    repository.append_for_owner(owner, [first])
    repository.append_for_owner(owner, [second])

    assert repository.list_for_owner(connection.id, owner) == [first, second]


def test_availability_observations_are_scoped_to_connection_owner(availability_database):
    # Ticket 03: leituras e gravações pertencem somente à conexão do proprietário.
    owner_id = _create_user(availability_database)
    connection = _create_connection(availability_database, owner_id)
    other_user_id = uuid4()
    repository = PostgresResourceAvailabilityRepository(availability_database)
    observation = _observation(
        connection.id,
        observed_at=_NOW,
        state=AvailabilityState.NOT_PROVIDED,
        source=AvailabilitySource.OPEN_FINANCE_RESOURCES,
        reason=AvailabilityReason.NOT_PROVIDED,
    )

    with pytest.raises(AvailabilityConnectionNotFound):
        repository.append_for_owner(OwnerScope(other_user_id), [observation])

    assert repository.list_for_owner(
        connection.id, OwnerScope(other_user_id)
    ) == []
    assert repository.list_for_owner(connection.id, OwnerScope(owner_id)) == []


@pytest.mark.parametrize("operation", ["append", "list"])
def test_persistence_errors_do_not_retain_database_context(operation):
    # Ticket 03: erros do PostgreSQL não expõem SQL ou detalhes internos.
    class BrokenEngine:
        def begin(self):
            raise SQLAlchemyError("database-sentinel")

        def connect(self):
            raise SQLAlchemyError("database-sentinel")

    repository = PostgresResourceAvailabilityRepository(BrokenEngine())
    observation = _observation(
        uuid4(),
        observed_at=_NOW,
        state=AvailabilityState.FAILED,
        source=AvailabilitySource.ITEM_STATUS,
        reason=AvailabilityReason.COLLECTION_FAILED,
    )

    with pytest.raises(AvailabilityPersistenceError) as failure:
        if operation == "append":
            repository.append_for_owner(OwnerScope(uuid4()), [observation])
        else:
            repository.list_for_owner(uuid4(), OwnerScope(uuid4()))

    assert failure.value.__context__ is None
    assert "database-sentinel" not in str(failure.value)
