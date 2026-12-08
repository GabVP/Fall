"""Contrato do mapeamento de disponibilidade com respostas Pluggy sintéticas."""

import json
from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import SecretStr

from fall.application.resource_availability import (
    AvailabilityProduct,
    AvailabilityReason,
    AvailabilitySource,
    AvailabilityState,
)
from fall.integrations.pluggy.adapter import PluggyAdapter, PluggyHttpResponse
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.integrations.pluggy.errors import (
    PluggyAuthenticationError,
    PluggyError,
    PluggyTransientError,
)


_ITEM_ID = UUID("fdfe09e9-47ef-4b44-9b0a-e7a2d7f225a9")
_NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


class _Clock:
    def now(self) -> datetime:
        return _NOW


class _Transport:
    def __init__(self, responses: list[PluggyHttpResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def request(self, method, path, *, headers, body) -> PluggyHttpResponse:
        self.calls.append((method, path, dict(headers), body))
        return self.responses.pop(0)


def _response(payload: object, *, status: int = 200) -> PluggyHttpResponse:
    return PluggyHttpResponse(
        status_code=status,
        headers={},
        body=json.dumps(payload).encode("utf-8"),
    )


def _item(
    *,
    open_finance: bool,
    execution_status: str = "PARTIAL_SUCCESS",
    products: list[str] | None = None,
    resources_collected_at: str | None = None,
    status_detail: object = None,
    item_status: str = "UPDATED",
    error: object = None,
) -> dict[str, object]:
    return {
        "id": str(_ITEM_ID),
        "connector": {"id": 200, "isOpenFinance": open_finance},
        "status": item_status,
        "executionStatus": execution_status,
        "products": products or [],
        "resourcesCollectedAt": resources_collected_at,
        "statusDetail": status_detail,
        "error": error,
    }


def _adapter(responses: list[PluggyHttpResponse]) -> tuple[PluggyAdapter, _Transport]:
    transport = _Transport(responses)
    adapter = PluggyAdapter(
        PluggyCredentials("client-id-sentinel", SecretStr("client-secret-sentinel")),
        clock=_Clock(),
        transport=transport,
        sleep=lambda _duration: None,
        jitter=lambda _lower, _upper: 0,
    )
    return adapter, transport


def _by_product_and_type(evidence):
    return {(entry.product, entry.resource_type): entry for entry in evidence}


def test_open_finance_resources_are_paged_and_explicit_evidence_is_mapped() -> None:
    # Ticket 03: recursos declarados e coleta de produtos são evidências distintas.
    adapter, transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=True,
                    resources_collected_at="2026-12-08T11:00:00Z",
                    status_detail={
                        "accounts": {"isUpdated": True, "warnings": []},
                        "transactions": {
                            "isUpdated": False,
                            "warnings": [
                                {
                                    "code": "unknown-code-sentinel",
                                    "message": "resource-message-sentinel",
                                    "providerMessage": "provider-message-sentinel",
                                }
                            ],
                        },
                        "creditCards": None,
                    },
                )
            ),
            _response(
                {
                    "page": 1,
                    "total": 2,
                    "totalPages": 2,
                    "results": [
                        {
                            "resourceId": "resource-id-sentinel",
                            "type": "ACCOUNT",
                            "status": "AVAILABLE",
                        },
                        {
                            "resourceId": "resource-id-2-sentinel",
                            "type": "CREDIT_CARD_ACCOUNT",
                            "status": "PENDING_AUTHORISATION",
                        },
                    ],
                }
            ),
            _response(
                {
                    "page": 2,
                    "total": 2,
                    "totalPages": 2,
                    "results": [
                        {
                            "resourceId": "resource-id-3-sentinel",
                            "type": "FUND",
                            "status": "UNAVAILABLE",
                        },
                        {
                            "resourceId": "resource-id-4-sentinel",
                            "type": "LOAN",
                            "status": "TEMPORARILY_UNAVAILABLE",
                        },
                    ],
                }
            ),
        ]
    )

    evidence = adapter.get_resource_availability(_ITEM_ID)
    by_key = _by_product_and_type(evidence)

    assert by_key[(AvailabilityProduct.ACCOUNTS, None)].state is AvailabilityState.AVAILABLE
    assert by_key[(AvailabilityProduct.ACCOUNTS, "ACCOUNT")].state is AvailabilityState.NOT_COLLECTED
    assert by_key[(AvailabilityProduct.ACCOUNTS, "ACCOUNT")].source is AvailabilitySource.OPEN_FINANCE_RESOURCES
    assert by_key[(AvailabilityProduct.TRANSACTIONS, None)].state is AvailabilityState.FAILED
    assert by_key[(AvailabilityProduct.TRANSACTIONS, None)].reason is AvailabilityReason.COLLECTION_FAILED
    assert by_key[(AvailabilityProduct.CREDIT_CARDS, "CREDIT_CARD_ACCOUNT")].state is AvailabilityState.PENDING_AUTHORIZATION
    assert by_key[(AvailabilityProduct.CREDIT_CARDS, "CREDIT_CARD_ACCOUNT")].reason is AvailabilityReason.AUTHORIZATION_REQUIRED
    assert by_key[(AvailabilityProduct.INVESTMENTS, "FUND")].state is AvailabilityState.NOT_PROVIDED
    assert by_key[(AvailabilityProduct.INVESTMENTS, "FUND")].reason is AvailabilityReason.NOT_PROVIDED
    assert by_key[(AvailabilityProduct.LOANS, "LOAN")].state is AvailabilityState.TEMPORARILY_UNAVAILABLE
    assert by_key[(AvailabilityProduct.LOANS, "LOAN")].reason is AvailabilityReason.TEMPORARILY_UNAVAILABLE

    paths = [call[1] for call in transport.calls]
    assert paths == [
        "/auth",
        f"/items/{_ITEM_ID}",
        f"/items/{_ITEM_ID}/resources?page=1&pageSize=500",
        f"/items/{_ITEM_ID}/resources?page=2&pageSize=500",
    ]
    assert [call[0] for call in transport.calls] == ["POST", "GET", "GET", "GET"]
    rendered = repr(evidence)
    for sentinel in (
        "resource-id-sentinel",
        "provider-message-sentinel",
        "resource-message-sentinel",
        "unknown-code-sentinel",
    ):
        assert sentinel not in rendered


@pytest.mark.parametrize("resources_collected_at", [None, "2026-12-08T11:00:00Z"])
def test_empty_open_finance_resource_page_needs_a_completed_snapshot(
    resources_collected_at,
) -> None:
    # Ticket 03: uma lista vazia só é conclusiva quando há snapshot da fonte.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=True,
                    resources_collected_at=resources_collected_at,
                    status_detail=None,
                )
            ),
            _response({"page": 1, "total": 0, "totalPages": 0, "results": []}),
        ]
    )

    evidence = _by_product_and_type(adapter.get_resource_availability(_ITEM_ID))

    if resources_collected_at is None:
        assert all(
            evidence[(product, None)].state is AvailabilityState.NOT_COLLECTED
            and evidence[(product, None)].source is AvailabilitySource.NO_EVIDENCE
            for product in AvailabilityProduct
        )
    else:
        for product in {
            AvailabilityProduct.ACCOUNTS,
            AvailabilityProduct.CREDIT_CARDS,
            AvailabilityProduct.LOANS,
            AvailabilityProduct.INVESTMENTS,
        }:
            assert evidence[(product, None)].state is AvailabilityState.NOT_PROVIDED
            assert evidence[(product, None)].source is AvailabilitySource.OPEN_FINANCE_RESOURCES
        for product in {
            AvailabilityProduct.TRANSACTIONS,
            AvailabilityProduct.CREDIT_CARD_BILLS,
        }:
            assert evidence[(product, None)].state is AvailabilityState.NOT_COLLECTED
            assert evidence[(product, None)].source is AvailabilitySource.NO_EVIDENCE


def test_direct_connector_does_not_query_resources_or_infer_from_products_or_warnings() -> None:
    # Ticket 03: conector direto e aviso desconhecido não provam ausência nem coleta.
    adapter, transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=False,
                    products=["ACCOUNTS", "TRANSACTIONS"],
                    status_detail={
                        "accounts": {"warnings": [{"code": "unknown-sentinel"}]},
                        "transactions": None,
                    },
                )
            ),
        ]
    )

    evidence = adapter.get_resource_availability(_ITEM_ID)

    assert [call[1] for call in transport.calls] == ["/auth", f"/items/{_ITEM_ID}"]
    assert {entry.product for entry in evidence} == set(AvailabilityProduct)
    assert all(entry.state is AvailabilityState.NOT_COLLECTED for entry in evidence)
    assert all(entry.source is AvailabilitySource.NO_EVIDENCE for entry in evidence)
    assert "unknown-sentinel" not in repr(evidence)


def test_success_status_and_product_list_together_identify_collected_products() -> None:
    # Ticket 03: products só identificam o escopo quando a execução confirma sucesso.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=False,
                    execution_status="SUCCESS",
                    products=["ACCOUNTS", "CREDIT_CARDS"],
                    status_detail=None,
                )
            ),
        ]
    )

    evidence = _by_product_and_type(adapter.get_resource_availability(_ITEM_ID))

    assert evidence[(AvailabilityProduct.ACCOUNTS, None)].state is AvailabilityState.AVAILABLE
    assert evidence[(AvailabilityProduct.ACCOUNTS, None)].source is AvailabilitySource.PRODUCT_COLLECTION
    assert evidence[(AvailabilityProduct.CREDIT_CARDS, None)].state is AvailabilityState.AVAILABLE
    assert evidence[(AvailabilityProduct.CREDIT_CARD_BILLS, None)].state is AvailabilityState.NOT_COLLECTED
    assert evidence[(AvailabilityProduct.TRANSACTIONS, None)].state is AvailabilityState.NOT_COLLECTED


@pytest.mark.parametrize(
    ("item_status", "execution_status", "error", "expected_state", "expected_reason"),
    [
        (
            "WAITING_USER_INPUT",
            "WAITING_USER_INPUT",
            None,
            AvailabilityState.PENDING_AUTHORIZATION,
            AvailabilityReason.AUTHORIZATION_REQUIRED,
        ),
        (
            "UPDATING",
            "USER_AUTHORIZATION_PENDING",
            None,
            AvailabilityState.PENDING_AUTHORIZATION,
            AvailabilityReason.AUTHORIZATION_REQUIRED,
        ),
        (
            "LOGIN_ERROR",
            "INVALID_CREDENTIALS",
            {"code": "INVALID_CREDENTIALS"},
            AvailabilityState.FAILED,
            AvailabilityReason.COLLECTION_FAILED,
        ),
        (
            "LOGIN_ERROR",
            "USER_AUTHORIZATION_NOT_GRANTED",
            {"code": "USER_AUTHORIZATION_NOT_GRANTED"},
            AvailabilityState.PENDING_AUTHORIZATION,
            AvailabilityReason.AUTHORIZATION_REQUIRED,
        ),
        (
            "OUTDATED",
            "SITE_NOT_AVAILABLE",
            {"code": "SITE_NOT_AVAILABLE"},
            AvailabilityState.TEMPORARILY_UNAVAILABLE,
            AvailabilityReason.TEMPORARILY_UNAVAILABLE,
        ),
    ],
)
def test_explicit_item_state_maps_only_unresolved_products(
    item_status, execution_status, error, expected_state, expected_reason
) -> None:
    # Ticket 03: estados gerais do item não apagam resultado de produto já explícito.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=False,
                    item_status=item_status,
                    execution_status=execution_status,
                    error=error,
                    status_detail={
                        "accounts": {"isUpdated": True},
                        "transactions": {"isUpdated": False},
                    },
                )
            ),
        ]
    )

    evidence = _by_product_and_type(adapter.get_resource_availability(_ITEM_ID))

    assert evidence[(AvailabilityProduct.ACCOUNTS, None)].state is AvailabilityState.AVAILABLE
    assert evidence[(AvailabilityProduct.TRANSACTIONS, None)].state is AvailabilityState.FAILED
    assert evidence[(AvailabilityProduct.CREDIT_CARDS, None)].state is expected_state
    assert evidence[(AvailabilityProduct.CREDIT_CARDS, None)].source is AvailabilitySource.ITEM_STATUS
    assert evidence[(AvailabilityProduct.CREDIT_CARDS, None)].reason is expected_reason


def test_unknown_open_finance_resource_status_stays_not_collected() -> None:
    # Ticket 03: status externo desconhecido não recebe classificação conclusiva.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=True,
                    resources_collected_at="2026-12-08T11:00:00Z",
                )
            ),
            _response(
                {
                    "page": 1,
                    "total": 1,
                    "totalPages": 1,
                    "results": [
                        {
                            "resourceId": "unknown-status-id-sentinel",
                            "type": "ACCOUNT",
                            "status": "FUTURE_STATUS",
                        }
                    ],
                }
            ),
        ]
    )

    evidence = _by_product_and_type(adapter.get_resource_availability(_ITEM_ID))

    account = evidence[(AvailabilityProduct.ACCOUNTS, "ACCOUNT")]
    assert account.state is AvailabilityState.NOT_COLLECTED
    assert account.source is AvailabilitySource.OPEN_FINANCE_RESOURCES
    assert "unknown-status-id-sentinel" not in repr(evidence)


def test_open_finance_warning_codes_distinguish_authorization_from_failure() -> None:
    # Ticket 03: códigos OF conhecidos preservam autorização distinta de falha.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=True,
                    resources_collected_at="2026-12-08T11:00:00Z",
                    status_detail={
                        "accounts": {
                            "isUpdated": False,
                            "warnings": [
                                {
                                    "code": "ACCT_001",
                                    "message": "warning-message-sentinel",
                                }
                            ],
                        },
                        "creditCards": {
                            "isUpdated": True,
                            "warnings": [{"code": "CC_005"}],
                        },
                        "investments": {
                            "isUpdated": False,
                            "warnings": [{"code": "INV_003"}],
                        },
                    },
                )
            ),
            _response(
                {
                    "page": 1,
                    "total": 2,
                    "totalPages": 1,
                    "results": [
                        {"resourceId": "account-id-sentinel", "type": "ACCOUNT", "status": "AVAILABLE"},
                        {
                            "resourceId": "card-id-sentinel",
                            "type": "CREDIT_CARD_ACCOUNT",
                            "status": "AVAILABLE",
                        },
                    ],
                }
            ),
        ]
    )

    evidence = _by_product_and_type(adapter.get_resource_availability(_ITEM_ID))

    assert evidence[(AvailabilityProduct.ACCOUNTS, None)].state is AvailabilityState.PENDING_AUTHORIZATION
    assert evidence[(AvailabilityProduct.ACCOUNTS, None)].reason is AvailabilityReason.AUTHORIZATION_REQUIRED
    assert evidence[(AvailabilityProduct.ACCOUNTS, "ACCOUNT")].state is AvailabilityState.PENDING_AUTHORIZATION
    assert evidence[(AvailabilityProduct.ACCOUNTS, "ACCOUNT")].source is AvailabilitySource.PRODUCT_STATUS
    assert evidence[(AvailabilityProduct.CREDIT_CARDS, None)].state is AvailabilityState.AVAILABLE
    assert evidence[(AvailabilityProduct.CREDIT_CARDS, "CREDIT_CARD_ACCOUNT")].state is AvailabilityState.NOT_COLLECTED
    assert evidence[(AvailabilityProduct.CREDIT_CARD_BILLS, None)].state is AvailabilityState.PENDING_AUTHORIZATION
    assert evidence[(AvailabilityProduct.INVESTMENTS, None)].state is AvailabilityState.NOT_PROVIDED
    assert evidence[(AvailabilityProduct.INVESTMENTS, None)].reason is AvailabilityReason.NOT_PROVIDED
    assert "warning-message-sentinel" not in repr(evidence)


def test_known_resource_warning_overrides_consent_available_state() -> None:
    # Ticket 03: warning explícito por produto pode invalidar AVAILABLE do consentimento.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=True,
                    resources_collected_at="2026-12-08T11:00:00Z",
                    status_detail={
                        "accounts": {
                            "isUpdated": True,
                            "warnings": [{"code": "ACCT_004"}],
                        }
                    },
                )
            ),
            _response(
                {
                    "page": 1,
                    "total": 1,
                    "totalPages": 1,
                    "results": [
                        {"resourceId": "account-id-sentinel", "type": "ACCOUNT", "status": "AVAILABLE"}
                    ],
                }
            ),
        ]
    )

    evidence = _by_product_and_type(adapter.get_resource_availability(_ITEM_ID))

    assert evidence[(AvailabilityProduct.ACCOUNTS, None)].state is AvailabilityState.AVAILABLE
    assert evidence[(AvailabilityProduct.ACCOUNTS, "ACCOUNT")].state is AvailabilityState.NOT_PROVIDED
    assert evidence[(AvailabilityProduct.ACCOUNTS, "ACCOUNT")].reason is AvailabilityReason.NOT_PROVIDED


def test_resource_warning_does_not_replace_other_resource_states_of_same_type() -> None:
    # Ticket 03: warning de um recurso não mascara outro recurso da mesma família.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=True,
                    resources_collected_at="2026-12-08T11:00:00Z",
                    status_detail={
                        "accounts": {
                            "isUpdated": True,
                            "warnings": [{"code": "ACCT_002"}],
                        }
                    },
                )
            ),
            _response(
                {
                    "page": 1,
                    "total": 2,
                    "totalPages": 1,
                    "results": [
                        {
                            "resourceId": "pending-account-id-sentinel",
                            "type": "ACCOUNT",
                            "status": "PENDING_AUTHORISATION",
                        },
                        {
                            "resourceId": "temporary-account-id-sentinel",
                            "type": "ACCOUNT",
                            "status": "TEMPORARILY_UNAVAILABLE",
                        },
                    ],
                }
            ),
        ]
    )

    evidence = adapter.get_resource_availability(_ITEM_ID)
    account_states = {
        entry.state
        for entry in evidence
        if entry.product is AvailabilityProduct.ACCOUNTS
        and entry.resource_type == "ACCOUNT"
    }

    assert AvailabilityState.PENDING_AUTHORIZATION in account_states
    assert AvailabilityState.TEMPORARILY_UNAVAILABLE in account_states
    rendered = repr(evidence)
    assert "pending-account-id-sentinel" not in rendered
    assert "temporary-account-id-sentinel" not in rendered


def test_completed_resource_snapshot_marks_only_absent_families_not_provided() -> None:
    # Ticket 03: família ausente em snapshot completo não se confunde com não coletada.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=True,
                    resources_collected_at="2026-12-08T11:00:00Z",
                )
            ),
            _response(
                {
                    "page": 1,
                    "total": 1,
                    "totalPages": 1,
                    "results": [
                        {"resourceId": "account-id-sentinel", "type": "ACCOUNT", "status": "AVAILABLE"}
                    ],
                }
            ),
        ]
    )

    evidence = _by_product_and_type(adapter.get_resource_availability(_ITEM_ID))

    assert evidence[(AvailabilityProduct.ACCOUNTS, None)].state is AvailabilityState.NOT_COLLECTED
    assert evidence[(AvailabilityProduct.INVESTMENTS, None)].state is AvailabilityState.NOT_PROVIDED
    assert evidence[(AvailabilityProduct.LOANS, None)].state is AvailabilityState.NOT_PROVIDED
    assert evidence[(AvailabilityProduct.CREDIT_CARDS, None)].state is AvailabilityState.NOT_PROVIDED
    assert evidence[(AvailabilityProduct.TRANSACTIONS, None)].state is AvailabilityState.NOT_COLLECTED


def test_unknown_resource_type_prevents_inference_for_absent_families() -> None:
    # Ticket 03: tipo futuro não é tratado como lista completa de tipos conhecidos.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=True,
                    resources_collected_at="2026-12-08T11:00:00Z",
                )
            ),
            _response(
                {
                    "page": 1,
                    "total": 1,
                    "totalPages": 1,
                    "results": [
                        {
                            "resourceId": "future-type-id-sentinel",
                            "type": "FUTURE_RESOURCE_TYPE",
                            "status": "AVAILABLE",
                        }
                    ],
                }
            ),
        ]
    )

    evidence = _by_product_and_type(adapter.get_resource_availability(_ITEM_ID))

    assert evidence[(AvailabilityProduct.INVESTMENTS, None)].state is AvailabilityState.NOT_COLLECTED
    assert evidence[(AvailabilityProduct.INVESTMENTS, None)].source is AvailabilitySource.NO_EVIDENCE
    assert "future-type-id-sentinel" not in repr(evidence)


@pytest.mark.parametrize(
    "resource",
    [
        {"type": "ACCOUNT", "status": None},
        {"status": "AVAILABLE"},
    ],
)
def test_malformed_open_finance_resource_page_does_not_become_empty_snapshot(resource) -> None:
    # Ticket 03: página incompleta não pode produzir not_provided sintético.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                _item(
                    open_finance=True,
                    resources_collected_at="2026-12-08T11:00:00Z",
                )
            ),
            _response({"page": 1, "total": 1, "totalPages": 1, "results": [resource]}),
        ]
    )

    with pytest.raises(PluggyError, match="resposta inválida de recursos") as failure:
        adapter.get_resource_availability(_ITEM_ID)

    assert failure.value.__context__ is None
    assert "resource" not in str(failure.value).lower()


@pytest.mark.parametrize(
    ("status", "error_type"),
    [(401, PluggyAuthenticationError), (503, PluggyTransientError)],
)
def test_provider_errors_are_typed_and_do_not_expose_response_payload(status, error_type) -> None:
    # Ticket 03: falhas de transporte/autenticação não viram estado de produto.
    adapter, _transport = _adapter(
        [
            _response({"apiKey": "api-key-sentinel"}),
            PluggyHttpResponse(
                status_code=status,
                headers={},
                body=b'{"providerMessage":"response-secret-sentinel"}',
            ),
            *(
                [
                    PluggyHttpResponse(
                        status_code=status,
                        headers={},
                        body=b'{"providerMessage":"response-secret-sentinel"}',
                    ),
                    PluggyHttpResponse(
                        status_code=status,
                        headers={},
                        body=b'{"providerMessage":"response-secret-sentinel"}',
                    ),
                ]
                if status == 503
                else []
            ),
        ]
    )

    with pytest.raises(error_type) as failure:
        adapter.get_resource_availability(_ITEM_ID)

    assert "response-secret-sentinel" not in str(failure.value)
    assert "api-key-sentinel" not in str(failure.value)
    assert failure.value.__context__ is None
