"""Representações públicas das conexões locais."""

from uuid import UUID

from pydantic import AwareDatetime, BaseModel

from fall.application.connections import ConnectionEnvironment, ConnectionStatus


class ConnectionSummaryResponse(BaseModel):
    id: UUID
    environment: ConnectionEnvironment
    status: ConnectionStatus
    created_at: AwareDatetime
    updated_at: AwareDatetime


class ConnectionListResponse(BaseModel):
    connections: list[ConnectionSummaryResponse]
