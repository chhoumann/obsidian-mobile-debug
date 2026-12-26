"""How long one CLI invocation waits, and what it says meanwhile."""

import contextlib
import json
import sys
import threading
from collections.abc import Callable, Generator
from contextvars import ContextVar
from time import monotonic

operation_timeout: ContextVar[float | None] = ContextVar(
    "operation_timeout", default=None
)
json_output: ContextVar[bool] = ContextVar("json_output", default=False)

# Only decides when to say something, never when to stop. Ordinary waits are over by
# then: an iPhone 17 Pro Max took about 10.3s to accept nearly every new connection,
# and the slowest vault switch on an Android emulator took 5s.
NOTICE_SECONDS = 15.0
_waiting: ContextVar[bool] = ContextVar("waiting", default=False)


def timeout_seconds(explicit: float | None = None) -> float | None:
    return explicit if explicit is not None else operation_timeout.get()


@contextlib.contextmanager
def waiting(what: str | Callable[[], str], fix: str = "") -> Generator[None]:
    """Say on stderr what is being waited for, and what helps, if it takes long.

    Waits have no limit by default, so this is what keeps them from looking dead. It
    runs on a thread because some waits block the event loop. A wait inside another
    stays quiet: the outer one knows what the user asked for.
    """
    if _waiting.get():
        yield
        return
    as_json = json_output.get()

    def say() -> None:
        goal = what if isinstance(what, str) else what()
        text = " ".join(
            filter(None, [f"Still waiting for {goal}.", fix, "Press Ctrl+C to stop."])
        )
        line = json.dumps({"waiting": text}, ensure_ascii=False) if as_json else text
        print(line, file=sys.stderr, flush=True)

    timer = threading.Timer(NOTICE_SECONDS, say)
    timer.daemon = True
    timer.start()
    token = _waiting.set(True)
    try:
        yield
    finally:
        timer.cancel()
        # terminal.Command forks, which is only safe without other threads.
        timer.join()
        _waiting.reset(token)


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
