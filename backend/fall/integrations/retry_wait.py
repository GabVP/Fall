import math
from time import sleep


class RetryDeferredError(RuntimeError):
    def __init__(self, seconds: float | None = None) -> None:
        super().__init__(
            "A espera exigida excede o limite operacional; retome a execução mais tarde."
        )
        self.retry_after_seconds = (
            seconds
            if seconds is not None and math.isfinite(seconds) and seconds > 0
            else None
        )


def wait_for_retry(seconds: float, *, limit_seconds: float = 60) -> None:
    if not math.isfinite(seconds) or seconds < 0 or seconds > limit_seconds:
        raise RetryDeferredError(seconds)
    sleep(seconds)
