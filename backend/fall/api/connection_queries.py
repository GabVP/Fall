"""Consulta de conexões locais no escopo do proprietário autenticado."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from fall.api.connection_dependencies import get_connection_repository
from fall.api.ownership import authenticated_owner
from fall.api.connection_schemas import ConnectionListResponse, ConnectionSummaryResponse
from fall.application.connections import (
    ConnectionPersistenceError,
    PluggyConnection,
    get_connection_for_owner,
    list_connections_for_owner,
)


router = APIRouter()


def _summary(connection: PluggyConnection) -> ConnectionSummaryResponse:
    return ConnectionSummaryResponse(
        id=connection.id,
        environment=connection.environment,
        status=connection.status,
        created_at=connection.created_at,
        updated_at=connection.updated_at,
    )


@router.get("/v1/connections", response_model=ConnectionListResponse)
def list_connections(request: Request, response: Response) -> ConnectionListResponse:
    repository, engine = get_connection_repository(request)
    try:
        connections = list_connections_for_owner(
            authenticated_owner(request),
            connections=repository,
        )
    except ConnectionPersistenceError:
        raise HTTPException(status_code=500) from None
    finally:
        if engine is not None:
            engine.dispose()

    response.headers["Cache-Control"] = "no-store"
    return ConnectionListResponse(connections=[_summary(connection) for connection in connections])


@router.get("/v1/connections/{connection_id}", response_model=ConnectionSummaryResponse)
def get_connection(
    connection_id: UUID,
    request: Request,
    response: Response,
) -> ConnectionSummaryResponse:
    repository, engine = get_connection_repository(request)
    try:
        connection = get_connection_for_owner(
            connection_id,
            authenticated_owner(request),
            connections=repository,
        )
    except ConnectionPersistenceError:
        raise HTTPException(status_code=500) from None
    finally:
        if engine is not None:
            engine.dispose()

    if connection is None:
        raise HTTPException(status_code=404) from None

    response.headers["Cache-Control"] = "no-store"
    return _summary(connection)
