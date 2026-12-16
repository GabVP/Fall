"""Adaptador HTTP de autenticação e token do Widget Pluggy."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from math import isfinite
from random import uniform
from threading import Lock
from time import sleep as time_sleep
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from pydantic import SecretStr

from fall.application.ports import (
    BankTransactionsReader,
    Clock,
    InvestmentsReader,
    LoansReader,
    ProviderBankAccount,
    ProviderBankTransaction,
    ProviderItem,
    ProviderItemReader,
    ProviderInvestment,
    ProviderLoan,
    WidgetLaunchToken,
    WidgetTokenIssuer,
)
from fall.application.resource_availability import (
    AvailabilityProduct,
    AvailabilityReason,
    AvailabilitySource,
    AvailabilityState,
    ProviderAvailabilityEvidence,
    ProviderAvailabilityReader,
)
from fall.integrations.clock import SystemClock
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.integrations.pluggy.errors import (
    PluggyAuthenticationError,
    PluggyError,
    PluggyResourceNotProvidedError,
    PluggyTransientError,
    PluggyValidationError,
)
from fall.integrations.pluggy.retry import retry_pluggy_request


_API_BASE_URL = "https://api.pluggy.ai"
_API_KEY_TTL = timedelta(hours=2)
_CONNECT_TOKEN_TTL = timedelta(minutes=30)
_REQUEST_TIMEOUT_SECONDS = 10
_RESOURCE_PAGE_SIZE = 500
_ACCOUNT_PAGE_SIZE = 500

_PRODUCT_STATUS_FIELDS = {
    "accounts": AvailabilityProduct.ACCOUNTS,
    "transactions": AvailabilityProduct.TRANSACTIONS,
    "creditCards": AvailabilityProduct.CREDIT_CARDS,
    "creditCardBills": AvailabilityProduct.CREDIT_CARD_BILLS,
    "loans": AvailabilityProduct.LOANS,
    "investments": AvailabilityProduct.INVESTMENTS,
}
_ITEM_PRODUCTS = {
    "ACCOUNTS": AvailabilityProduct.ACCOUNTS,
    "TRANSACTIONS": AvailabilityProduct.TRANSACTIONS,
    "CREDIT_CARDS": AvailabilityProduct.CREDIT_CARDS,
    "CREDIT_CARD_BILLS": AvailabilityProduct.CREDIT_CARD_BILLS,
    "LOANS": AvailabilityProduct.LOANS,
    "INVESTMENTS": AvailabilityProduct.INVESTMENTS,
}
_RESOURCE_PRODUCTS = {
    "ACCOUNT": AvailabilityProduct.ACCOUNTS,
    "CREDIT_CARD_ACCOUNT": AvailabilityProduct.CREDIT_CARDS,
    "LOAN": AvailabilityProduct.LOANS,
    "FINANCING": AvailabilityProduct.LOANS,
    "INVOICE_FINANCING": AvailabilityProduct.LOANS,
    "UNARRANGED_ACCOUNT_OVERDRAFT": AvailabilityProduct.LOANS,
    "BANK_FIXED_INCOME": AvailabilityProduct.INVESTMENTS,
    "CREDIT_FIXED_INCOME": AvailabilityProduct.INVESTMENTS,
    "VARIABLE_INCOME": AvailabilityProduct.INVESTMENTS,
    "TREASURE_TITLE": AvailabilityProduct.INVESTMENTS,
    "FUND": AvailabilityProduct.INVESTMENTS,
}
_RESOURCE_FAMILIES: dict[AvailabilityProduct, frozenset[str]] = {
    product: frozenset(
        resource_type
        for resource_type, mapped_product in _RESOURCE_PRODUCTS.items()
        if mapped_product == product
    )
    for product in set(_RESOURCE_PRODUCTS.values())
}
_RESOURCE_STATUS_EVIDENCE = {
    "PENDING_AUTHORISATION": (
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
    ),
    "UNAVAILABLE": (AvailabilityState.NOT_PROVIDED, AvailabilityReason.NOT_PROVIDED),
    "TEMPORARILY_UNAVAILABLE": (
        AvailabilityState.TEMPORARILY_UNAVAILABLE,
        AvailabilityReason.TEMPORARILY_UNAVAILABLE,
    ),
}
_OpenFinanceWarningSpec = tuple[
    str,
    AvailabilityProduct,
    AvailabilityState,
    AvailabilityReason | None,
    str | None,
    bool,
]
# Standardized Open Finance warning codes only. Direct connector codes are
# connector-specific and must remain inconclusive unless separately specified.
_OPEN_FINANCE_WARNING_EVIDENCE: dict[str, _OpenFinanceWarningSpec] = {
    "ACCT_001": (
        "accounts",
        AvailabilityProduct.ACCOUNTS,
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
        "ACCOUNT",
        True,
    ),
    "ACCT_002": (
        "accounts",
        AvailabilityProduct.ACCOUNTS,
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
        "ACCOUNT",
        False,
    ),
    "ACCT_003": (
        "accounts",
        AvailabilityProduct.ACCOUNTS,
        AvailabilityState.TEMPORARILY_UNAVAILABLE,
        AvailabilityReason.TEMPORARILY_UNAVAILABLE,
        "ACCOUNT",
        False,
    ),
    "ACCT_004": (
        "accounts",
        AvailabilityProduct.ACCOUNTS,
        AvailabilityState.NOT_PROVIDED,
        AvailabilityReason.NOT_PROVIDED,
        "ACCOUNT",
        False,
    ),
    "CC_001": (
        "creditCards",
        AvailabilityProduct.CREDIT_CARDS,
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
        "CREDIT_CARD_ACCOUNT",
        True,
    ),
    "CC_002": (
        "creditCards",
        AvailabilityProduct.CREDIT_CARDS,
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
        "CREDIT_CARD_ACCOUNT",
        False,
    ),
    "CC_003": (
        "creditCards",
        AvailabilityProduct.CREDIT_CARDS,
        AvailabilityState.TEMPORARILY_UNAVAILABLE,
        AvailabilityReason.TEMPORARILY_UNAVAILABLE,
        "CREDIT_CARD_ACCOUNT",
        False,
    ),
    "CC_004": (
        "creditCards",
        AvailabilityProduct.CREDIT_CARDS,
        AvailabilityState.NOT_PROVIDED,
        AvailabilityReason.NOT_PROVIDED,
        "CREDIT_CARD_ACCOUNT",
        False,
    ),
    "CC_005": (
        "creditCards",
        AvailabilityProduct.CREDIT_CARD_BILLS,
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
        None,
        True,
    ),
    "TXN_001": (
        "transactions",
        AvailabilityProduct.TRANSACTIONS,
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
        None,
        True,
    ),
    "TXN_003": (
        "transactions",
        AvailabilityProduct.TRANSACTIONS,
        AvailabilityState.TEMPORARILY_UNAVAILABLE,
        AvailabilityReason.TEMPORARILY_UNAVAILABLE,
        None,
        True,
    ),
    "TXN_004": (
        "transactions",
        AvailabilityProduct.TRANSACTIONS,
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
        None,
        True,
    ),
    "TXN_005": (
        "transactions",
        AvailabilityProduct.TRANSACTIONS,
        AvailabilityState.FAILED,
        AvailabilityReason.COLLECTION_FAILED,
        None,
        True,
    ),
    "LOAN_001": (
        "loans",
        AvailabilityProduct.LOANS,
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
        None,
        True,
    ),
    "INV_001": (
        "investments",
        AvailabilityProduct.INVESTMENTS,
        AvailabilityState.PENDING_AUTHORIZATION,
        AvailabilityReason.AUTHORIZATION_REQUIRED,
        None,
        True,
    ),
    "INV_003": (
        "investments",
        AvailabilityProduct.INVESTMENTS,
        AvailabilityState.NOT_PROVIDED,
        AvailabilityReason.NOT_PROVIDED,
        None,
        True,
    ),
    "INV_004": (
        "investments",
        AvailabilityProduct.INVESTMENTS,
        AvailabilityState.TEMPORARILY_UNAVAILABLE,
        AvailabilityReason.TEMPORARILY_UNAVAILABLE,
        None,
        True,
    ),
}


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


@dataclass(frozen=True, repr=False)
class PluggyHttpResponse:
    status_code: int
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)


class PluggyHttpTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> PluggyHttpResponse: ...


class UrllibPluggyTransport:
    """Transporte de uma chamada HTTP sem retries próprios."""

    def __init__(self) -> None:
        self._opener = build_opener(_RejectRedirects())

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> PluggyHttpResponse:
        request = Request(
            f"{_API_BASE_URL}{path}",
            data=body,
            headers=dict(headers),
            method=method,
        )
        try:
            with self._opener.open(
                request, timeout=_REQUEST_TIMEOUT_SECONDS
            ) as response:
                try:
                    body = response.read()
                except (URLError, TimeoutError, ConnectionError, IncompleteRead):
                    raise PluggyTransientError() from None
                return PluggyHttpResponse(
                    status_code=response.status,
                    headers=dict(response.headers.items()),
                    body=body,
                )
        except HTTPError as error:
            try:
                try:
                    body = error.read()
                except (URLError, TimeoutError, ConnectionError, IncompleteRead):
                    body = b""
                return PluggyHttpResponse(
                    status_code=error.code,
                    headers=dict(error.headers.items())
                    if error.headers is not None
                    else {},
                    body=body,
                )
            finally:
                error.close()
        except (URLError, TimeoutError, ConnectionError, IncompleteRead):
            raise PluggyTransientError() from None


class PluggyAdapter(
    WidgetTokenIssuer,
    ProviderItemReader,
    ProviderAvailabilityReader,
    BankTransactionsReader,
    LoansReader,
    InvestmentsReader,
):
    """Implementa portas Pluggy sem expor payloads externos à aplicação."""

    def __init__(
        self,
        credentials: PluggyCredentials,
        *,
        clock: Clock | None = None,
        transport: PluggyHttpTransport | None = None,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[float, float], float] | None = None,
    ) -> None:
        self._credentials = credentials
        self._clock = clock or SystemClock()
        self._transport = transport or UrllibPluggyTransport()
        self._sleep = time_sleep if sleep is None else sleep
        self._jitter = uniform if jitter is None else jitter
        self._api_key: SecretStr | None = None
        self._api_key_expires_at: datetime | None = None
        self._api_key_lock = Lock()

    def issue_for(self, user_id: UUID) -> WidgetLaunchToken:
        api_key = self._get_api_key()
        issued_at = self._clock.now()
        response = self._request_with_retries(
            "POST",
            "/connect_token",
            api_key=api_key,
            payload={"options": {"clientUserId": str(user_id)}},
        )
        token = response.get("accessToken")
        if not isinstance(token, str) or not token:
            raise PluggyError(
                "A Pluggy retornou uma resposta inválida para Connect Token."
            )
        return WidgetLaunchToken(token, issued_at + _CONNECT_TOKEN_TTL)

    def get_item(self, item_id: UUID) -> ProviderItem:
        """Obtém somente os campos necessários para provar a associação."""
        api_key = self._get_api_key()
        response = self._request_with_retries(
            "GET",
            f"/items/{item_id}",
            api_key=api_key,
            payload=None,
        )
        connector = response.get("connector")
        if not isinstance(connector, dict):
            raise PluggyError("A Pluggy retornou uma resposta inválida para o item.")

        connector_id = connector.get("id")
        is_sandbox = connector.get("isSandbox")
        client_user_id = response.get("clientUserId")
        status = response.get("status")
        execution_status = response.get("executionStatus")
        returned_item_id = response.get("id")
        if (
            isinstance(connector_id, bool)
            or not isinstance(connector_id, int)
            or not isinstance(is_sandbox, bool)
            or (client_user_id is not None and not isinstance(client_user_id, str))
            or not isinstance(status, str)
            or not isinstance(execution_status, str)
            or returned_item_id != str(item_id)
        ):
            raise PluggyError("A Pluggy retornou uma resposta inválida para o item.")

        return ProviderItem(
            item_id=item_id,
            connector_id=connector_id,
            client_user_id=client_user_id,
            is_sandbox=is_sandbox,
            status=status,
            execution_status=execution_status,
        )

    def list_accounts(self, item_id: UUID) -> tuple[ProviderBankAccount, ...]:
        api_key = self._get_api_key()
        accounts: list[ProviderBankAccount] = []
        page = 1
        total_pages: int | None = None
        while total_pages is None or page <= total_pages:
            query = urlencode(
                {"itemId": str(item_id), "page": page, "pageSize": _ACCOUNT_PAGE_SIZE}
            )
            response = self._request_with_retries(
                "GET", f"/accounts?{query}", api_key=api_key, payload=None
            )
            results = response.get("results")
            response_total_pages = response.get("totalPages")
            if (
                not isinstance(results, list)
                or isinstance(response_total_pages, bool)
                or not isinstance(response_total_pages, int)
                or response_total_pages < 0
                or (response_total_pages == 0 and results)
            ):
                raise PluggyError("A Pluggy retornou uma resposta inválida de contas.")
            if total_pages is None:
                total_pages = response_total_pages
            elif response_total_pages != total_pages:
                raise PluggyError("A Pluggy retornou uma resposta inválida de contas.")

            for account in results:
                if not isinstance(account, dict):
                    raise PluggyError(
                        "A Pluggy retornou uma resposta inválida de contas."
                    )
                account_id = _uuid_field(account.get("id"))
                returned_item_id = _uuid_field(account.get("itemId"))
                account_type = account.get("type")
                name = account.get("name")
                currency_code = account.get("currencyCode")
                if (
                    account_id is None
                    or returned_item_id != item_id
                    or not isinstance(account_type, str)
                    or (name is not None and not isinstance(name, str))
                    or not isinstance(currency_code, str)
                ):
                    raise PluggyError(
                        "A Pluggy retornou uma resposta inválida de contas."
                    )
                accounts.append(
                    ProviderBankAccount(
                        id=account_id,
                        type=account_type,
                        name=name,
                        currency_code=currency_code,
                    )
                )
            page += 1

        return tuple(accounts)

    def list_transactions(
        self, account_id: UUID
    ) -> tuple[ProviderBankTransaction, ...]:
        api_key = self._get_api_key()
        path = f"/v2/transactions?{urlencode({'accountId': str(account_id)})}"
        transactions: list[ProviderBankTransaction] = []
        seen_next: set[str] = set()
        while True:
            response = self._request_with_retries(
                "GET", path, api_key=api_key, payload=None
            )
            results = response.get("results")
            next_page = response.get("next")
            if not isinstance(results, list) or (
                next_page is not None
                and (
                    not isinstance(next_page, str)
                    or not next_page.startswith("?")
                    or "\r" in next_page
                    or "\n" in next_page
                    or "://" in next_page
                )
            ):
                raise PluggyError(
                    "A Pluggy retornou uma resposta inválida de transações."
                )

            for transaction in results:
                if not isinstance(transaction, dict):
                    raise PluggyError(
                        "A Pluggy retornou uma resposta inválida de transações."
                    )
                transaction_id = _uuid_field(transaction.get("id"))
                returned_account_id = _uuid_field(transaction.get("accountId"))
                date = transaction.get("date")
                status = transaction.get("status")
                transaction_type = transaction.get("type")
                description = transaction.get("description")
                currency_code = transaction.get("currencyCode")
                amount = _decimal_field(transaction.get("amount"))
                if (
                    transaction_id is None
                    or returned_account_id != account_id
                    or not isinstance(date, str)
                    or not isinstance(status, str)
                    or not isinstance(transaction_type, str)
                    or not isinstance(description, str)
                    or not isinstance(currency_code, str)
                    or amount is None
                ):
                    raise PluggyError(
                        "A Pluggy retornou uma resposta inválida de transações."
                    )
                transactions.append(
                    ProviderBankTransaction(
                        id=transaction_id,
                        account_id=returned_account_id,
                        date=date,
                        status=status,
                        type=transaction_type,
                        description=description,
                        currency_code=currency_code,
                        amount=amount,
                    )
                )

            if next_page is None:
                break
            if next_page in seen_next:
                raise PluggyError(
                    "A Pluggy retornou uma paginação inválida de transações."
                )
            seen_next.add(next_page)
            path = f"/v2/transactions{next_page}"

        return tuple(transactions)

    def list_loans(self, item_id: UUID) -> tuple[ProviderLoan, ...]:
        api_key = self._get_api_key()
        loans: list[ProviderLoan] = []
        page = 1
        total_pages: int | None = None
        while total_pages is None or page <= total_pages:
            query = urlencode({"itemId": str(item_id), "page": page, "pageSize": 500})
            response = self._request_with_retries(
                "GET", f"/loans?{query}", api_key=api_key, payload=None
            )
            results = response.get("results")
            count = response.get("totalPages")
            if (
                not isinstance(results, list)
                or type(count) is not int
                or count < 0
                or (count == 0 and results)
                or response.get("page") != page
                or (total_pages is not None and total_pages != count)
            ):
                raise PluggyError(
                    "A Pluggy retornou uma página inválida de empréstimos."
                )
            total_pages = count
            for loan in results:
                if not isinstance(loan, dict):
                    raise PluggyError("A Pluggy retornou um empréstimo inválido.")
                loan_id = _uuid_field(loan.get("id"))
                product_name = loan.get("productName")
                currency = loan.get("currencyCode")
                due_date = loan.get("dueDate")
                if (
                    loan_id is None
                    or _uuid_field(loan.get("itemId")) != item_id
                    or not isinstance(product_name, str)
                    or not product_name.strip()
                    or not isinstance(currency, str)
                    or (due_date is not None and not isinstance(due_date, str))
                ):
                    raise PluggyError("A Pluggy retornou um empréstimo inválido.")
                payments = loan.get("payments")
                balance = (
                    payments.get("contractOutstandingBalance")
                    if isinstance(payments, dict)
                    else None
                )
                loans.append(
                    ProviderLoan(
                        id=loan_id,
                        product_name=product_name,
                        currency_code=currency,
                        contract_amount=_decimal_field(loan.get("contractAmount")),
                        outstanding_balance=_decimal_field(balance),
                        due_date=due_date,
                    )
                )
            page += 1
        return tuple(loans)

    def list_investments(self, item_id: UUID) -> tuple[ProviderInvestment, ...]:
        api_key = self._get_api_key()
        path = f"/v2/investments?{urlencode({'itemId': str(item_id)})}"
        investments = []
        seen_next: set[str] = set()
        seen_ids: set[UUID] = set()
        while True:
            response = self._request_with_retries(
                "GET", path, api_key=api_key, payload=None
            )
            results = response.get("results")
            next_page = response.get("next")
            if (
                not isinstance(results, list)
                or "next" not in response
                or (
                    next_page is not None
                    and (
                        not isinstance(next_page, str)
                        or not next_page.startswith("?")
                        or "\r" in next_page
                        or "\n" in next_page
                        or "://" in next_page
                    )
                )
            ):
                raise PluggyError(
                    "A Pluggy retornou uma página inválida de investimentos."
                )
            for investment in results:
                if not isinstance(investment, dict):
                    raise PluggyError(
                        "A Pluggy retornou uma posição de investimento inválida."
                    )
                investment_id = _uuid_field(investment.get("id"))
                investment_type = investment.get("type")
                institution = investment.get("institution")
                institution_name = (
                    institution.get("name") if isinstance(institution, dict) else None
                )
                optional = (
                    investment.get("subtype"),
                    investment.get("status"),
                    investment.get("currencyCode"),
                    institution_name,
                    investment.get("date"),
                )
                if (
                    investment_id is None
                    or investment_id in seen_ids
                    or _uuid_field(investment.get("itemId")) != item_id
                    or not isinstance(investment_type, str)
                    or any(
                        value is not None and not isinstance(value, str)
                        for value in optional
                    )
                ):
                    raise PluggyError(
                        "A Pluggy retornou uma posição inválida ou repetida."
                    )
                seen_ids.add(investment_id)
                subtype, status, currency, name, reference_date = optional
                investments.append(
                    ProviderInvestment(
                        investment_id,
                        investment_type,
                        subtype,
                        status,
                        currency,
                        name,
                        _decimal_field(investment.get("amountOriginal")),
                        _decimal_field(investment.get("balance")),
                        reference_date,
                    )
                )
            if next_page is None:
                break
            if next_page in seen_next:
                raise PluggyError(
                    "A Pluggy retornou paginação repetida de investimentos."
                )
            seen_next.add(next_page)
            path = f"/v2/investments{next_page}"
        return tuple(investments)

    def get_resource_availability(
        self, item_id: UUID
    ) -> tuple[ProviderAvailabilityEvidence, ...]:
        """Lê os estados já coletados de um item Pluggy conhecido."""
        api_key = self._get_api_key()
        item = self._request_with_retries(
            "GET",
            f"/items/{item_id}",
            api_key=api_key,
            payload=None,
        )
        if item.get("id") != str(item_id):
            raise PluggyError("A Pluggy retornou uma resposta inválida para o item.")

        connector = item.get("connector")
        is_open_finance = (
            connector.get("isOpenFinance") if isinstance(connector, dict) else None
        )
        product_warnings, resource_warnings = (
            _open_finance_warning_evidence(item)
            if is_open_finance is True
            else ((), ())
        )
        product_evidence = _product_availability_from_item(item, product_warnings)
        if is_open_finance is not True:
            return tuple(product_evidence.values())

        resources, has_snapshot = self._get_open_finance_resources(
            item_id, api_key, item
        )
        resource_evidence: list[ProviderAvailabilityEvidence] = []
        present_resource_types = {resource_type for resource_type, _ in resources}
        for resource_type, status in resources:
            product = _RESOURCE_PRODUCTS.get(resource_type)
            if product is None:
                continue
            if status in _RESOURCE_STATUS_EVIDENCE:
                state, reason = _RESOURCE_STATUS_EVIDENCE[status]
                source = AvailabilitySource.OPEN_FINANCE_RESOURCES
            else:
                state, reason, source = (
                    AvailabilityState.NOT_COLLECTED,
                    None,
                    AvailabilitySource.OPEN_FINANCE_RESOURCES,
                )
            resource_evidence.append(
                ProviderAvailabilityEvidence(
                    product=product,
                    state=state,
                    source=source,
                    resource_type=resource_type,
                    reason=reason,
                    declared_available=status == "AVAILABLE",
                )
            )

        for warning in resource_warnings:
            states_for_type = {
                evidence.state
                for evidence in resource_evidence
                if evidence.product is warning.product
                and evidence.resource_type == warning.resource_type
            }
            if warning.state not in states_for_type:
                resource_evidence.append(warning)
        present_resource_types.update(
            warning.resource_type
            for warning in resource_warnings
            if warning.resource_type is not None
        )

        has_unmapped_resource_type = any(
            resource_type not in _RESOURCE_PRODUCTS for resource_type, _ in resources
        )
        if has_snapshot and not has_unmapped_resource_type:
            for product, family in _RESOURCE_FAMILIES.items():
                if family.isdisjoint(present_resource_types):
                    current = product_evidence[product]
                    if current.state is AvailabilityState.NOT_COLLECTED:
                        product_evidence[product] = ProviderAvailabilityEvidence(
                            product=product,
                            state=AvailabilityState.NOT_PROVIDED,
                            source=AvailabilitySource.OPEN_FINANCE_RESOURCES,
                            reason=AvailabilityReason.NOT_PROVIDED,
                        )

        return tuple(
            dict.fromkeys(
                (*product_evidence.values(), *product_warnings, *resource_evidence)
            )
        )

    def _get_open_finance_resources(
        self, item_id: UUID, api_key: str, item: Mapping[str, object]
    ) -> tuple[list[tuple[str, str]], bool]:
        resources: list[tuple[str, str]] = []
        page = 1
        total_pages: int | None = None
        while total_pages is None or page <= total_pages:
            response = self._request_with_retries(
                "GET",
                f"/items/{item_id}/resources?page={page}&pageSize={_RESOURCE_PAGE_SIZE}",
                api_key=api_key,
                payload=None,
            )
            results = response.get("results")
            response_total_pages = response.get("totalPages")
            if (
                not isinstance(results, list)
                or isinstance(response_total_pages, bool)
                or not isinstance(response_total_pages, int)
                or response_total_pages < 0
                or (response_total_pages == 0 and results)
            ):
                raise PluggyError(
                    "A Pluggy retornou uma resposta inválida de recursos."
                )
            if total_pages is None:
                total_pages = response_total_pages
            elif response_total_pages != total_pages:
                raise PluggyError(
                    "A Pluggy retornou uma resposta inválida de recursos."
                )
            for resource in results:
                if not isinstance(resource, dict):
                    raise PluggyError(
                        "A Pluggy retornou uma resposta inválida de recursos."
                    )
                resource_type = resource.get("type")
                status = resource.get("status")
                if not isinstance(resource_type, str) or not isinstance(status, str):
                    raise PluggyError(
                        "A Pluggy retornou uma resposta inválida de recursos."
                    )
                resources.append((resource_type, status))
            page += 1

        return resources, _has_collected_resource_snapshot(
            item.get("resourcesCollectedAt")
        )

    def _get_api_key(self) -> str:
        with self._api_key_lock:
            now = self._clock.now()
            if (
                self._api_key is not None
                and self._api_key_expires_at is not None
                and now < self._api_key_expires_at
            ):
                return self._api_key.get_secret_value()

            issued_at = now
            response = self._request_with_retries(
                "POST",
                "/auth",
                payload={
                    "clientId": self._credentials.client_id,
                    "clientSecret": self._credentials.client_secret.get_secret_value(),
                },
            )
            api_key = response.get("apiKey")
            if not isinstance(api_key, str) or not api_key:
                raise PluggyError(
                    "A Pluggy retornou uma resposta inválida para API Key."
                )
            self._api_key = SecretStr(api_key)
            self._api_key_expires_at = issued_at + _API_KEY_TTL
            return api_key

    def _request_with_retries(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None,
        api_key: str | None = None,
    ) -> dict[str, object]:
        def operation() -> dict[str, object]:
            return self._request_json(method, path, payload=payload, api_key=api_key)

        return retry_pluggy_request(operation, sleep=self._sleep, jitter=self._jitter)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None,
        api_key: str | None,
    ) -> dict[str, object]:
        headers = {"Accept": "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if api_key is not None:
            headers["X-API-KEY"] = api_key
        response = self._transport.request(method, path, headers=headers, body=body)
        _raise_for_provider_status(response, self._clock.now())
        try:
            data = json.loads(response.body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise PluggyError("A Pluggy retornou uma resposta inválida.") from None
        if not isinstance(data, dict):
            raise PluggyError("A Pluggy retornou uma resposta inválida.")
        return data


def _product_availability_from_item(
    item: Mapping[str, object],
    product_warnings: tuple[ProviderAvailabilityEvidence, ...],
) -> dict[AvailabilityProduct, ProviderAvailabilityEvidence]:
    evidence = {
        product: ProviderAvailabilityEvidence(
            product=product,
            state=AvailabilityState.NOT_COLLECTED,
            source=AvailabilitySource.NO_EVIDENCE,
        )
        for product in AvailabilityProduct
    }
    status_detail = item.get("statusDetail")
    explicit_products: set[AvailabilityProduct] = set()
    if isinstance(status_detail, dict):
        for field_name, product in _PRODUCT_STATUS_FIELDS.items():
            detail = status_detail.get(field_name)
            if not isinstance(detail, dict):
                continue
            is_updated = detail.get("isUpdated")
            if is_updated is True:
                evidence[product] = ProviderAvailabilityEvidence(
                    product=product,
                    state=AvailabilityState.AVAILABLE,
                    source=AvailabilitySource.PRODUCT_COLLECTION,
                )
                explicit_products.add(product)
            elif is_updated is False:
                evidence[product] = ProviderAvailabilityEvidence(
                    product=product,
                    state=AvailabilityState.FAILED,
                    source=AvailabilitySource.PRODUCT_STATUS,
                    reason=AvailabilityReason.COLLECTION_FAILED,
                )
                explicit_products.add(product)

    if item.get("executionStatus") == "SUCCESS":
        products = item.get("products")
        if isinstance(products, list):
            for item_product in products:
                product = (
                    _ITEM_PRODUCTS.get(item_product)
                    if isinstance(item_product, str)
                    else None
                )
                if product is not None and product not in explicit_products:
                    evidence[product] = ProviderAvailabilityEvidence(
                        product=product,
                        state=AvailabilityState.AVAILABLE,
                        source=AvailabilitySource.PRODUCT_COLLECTION,
                    )

    error = item.get("error")
    error_code = error.get("code") if isinstance(error, dict) else None
    item_status = item.get("status")
    authorization_states = {
        "USER_AUTHORIZATION_PENDING",
        "USER_AUTHORIZATION_NOT_GRANTED",
        "USER_AUTHORIZATION_REVOKED",
    }
    if (
        item_status == "WAITING_USER_INPUT"
        or error_code in authorization_states
        or item.get("executionStatus") in authorization_states
    ):
        fallback = ProviderAvailabilityEvidence(
            product=AvailabilityProduct.ACCOUNTS,
            state=AvailabilityState.PENDING_AUTHORIZATION,
            source=AvailabilitySource.ITEM_STATUS,
            reason=AvailabilityReason.AUTHORIZATION_REQUIRED,
        )
        for product, current in tuple(evidence.items()):
            if current.state is AvailabilityState.NOT_COLLECTED:
                evidence[product] = ProviderAvailabilityEvidence(
                    product=product,
                    state=fallback.state,
                    source=fallback.source,
                    reason=fallback.reason,
                )
    elif item_status == "LOGIN_ERROR":
        _set_unresolved_products(
            evidence,
            state=AvailabilityState.FAILED,
            source=AvailabilitySource.ITEM_STATUS,
            reason=AvailabilityReason.COLLECTION_FAILED,
        )
    elif item_status == "OUTDATED":
        is_temporary = item.get("executionStatus") == "SITE_NOT_AVAILABLE"
        _set_unresolved_products(
            evidence,
            state=(
                AvailabilityState.TEMPORARILY_UNAVAILABLE
                if is_temporary
                else AvailabilityState.FAILED
            ),
            source=AvailabilitySource.ITEM_STATUS,
            reason=(
                AvailabilityReason.TEMPORARILY_UNAVAILABLE
                if is_temporary
                else AvailabilityReason.COLLECTION_FAILED
            ),
        )

    for warning in product_warnings:
        current = evidence[warning.product]
        if current.state in {
            AvailabilityState.NOT_COLLECTED,
            AvailabilityState.FAILED,
        }:
            evidence[warning.product] = warning

    return evidence


def _uuid_field(value: object) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _decimal_field(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    if isinstance(value, float) and not isfinite(value):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None


def _open_finance_warning_evidence(
    item: Mapping[str, object],
) -> tuple[
    tuple[ProviderAvailabilityEvidence, ...],
    tuple[ProviderAvailabilityEvidence, ...],
]:
    status_detail = item.get("statusDetail")
    if not isinstance(status_detail, dict):
        return (), ()

    product_evidence: list[ProviderAvailabilityEvidence] = []
    resource_evidence: list[ProviderAvailabilityEvidence] = []
    for code, spec in _OPEN_FINANCE_WARNING_EVIDENCE.items():
        (
            status_field,
            product,
            state,
            reason,
            resource_type,
            affects_product,
        ) = spec
        detail = status_detail.get(status_field)
        warnings = detail.get("warnings") if isinstance(detail, dict) else None
        if not isinstance(warnings, list) or not any(
            isinstance(warning, dict) and warning.get("code") == code
            for warning in warnings
        ):
            continue
        if affects_product:
            product_evidence.append(
                ProviderAvailabilityEvidence(
                    product=product,
                    state=state,
                    source=AvailabilitySource.PRODUCT_STATUS,
                    reason=reason,
                )
            )
        if resource_type is not None:
            resource_evidence.append(
                ProviderAvailabilityEvidence(
                    product=product,
                    state=state,
                    source=AvailabilitySource.PRODUCT_STATUS,
                    resource_type=resource_type,
                    reason=reason,
                )
            )

    return tuple(dict.fromkeys(product_evidence)), tuple(
        dict.fromkeys(resource_evidence)
    )


def _set_unresolved_products(
    evidence: dict[AvailabilityProduct, ProviderAvailabilityEvidence],
    *,
    state: AvailabilityState,
    source: AvailabilitySource,
    reason: AvailabilityReason,
) -> None:
    for product, current in tuple(evidence.items()):
        if current.state is AvailabilityState.NOT_COLLECTED:
            evidence[product] = ProviderAvailabilityEvidence(
                product=product,
                state=state,
                source=source,
                reason=reason,
            )


def _has_collected_resource_snapshot(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        snapshot_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return snapshot_at.tzinfo is not None


def _raise_for_provider_status(response: PluggyHttpResponse, now: datetime) -> None:
    status = response.status_code
    if status == 429 or status == 408 or 500 <= status <= 599:
        raise PluggyTransientError(_retry_after_seconds(response.headers, now))
    if status in (401, 403):
        raise PluggyAuthenticationError("A Pluggy recusou a autenticação do servidor.")
    if status == 404:
        raise PluggyResourceNotProvidedError(
            "A Pluggy não forneceu o recurso solicitado."
        )
    if 400 <= status <= 499:
        raise PluggyValidationError("A Pluggy recusou os parâmetros enviados.")
    if not 200 <= status <= 299:
        raise PluggyError("A Pluggy retornou um estado HTTP inesperado.")


def _retry_after_seconds(headers: Mapping[str, str], now: datetime) -> float | None:
    value = next(
        (
            header_value
            for key, header_value in headers.items()
            if key.lower() == "retry-after"
        ),
        None,
    )
    if value is None:
        return None
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max(0.0, (retry_at - now).total_seconds())
