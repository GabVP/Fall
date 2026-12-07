"""Dependências de persistência compartilhadas pelas rotas de conexões."""

from fastapi import Request
from sqlalchemy import Engine

from fall.application.connections import ConnectionRepository
from fall.config import Settings
from fall.persistence.connections import PostgresConnectionRepository
from fall.persistence.database import create_database_engine, load_database_url


def get_connection_repository(request: Request) -> tuple[ConnectionRepository, Engine | None]:
    injected = getattr(request.app.state, "connection_repository", None)
    if injected is not None:
        return injected, None

    settings: Settings = request.app.state.settings
    engine = create_database_engine(load_database_url(settings.environment))
    return PostgresConnectionRepository(engine), engine
