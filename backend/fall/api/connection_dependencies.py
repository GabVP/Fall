"""Dependências de persistência compartilhadas pelas rotas de conexões."""

from fastapi import Request
from sqlalchemy import Engine

from fall.application.connections import ConnectionRepository
from fall.application.resource_availability import ResourceAvailabilityRepository
from fall.config import Settings
from fall.persistence.connections import PostgresConnectionRepository
from fall.persistence.database import create_database_engine, load_database_url
from fall.persistence.resource_availability import PostgresResourceAvailabilityRepository


def get_connection_repository(request: Request) -> tuple[ConnectionRepository, Engine | None]:
    injected = getattr(request.app.state, "connection_repository", None)
    if injected is not None:
        return injected, None

    settings: Settings = request.app.state.settings
    engine = create_database_engine(load_database_url(settings.environment))
    return PostgresConnectionRepository(engine), engine


def get_availability_repositories(
    request: Request,
) -> tuple[ConnectionRepository, ResourceAvailabilityRepository, Engine | None]:
    """Resolve both repositories from one engine when they are not injected."""
    connections = getattr(request.app.state, "connection_repository", None)
    availability = getattr(request.app.state, "resource_availability_repository", None)
    if connections is not None and availability is not None:
        return connections, availability, None

    settings: Settings = request.app.state.settings
    engine = create_database_engine(load_database_url(settings.environment))
    if connections is None:
        connections = PostgresConnectionRepository(engine)
    if availability is None:
        availability = PostgresResourceAvailabilityRepository(engine)
    return connections, availability, engine
