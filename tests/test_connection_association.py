"""Regras de associação de itens validados pela Pluggy."""

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

import pytest

from fall.application.connections import (
    ConnectionEnvironment,
    ConnectionStateConflict,
    ConnectionVerificationFailed,
    register_connection,
)
from fall.application.ports import Clock, ProviderItem


_USER_ID = UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027")
_ITEM_ID = UUID("fdfe09e9-47ef-4b44-9b0a-e7a2d7f225a9")
_NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


@dataclass
class _FixedClock(Clock):
    instant: datetime = _NOW

    def now(self) -> datetime:
        return self.instant


class _ItemReader:
    def __init__(self, item: ProviderItem) -> None:
        self.item = item
        self.requested_ids: list[UUID] = []

    def get_item(self, item_id: UUID) -> ProviderItem:
        self.requested_ids.append(item_id)
        return self.item


class _ConnectionRepository:
    def __init__(self) -> None:
        self.saved = []

    def associate(self, connection) -> None:
        self.saved.append(connection)


def _item(**changes) -> ProviderItem:
    fields = {
        "item_id": _ITEM_ID,
        "connector_id": 200,
        "client_user_id": str(_USER_ID),
        "is_sandbox": False,
        "status": "UPDATED",
        "execution_status": "SUCCESS",
    }
    fields.update(changes)
    return ProviderItem(**fields)


@pytest.mark.parametrize(
    ("item", "environment"),
    [
        (_item(), ConnectionEnvironment.LIVE),
        (_item(is_sandbox=True), ConnectionEnvironment.SANDBOX),
        (_item(execution_status="PARTIAL_SUCCESS"), ConnectionEnvironment.LIVE),
    ],
    ids=["live", "sandbox", "partial-success"],
)
def test_registers_only_server_verified_item_with_local_active_state(item, environment) -> None:
    items = _ItemReader(item)
    connections = _ConnectionRepository()

    created = register_connection(
        _ITEM_ID,
        _USER_ID,
        items=items,
        connections=connections,
        clock=_FixedClock(),
    )

    assert items.requested_ids == [_ITEM_ID]
    assert connections.saved == [created]
    assert created.user_id == _USER_ID
    assert created.external_item_id == _ITEM_ID
    assert created.environment is environment
    assert created.status == "active"
    assert created.created_at == created.updated_at == _NOW


@pytest.mark.parametrize(
    "changes",
    [
        {"connector_id": 201},
        {"client_user_id": str(UUID("9d764f7d-e39c-4cc7-8e4e-17e41c6e1917"))},
        {"client_user_id": None},
        {"item_id": UUID("d4da4c18-dbd2-41c7-ad34-36f4740d9f32")},
    ],
    ids=["wrong-connector", "other-owner", "owner-missing", "provider-id-mismatch"],
)
def test_refuses_unverified_item_without_persisting(changes) -> None:
    items = _ItemReader(_item(**changes))
    connections = _ConnectionRepository()

    with pytest.raises(ConnectionVerificationFailed):
        register_connection(
            _ITEM_ID,
            _USER_ID,
            items=items,
            connections=connections,
            clock=_FixedClock(),
        )

    assert connections.saved == []


@pytest.mark.parametrize(
    ("status", "execution_status"),
    [
        ("UPDATING", "LOGIN_IN_PROGRESS"),
        ("WAITING_USER_INPUT", "WAITING_USER_INPUT"),
        ("LOGIN_ERROR", "LOGIN_ERROR"),
        ("OUTDATED", "ERROR"),
        ("UPDATED", "ERROR"),
    ],
)
def test_refuses_unfinished_or_failed_state_without_persisting(status, execution_status) -> None:
    items = _ItemReader(_item(status=status, execution_status=execution_status))
    connections = _ConnectionRepository()

    with pytest.raises(ConnectionStateConflict):
        register_connection(
            _ITEM_ID,
            _USER_ID,
            items=items,
            connections=connections,
            clock=_FixedClock(),
        )

    assert connections.saved == []
