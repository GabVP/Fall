"""Estados de disponibilidade e contrato de persistência das observações."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import re
from typing import Protocol
from uuid import UUID

from fall.application.ownership import OwnerScope
from fall.domain.time import as_utc


class AvailabilityProduct(StrEnum):
    ACCOUNTS = "accounts"
    TRANSACTIONS = "transactions"
    CREDIT_CARDS = "credit_cards"
    CREDIT_CARD_BILLS = "credit_card_bills"
    LOANS = "loans"
    INVESTMENTS = "investments"


class AvailabilityState(StrEnum):
    AVAILABLE = "available"
    NOT_PROVIDED = "not_provided"
    PENDING_AUTHORIZATION = "pending_authorization"
    TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"
    NOT_COLLECTED = "not_collected"
    FAILED = "failed"


class AvailabilitySource(StrEnum):
    OPEN_FINANCE_RESOURCES = "open_finance_resources"
    ITEM_STATUS = "item_status"
    PRODUCT_STATUS = "product_status"
    PRODUCT_COLLECTION = "product_collection"
    NO_EVIDENCE = "no_evidence"


class AvailabilityReason(StrEnum):
    AUTHORIZATION_REQUIRED = "authorization_required"
    NOT_PROVIDED = "not_provided"
    TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"
    COLLECTION_FAILED = "collection_failed"


@dataclass(frozen=True)
class ResourceAvailabilityObservation:
    """Observação normalizada sem IDs nem texto livre do provedor."""

    id: UUID
    connection_id: UUID
    product: AvailabilityProduct
    state: AvailabilityState
    source: AvailabilitySource
    observed_at: datetime
    resource_type: str | None = None
    reason: AvailabilityReason | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "observed_at", as_utc(self.observed_at))
        if self.resource_type is not None and re.fullmatch(
            r"[A-Z][A-Z0-9_]{0,63}", self.resource_type
        ) is None:
            raise ValueError("Tipo de recurso inválido")
        expected_state = {
            AvailabilityReason.AUTHORIZATION_REQUIRED: AvailabilityState.PENDING_AUTHORIZATION,
            AvailabilityReason.NOT_PROVIDED: AvailabilityState.NOT_PROVIDED,
            AvailabilityReason.TEMPORARILY_UNAVAILABLE: AvailabilityState.TEMPORARILY_UNAVAILABLE,
            AvailabilityReason.COLLECTION_FAILED: AvailabilityState.FAILED,
        }
        if self.reason is not None and self.state is not expected_state[self.reason]:
            raise ValueError("Motivo incompatível com o estado de disponibilidade")
        if (
            self.state is AvailabilityState.AVAILABLE
            and self.source
            not in {AvailabilitySource.PRODUCT_STATUS, AvailabilitySource.PRODUCT_COLLECTION}
        ):
            raise ValueError("Disponibilidade exige evidência de coleta do produto")
        if (
            self.source is AvailabilitySource.NO_EVIDENCE
            and self.state is not AvailabilityState.NOT_COLLECTED
        ):
            raise ValueError("Ausência de evidência exige o estado not_collected")


class AvailabilityConnectionNotFound(LookupError):
    """A conexão não existe no escopo do proprietário autenticado."""


class AvailabilityPersistenceError(RuntimeError):
    """Falha PostgreSQL sem detalhes internos ou parâmetros sensíveis."""


class ResourceAvailabilityRepository(Protocol):
    def append_for_owner(
        self,
        owner: OwnerScope,
        observations: Sequence[ResourceAvailabilityObservation],
    ) -> None: ...

    def list_for_owner(
        self, connection_id: UUID, owner: OwnerScope
    ) -> list[ResourceAvailabilityObservation]: ...


@dataclass(frozen=True)
class ProviderAvailabilityEvidence:
    """Evidência do adaptador já traduzida, sem conteúdo bruto do provedor."""

    product: AvailabilityProduct
    state: AvailabilityState
    source: AvailabilitySource
    resource_type: str | None = None
    reason: AvailabilityReason | None = None
    declared_available: bool = False


class ProviderAvailabilityReader(Protocol):
    """Lê evidências de disponibilidade de um item Pluggy já conhecido."""

    def get_resource_availability(
        self, item_id: UUID
    ) -> Sequence[ProviderAvailabilityEvidence]: ...
