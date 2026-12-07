"""Alterações locais e reversíveis do estado das conexões."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from fall.api.connection_dependencies import get_connection_repository
from fall.api.connection_schemas import ConnectionSummaryResponse
from fall.api.ownership import authenticated_owner
from fall.application.connections import (
    ConnectionNotFound,
    ConnectionPersistenceError,
    ConnectionStatus,
    set_connection_status,
)
from fall.integrations.clock import SystemClock


router = APIRouter()


class ConnectionStatusUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ConnectionStatus


@router.patch(
    "/v1/connections/{connection_id}",
    response_model=ConnectionSummaryResponse,
)
def update_connection_status(
    connection_id: UUID,
    body: ConnectionStatusUpdateRequest,
    request: Request,
    response: Response,
) -> ConnectionSummaryResponse:
    response.headers["Cache-Control"] = "no-store"
    repository, engine = get_connection_repository(request)
    try:
        connection = set_connection_status(
            connection_id,
            authenticated_owner(request),
            body.status,
            connections=repository,
            clock=SystemClock(),
        )
    except ConnectionNotFound:
        raise HTTPException(status_code=404) from None
    except ConnectionPersistenceError:
        raise HTTPException(status_code=500) from None
    finally:
        if engine is not None:
            engine.dispose()

    return ConnectionSummaryResponse(
        id=connection.id,
        environment=connection.environment,
        status=connection.status,
        created_at=connection.created_at,
        updated_at=connection.updated_at,
    )
