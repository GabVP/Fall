"""Emissão autenticada de Connect Token Pluggy."""

from math import ceil
from uuid import UUID

from fastapi import APIRouter, Body, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from fall.application.ports import WidgetLaunchToken, WidgetTokenIssuer
from fall.config import Settings
from fall.integrations.clock import SystemClock
from fall.integrations.pluggy.adapter import PluggyAdapter
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.integrations.pluggy.errors import PluggyError, PluggyTransientError


router = APIRouter()


class ConnectTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ConnectTokenResponse(BaseModel):
    connect_token: str = Field(repr=False)
    expires_at: AwareDatetime


def get_pluggy_adapter(request: Request) -> PluggyAdapter:
    with request.app.state.pluggy_adapter_lock:
        adapter = getattr(request.app.state, "pluggy_adapter", None)
        if adapter is None:
            settings: Settings = request.app.state.settings
            adapter = PluggyAdapter(
                PluggyCredentials.from_settings(settings),
                clock=SystemClock(),
            )
            request.app.state.pluggy_adapter = adapter
        return adapter


def _token_issuer(request: Request) -> WidgetTokenIssuer:
    injected = getattr(request.app.state, "widget_token_issuer", None)
    return injected if injected is not None else get_pluggy_adapter(request)


@router.post("/v1/connections/connect-token", response_model=ConnectTokenResponse)
def issue_connect_token(
    request: Request,
    response: Response,
    _body: ConnectTokenRequest = Body(default=ConnectTokenRequest()),
) -> ConnectTokenResponse:
    try:
        grant: WidgetLaunchToken = _token_issuer(request).issue_for(request.state.user_id)
    except PluggyTransientError as error:
        headers = None
        if error.retry_after_seconds is not None:
            headers = {"Retry-After": str(ceil(max(0.0, error.retry_after_seconds)))}
        raise HTTPException(status_code=503, headers=headers) from None
    except PluggyError:
        raise HTTPException(status_code=500) from None

    response.headers["Cache-Control"] = "no-store"
    return ConnectTokenResponse(connect_token=grant.value, expires_at=grant.expires_at)
