"""Associação server-to-server de itens Pluggy já verificados."""

from math import ceil
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import Engine

from fall.api.connections import get_pluggy_adapter
from fall.application.connections import (
    ConnectionAlreadyAssociated,
    ConnectionEnvironment,
    ConnectionPersistenceError,
    ConnectionRepository,
    ConnectionStateConflict,
    ConnectionStatus,
    ConnectionVerificationFailed,
    register_connection,
)
from fall.application.ports import ProviderItemReader
from fall.config import Settings
from fall.integrations.clock import SystemClock
from fall.integrations.pluggy.errors import (
    PluggyError,
    PluggyResourceNotProvidedError,
    PluggyTransientError,
)
from fall.persistence.connections import PostgresConnectionRepository
from fall.persistence.database import create_database_engine, load_database_url


router = APIRouter()


class ConnectionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: UUID


class ConnectionCreateResponse(BaseModel):
    connection_id: UUID
    item_id: UUID
    environment: ConnectionEnvironment
    status: ConnectionStatus
    created_at: AwareDatetime


def _item_reader(request: Request) -> ProviderItemReader:
    injected = getattr(request.app.state, "pluggy_item_reader", None)
    return injected if injected is not None else get_pluggy_adapter(request)


def _connection_repository(request: Request) -> tuple[ConnectionRepository, Engine | None]:
    injected = getattr(request.app.state, "connection_repository", None)
    if injected is not None:
        return injected, None

    settings: Settings = request.app.state.settings
    engine = create_database_engine(load_database_url(settings.environment))
    return PostgresConnectionRepository(engine), engine


@router.post("/v1/connections", status_code=201, response_model=ConnectionCreateResponse)
def create_connection(
    body: ConnectionCreateRequest,
    request: Request,
    response: Response,
) -> ConnectionCreateResponse:
    repository, engine = _connection_repository(request)
    try:
        connection = register_connection(
            body.item_id,
            request.state.user_id,
            items=_item_reader(request),
            connections=repository,
            clock=SystemClock(),
        )
    except ConnectionVerificationFailed:
        raise HTTPException(status_code=404) from None
    except ConnectionStateConflict:
        raise HTTPException(status_code=409) from None
    except ConnectionAlreadyAssociated:
        raise HTTPException(status_code=409) from None
    except ConnectionPersistenceError:
        raise HTTPException(status_code=500) from None
    except PluggyResourceNotProvidedError:
        raise HTTPException(status_code=404) from None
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
    return ConnectionCreateResponse(
        connection_id=connection.id,
        item_id=connection.external_item_id,
        environment=connection.environment,
        status=connection.status,
        created_at=connection.created_at,
    )
