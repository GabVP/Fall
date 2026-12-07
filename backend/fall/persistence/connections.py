"""Persistência PostgreSQL de associações Pluggy verificadas."""

from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from sqlalchemy import Engine, Uuid, bindparam, text
from sqlalchemy.exc import SQLAlchemyError

from fall.application.connections import (
    ConnectionAlreadyAssociated,
    ConnectionEnvironment,
    ConnectionPersistenceError,
    ConnectionStatus,
    PluggyConnection,
)
from fall.application.ownership import OwnerScope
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

_CONNECTION_COLUMNS = """
    id, user_id, external_item_id, pluggy_environment, status, created_at, updated_at
"""
_LIST_FOR_OWNER = text(f"""
    SELECT {_CONNECTION_COLUMNS}
      FROM pluggy_connections
     WHERE user_id = :user_id
     ORDER BY created_at DESC, id
""").bindparams(bindparam("user_id", type_=Uuid())).columns(
    created_at=UTCInstant(),
    updated_at=UTCInstant(),
)
_GET_FOR_OWNER = text(f"""
    SELECT {_CONNECTION_COLUMNS}
      FROM pluggy_connections
     WHERE id = :connection_id AND user_id = :user_id
""").bindparams(
    bindparam("connection_id", type_=Uuid()),
    bindparam("user_id", type_=Uuid()),
).columns(
    created_at=UTCInstant(),
    updated_at=UTCInstant(),
)
_SET_STATUS_FOR_OWNER = text(f"""
    UPDATE pluggy_connections
       SET status = CAST(:new_status AS VARCHAR(16)),
           updated_at = CASE
               WHEN status <> CAST(:new_status AS VARCHAR(16)) THEN :updated_at
               ELSE updated_at
           END
     WHERE id = :connection_id AND user_id = :user_id
 RETURNING {_CONNECTION_COLUMNS}
""").bindparams(
    bindparam("connection_id", type_=Uuid()),
    bindparam("user_id", type_=Uuid()),
    bindparam("updated_at", type_=UTCInstant()),
).columns(
    created_at=UTCInstant(),
    updated_at=UTCInstant(),
)


def _connection_from_row(row: Mapping[str, object]) -> PluggyConnection:
    return PluggyConnection(
        id=row["id"],
        user_id=row["user_id"],
        external_item_id=row["external_item_id"],
        environment=ConnectionEnvironment(row["pluggy_environment"]),
        status=ConnectionStatus(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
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

    def list_for_owner(self, owner: OwnerScope) -> list[PluggyConnection]:
        failed = False
        rows = []
        try:
            with self._engine.connect() as database:
                rows = database.execute(
                    _LIST_FOR_OWNER,
                    {"user_id": owner.user_id},
                ).mappings().all()
        except SQLAlchemyError:
            failed = True

        if failed:
            raise ConnectionPersistenceError("Não foi possível consultar as conexões.")
        return [_connection_from_row(row) for row in rows]

    def get_for_owner(
        self, connection_id: UUID, owner: OwnerScope
    ) -> PluggyConnection | None:
        failed = False
        row = None
        try:
            with self._engine.connect() as database:
                row = database.execute(
                    _GET_FOR_OWNER,
                    {"connection_id": connection_id, "user_id": owner.user_id},
                ).mappings().one_or_none()
        except SQLAlchemyError:
            failed = True

        if failed:
            raise ConnectionPersistenceError("Não foi possível consultar a conexão.")
        return None if row is None else _connection_from_row(row)

    def set_status_for_owner(
        self,
        connection_id: UUID,
        owner: OwnerScope,
        status: ConnectionStatus,
        updated_at: datetime,
    ) -> PluggyConnection | None:
        failed = False
        row = None
        try:
            with self._engine.begin() as database:
                row = database.execute(
                    _SET_STATUS_FOR_OWNER,
                    {
                        "connection_id": connection_id,
                        "user_id": owner.user_id,
                        "new_status": status.value,
                        "updated_at": updated_at,
                    },
                ).mappings().one_or_none()
        except SQLAlchemyError:
            failed = True

        if failed:
            raise ConnectionPersistenceError("Não foi possível atualizar a conexão.")
        return None if row is None else _connection_from_row(row)
