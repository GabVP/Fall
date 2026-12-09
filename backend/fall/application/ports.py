"""Contratos mínimos consumidos pelos casos de uso, sem dependência de adaptadores."""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol, TypeVar
from uuid import UUID


Key = TypeVar("Key", contravariant=True)
Entity = TypeVar("Entity")


class Repository(Protocol[Key, Entity]):
    """Lê por identidade e salva; a unidade de trabalho define o commit externo.

    Para dados privados, repositórios concretos devem exigir um OwnerScope e
    filtrar toda leitura e mutação por seu proprietário. Ausência é None;
    falhas de persistência são erros.
    """

    def get(self, key: Key) -> Entity | None: ...

    def save(self, entity: Entity) -> None: ...


class Clock(Protocol):
    """Fornece um instante consciente de fuso, em UTC."""

    def now(self) -> datetime: ...


@dataclass(frozen=True)
class WidgetLaunchToken:
    """Credencial temporária que a página entrega diretamente ao Widget."""

    value: str = field(repr=False)
    expires_at: datetime


class WidgetTokenIssuer(Protocol):
    """Emite credencial de Widget vinculada ao proprietário autenticado."""

    def issue_for(self, user_id: UUID) -> WidgetLaunchToken: ...


@dataclass(frozen=True)
class ProviderItem:
    """Prova mínima do item retornada por uma leitura autenticada do provedor."""

    item_id: UUID = field(repr=False)
    connector_id: int
    client_user_id: str | None = field(repr=False)
    is_sandbox: bool
    status: str
    execution_status: str


class ProviderItemReader(Protocol):
    """Consulta um item externo conhecido sem expor o payload ao caso de uso."""

    def get_item(self, item_id: UUID) -> ProviderItem: ...


@dataclass(frozen=True, repr=False)
class ProviderBankAccount:
    id: UUID = field(repr=False)
    type: str
    name: str | None = field(repr=False)
    currency_code: str


@dataclass(frozen=True, repr=False)
class ProviderBankTransaction:
    id: UUID = field(repr=False)
    account_id: UUID = field(repr=False)
    date: str = field(repr=False)
    status: str
    type: str
    description: str = field(repr=False)
    currency_code: str
    amount: Decimal = field(repr=False)


class BankTransactionsReader(Protocol):
    def list_accounts(self, item_id: UUID) -> tuple[ProviderBankAccount, ...]: ...

    def list_transactions(
        self, account_id: UUID
    ) -> tuple[ProviderBankTransaction, ...]: ...


@dataclass(frozen=True, repr=False)
class ProviderLoan:
    id: UUID
    product_name: str
    currency_code: str
    contract_amount: Decimal | None
    outstanding_balance: Decimal | None
    due_date: str | None


class LoansReader(Protocol):
    def list_loans(self, item_id: UUID) -> tuple[ProviderLoan, ...]: ...


@dataclass(frozen=True, repr=False)
class ProviderInvestment:
    id: UUID
    type: str
    subtype: str | None
    status: str | None
    currency_code: str | None
    institution_name: str | None
    amount_original: Decimal | None
    balance: Decimal | None
    reference_date: str | None


class InvestmentsReader(Protocol):
    def list_investments(self, item_id: UUID) -> tuple[ProviderInvestment, ...]: ...
