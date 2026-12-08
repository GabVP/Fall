"""Consulta autenticada de disponibilidade por conexão."""

from math import ceil
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from fall.api.connection_dependencies import get_availability_repositories
from fall.api.connections import get_pluggy_adapter
from fall.api.ownership import authenticated_owner
from fall.api.resource_availability_schemas import (
    ResourceAvailabilityObservationResponse,
    ResourceAvailabilityResponse,
)
from fall.application.connection_reads import ConnectionSuspended
from fall.application.connections import ConnectionNotFound, ConnectionPersistenceError
from fall.application.resource_availability import (
    AvailabilityConnectionNotFound,
    AvailabilityPersistenceError,
    ProviderAvailabilityEvidence,
    ResourceAvailabilityObservation,
)
from fall.application.resource_availability_reads import (
    observe_resource_availability_for_owner,
)
from fall.integrations.clock import SystemClock
from fall.integrations.pluggy.errors import PluggyError, PluggyTransientError


router = APIRouter()


class _RequestAvailabilityReader:
    """Resolve the provider adapter only after the use case passes its guard."""

    def __init__(self, request: Request) -> None:
        self._request = request

    def get_resource_availability(
        self, item_id: UUID
    ) -> tuple[ProviderAvailabilityEvidence, ...]:
        return get_pluggy_adapter(self._request).get_resource_availability(item_id)


def _observation_response(
    observation: ResourceAvailabilityObservation,
) -> ResourceAvailabilityObservationResponse:
    return ResourceAvailabilityObservationResponse(
        product=observation.product,
        resource_type=observation.resource_type,
        state=observation.state,
        source=observation.source,
        observed_at=observation.observed_at,
        reason=observation.reason,
    )


@router.get(
    "/v1/connections/{connection_id}/availability",
    response_model=ResourceAvailabilityResponse,
)
def get_connection_availability(
    connection_id: UUID,
    request: Request,
    response: Response,
) -> ResourceAvailabilityResponse:
    connections, availability, engine = get_availability_repositories(request)
    try:
        observations = observe_resource_availability_for_owner(
            connection_id,
            authenticated_owner(request),
            availability_reader=_RequestAvailabilityReader(request),
            connections=connections,
            availability=availability,
            clock=SystemClock(),
        )
    except (ConnectionNotFound, AvailabilityConnectionNotFound):
        raise HTTPException(status_code=404) from None
    except ConnectionSuspended:
        raise HTTPException(status_code=409) from None
    except (ConnectionPersistenceError, AvailabilityPersistenceError):
        raise HTTPException(status_code=500) from None
    except PluggyTransientError as error:
        headers = None
        if error.retry_after_seconds is not None:
            headers = {"Retry-After": str(ceil(max(0.0, error.retry_after_seconds)))}
        raise HTTPException(status_code=503, headers=headers) from None
    except PluggyError:
        raise HTTPException(status_code=500) from None
    finally:
        if engine is not None:
            engine.dispose()

    response.headers["Cache-Control"] = "no-store"
    return ResourceAvailabilityResponse(
        connection_id=connection_id,
        observations=[_observation_response(item) for item in observations],
    )
