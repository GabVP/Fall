"""Representações públicas da disponibilidade observada."""

from uuid import UUID

from pydantic import AwareDatetime, BaseModel

from fall.application.resource_availability import (
    AvailabilityProduct,
    AvailabilityReason,
    AvailabilitySource,
    AvailabilityState,
)


class ResourceAvailabilityObservationResponse(BaseModel):
    product: AvailabilityProduct
    resource_type: str | None
    state: AvailabilityState
    source: AvailabilitySource
    observed_at: AwareDatetime
    reason: AvailabilityReason | None


class ResourceAvailabilityResponse(BaseModel):
    connection_id: UUID
    observations: list[ResourceAvailabilityObservationResponse]
