"""Persistência PostgreSQL do histórico de disponibilidade."""

from collections.abc import Mapping, Sequence
from uuid import UUID

from sqlalchemy import Engine, Uuid, bindparam, text
from sqlalchemy.exc import SQLAlchemyError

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
from fall.persistence.types import UTCInstant


_INSERT_FOR_OWNER = text("""
    INSERT INTO resource_availability
        (id, connection_id, product, resource_type, state, source, observed_at, reason)
    SELECT :id, connection.id, :product, :resource_type, :state, :source, :observed_at, :reason
      FROM pluggy_connections AS connection
     WHERE connection.id = :connection_id AND connection.user_id = :user_id
 RETURNING id
""").bindparams(
    bindparam("id", type_=Uuid()),
    bindparam("connection_id", type_=Uuid()),
    bindparam("user_id", type_=Uuid()),
    bindparam("observed_at", type_=UTCInstant()),
)

_LIST_FOR_OWNER = text("""
    SELECT observation.id, observation.connection_id, observation.product,
           observation.resource_type, observation.state, observation.source,
           observation.observed_at, observation.reason
      FROM resource_availability AS observation
      JOIN pluggy_connections AS connection
        ON connection.id = observation.connection_id
     WHERE observation.connection_id = :connection_id
       AND connection.user_id = :user_id
     ORDER BY observation.observed_at, observation.id
""").bindparams(
    bindparam("connection_id", type_=Uuid()),
    bindparam("user_id", type_=Uuid()),
).columns(observed_at=UTCInstant())


def _observation_from_row(row: Mapping[str, object]) -> ResourceAvailabilityObservation:
    return ResourceAvailabilityObservation(
        id=row["id"],
        connection_id=row["connection_id"],
        product=AvailabilityProduct(row["product"]),
        resource_type=row["resource_type"],
        state=AvailabilityState(row["state"]),
        source=AvailabilitySource(row["source"]),
        observed_at=row["observed_at"],
        reason=None if row["reason"] is None else AvailabilityReason(row["reason"]),
    )


class PostgresResourceAvailabilityRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def append_for_owner(
        self,
        owner: OwnerScope,
        observations: Sequence[ResourceAvailabilityObservation],
    ) -> None:
        if not observations:
            return
        connection_id = observations[0].connection_id
        if any(observation.connection_id != connection_id for observation in observations):
            raise ValueError("Uma gravação deve pertencer a uma única conexão")

        failed = False
        try:
            with self._engine.begin() as database:
                for observation in observations:
                    inserted_id = database.execute(
                        _INSERT_FOR_OWNER,
                        {
                            "id": observation.id,
                            "connection_id": observation.connection_id,
                            "user_id": owner.user_id,
                            "product": observation.product.value,
                            "resource_type": observation.resource_type,
                            "state": observation.state.value,
                            "source": observation.source.value,
                            "observed_at": observation.observed_at,
                            "reason": None if observation.reason is None else observation.reason.value,
                        },
                    ).scalar_one_or_none()
                    if inserted_id is None:
                        raise AvailabilityConnectionNotFound()
        except AvailabilityConnectionNotFound:
            raise
        except SQLAlchemyError:
            failed = True

        if failed:
            raise AvailabilityPersistenceError(
                "Não foi possível registrar a disponibilidade da conexão."
            ) from None

    def list_for_owner(
        self, connection_id: UUID, owner: OwnerScope
    ) -> list[ResourceAvailabilityObservation]:
        failed = False
        rows = []
        try:
            with self._engine.connect() as database:
                rows = database.execute(
                    _LIST_FOR_OWNER,
                    {"connection_id": connection_id, "user_id": owner.user_id},
                ).mappings().all()
        except SQLAlchemyError:
            failed = True

        if failed:
            raise AvailabilityPersistenceError(
                "Não foi possível consultar a disponibilidade da conexão."
            ) from None
        return [_observation_from_row(row) for row in rows]
