"""Caso de uso para observar a cobertura Pluggy de uma conexão ativa."""

from uuid import UUID, uuid4

from fall.application.connection_reads import read_from_active_connection
from fall.application.connections import ConnectionRepository
from fall.application.ownership import OwnerScope
from fall.application.ports import Clock
from fall.application.resource_availability import (
    ProviderAvailabilityReader,
    ResourceAvailabilityObservation,
    ResourceAvailabilityRepository,
)
from fall.domain.time import as_utc


def observe_resource_availability_for_owner(
    connection_id: UUID,
    owner: OwnerScope,
    *,
    availability_reader: ProviderAvailabilityReader,
    connections: ConnectionRepository,
    availability: ResourceAvailabilityRepository,
    clock: Clock,
) -> list[ResourceAvailabilityObservation]:
    """Lê evidências já coletadas, aplica a guarda e acrescenta a observação."""
    evidence = read_from_active_connection(
        connection_id,
        owner,
        connections=connections,
        read=lambda connection: availability_reader.get_resource_availability(
            connection.external_item_id
        ),
    )
    observed_at = as_utc(clock.now())
    observations = [
        ResourceAvailabilityObservation(
            id=uuid4(),
            connection_id=connection_id,
            product=item.product,
            state=item.state,
            source=item.source,
            observed_at=observed_at,
            resource_type=item.resource_type,
            reason=item.reason,
        )
        for item in evidence
    ]
    availability.append_for_owner(owner, observations)
    return observations
