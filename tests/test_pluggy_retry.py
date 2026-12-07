"""A política limita chamadas externas a três tentativas por operação."""

import pytest

from fall.integrations.pluggy.errors import (
    PluggyAuthenticationError,
    PluggyConfigurationError,
    PluggyConsentExpiredError,
    PluggyResourceNotProvidedError,
    PluggyTransientError,
    PluggyValidationError,
)
from fall.integrations.pluggy.retry import retry_pluggy_request


def test_retries_temporary_failures_with_full_jitter() -> None:
    attempts = 0
    bounds: list[tuple[float, float]] = []
    delays: list[float] = []

    def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PluggyTransientError()
        return "ok"

    result = retry_pluggy_request(
        operation,
        sleep=delays.append,
        jitter=lambda lower, upper: bounds.append((lower, upper)) or upper / 2,
    )

    assert result == "ok"
    assert attempts == 3
    assert bounds == [(0, 30), (0, 60)]
    assert delays == [15, 30]


def test_retry_after_is_respected_when_longer_than_jitter() -> None:
    attempts = 0
    delays: list[float] = []

    def operation() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PluggyTransientError(retry_after_seconds=45)
        return "ok"

    result = retry_pluggy_request(
        operation,
        sleep=delays.append,
        jitter=lambda _lower, upper: upper,
    )

    assert result == "ok"
    assert attempts == 2
    assert delays == [45]


@pytest.mark.parametrize(
    "error_type",
    [
        PluggyAuthenticationError,
        PluggyValidationError,
        PluggyConfigurationError,
        PluggyConsentExpiredError,
        PluggyResourceNotProvidedError,
    ],
    ids=[
        "authentication",
        "validation",
        "configuration",
        "consent-expired",
        "resource-not-provided",
    ],
)
def test_permanent_failures_are_not_retried(error_type: type[Exception]) -> None:
    attempts = 0
    delays: list[float] = []

    def operation() -> None:
        nonlocal attempts
        attempts += 1
        raise error_type()

    with pytest.raises(error_type):
        retry_pluggy_request(operation, sleep=delays.append)

    assert attempts == 1
    assert delays == []


def test_third_temporary_failure_is_the_last_attempt() -> None:
    attempts = 0
    delays: list[float] = []

    def operation() -> None:
        nonlocal attempts
        attempts += 1
        raise PluggyTransientError()

    with pytest.raises(PluggyTransientError):
        retry_pluggy_request(
            operation,
            sleep=delays.append,
            jitter=lambda _lower, upper: upper,
        )

    assert attempts == 3
    assert delays == [30, 60]
