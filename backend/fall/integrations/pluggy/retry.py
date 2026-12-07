"""Retry limitado para chamadas externas da Pluggy."""

from collections.abc import Callable
from random import uniform
from time import sleep as default_sleep
from typing import TypeVar

from fall.integrations.pluggy.errors import PluggyTransientError


Result = TypeVar("Result")


def retry_pluggy_request(
    operation: Callable[[], Result],
    *,
    sleep: Callable[[float], None] = default_sleep,
    jitter: Callable[[float, float], float] = uniform,
) -> Result:
    for attempt in range(3):
        try:
            return operation()
        except PluggyTransientError as error:
            if attempt == 2:
                raise
            upper_bound = 30.0 * (2**attempt)
            delay = jitter(0.0, upper_bound)
            if error.retry_after_seconds is not None:
                delay = max(delay, error.retry_after_seconds, 0.0)
            sleep(delay)

    raise AssertionError("A política de retry encerrou sem retorno ou erro.")
