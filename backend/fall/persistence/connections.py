"""Persistência PostgreSQL de associações Pluggy verificadas."""

from sqlalchemy import Engine, bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from fall.application.connections import (
    ConnectionAlreadyAssociated,
    ConnectionPersistenceError,
    PluggyConnection,
)
from fall.persistence.types import UTCInstant


_ASSOCIATE = text("""
    INSERT INTO pluggy_connections
        (id, user_id, external_item_id, pluggy_environment, status, created_at, updated_at)
    VALUES
        (:id, :user_id, :external_item_id, :environment, :status, :created_at, :updated_at)
    ON CONFLICT ON CONSTRAINT uq_pluggy_connections_environment_item DO NOTHING
    RETURNING id
""").bindparams(
    bindparam("created_at", type_=UTCInstant()),
    bindparam("updated_at", type_=UTCInstant()),
)


class PostgresConnectionRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def associate(self, connection: PluggyConnection) -> None:
        failed = False
        inserted_id = None
        try:
            with self._engine.begin() as transaction:
                inserted_id = transaction.execute(
                    _ASSOCIATE,
                    {
                        "id": connection.id,
                        "user_id": connection.user_id,
                        "external_item_id": connection.external_item_id,
                        "environment": connection.environment.value,
                        "status": connection.status.value,
                        "created_at": connection.created_at,
                        "updated_at": connection.updated_at,
                    },
                ).scalar_one_or_none()
        except SQLAlchemyError:
            failed = True

        if failed:
            raise ConnectionPersistenceError("Não foi possível persistir a associação Pluggy.")

        if inserted_id is None:
            raise ConnectionAlreadyAssociated()
