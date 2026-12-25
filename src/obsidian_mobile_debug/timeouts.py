"""Optional per-operation timeout scoped to one CLI invocation."""

from contextvars import ContextVar
from time import monotonic

operation_timeout: ContextVar[float | None] = ContextVar(
    "operation_timeout", default=None
)


def timeout_seconds(explicit: float | None = None) -> float | None:
    return explicit if explicit is not None else operation_timeout.get()


class Deadline:
    """Share one wait budget across retries, subprocesses and sleeps."""

    def __init__(self, seconds: float | None = None):
        self.seconds = timeout_seconds(seconds)
        self.end = None if self.seconds is None else monotonic() + self.seconds

    def remaining(self) -> float | None:
        return None if self.end is None else max(0.0, self.end - monotonic())

    def expired(self) -> bool:
        return self.remaining() == 0

    def delay(self, interval: float) -> float:
        remaining = self.remaining()
        return interval if remaining is None else min(interval, remaining)
