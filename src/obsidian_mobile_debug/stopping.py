"""Stop on a signal at a safe moment, however and whenever the signal arrives.

Python runs a signal handler between any two steps of the main thread. Raising there
is the only way out of a blocking call, such as a page that never answers, but it is
not safe everywhere:

- Python's own ``subprocess`` and ``threading`` can be left with a lock taken. The
  process it belongs to then never seems to end, and omd waits for it forever.
- In a finalizer, Python prints the exception and carries on, so the signal is lost.

So a signal is first of all noted. While work is ``armed``, omd leaves at the next
safe moment, and keeps trying until it does.
"""

from __future__ import annotations

import contextlib
import signal
import sys
from collections.abc import Generator
from types import FrameType

# How soon to try again when the moment was not safe, or the exception got lost.
RETRY_SECONDS = 0.05
UNSAFE_MODULES = {"subprocess", "threading"}

_active: Signals | None = None


def active() -> Signals | None:
    """What handles stop signals now, if anything omd started has to be stopped."""
    return _active


class Signals:
    """Turns stop signals into SystemExit, but only while ``armed``.

    Starting and stopping processes happens unarmed: a signal then waits, so it
    can never land between creating a process and recording it, or cut a
    teardown short.
    """

    def __init__(self) -> None:
        self._armed = False
        self._pending: int | None = None

    @property
    def pending(self) -> bool:
        return self._pending is not None

    def receive(self, signum: int, frame: FrameType | None) -> None:
        if self._pending is None:
            self._pending = signum
        signal.setitimer(signal.ITIMER_REAL, RETRY_SECONDS, RETRY_SECONDS)
        self._retry(signal.SIGALRM, frame)

    def _retry(self, _signum: int, frame: FrameType | None) -> None:
        if self._armed and _is_safe(frame):
            self.exit_if_pending()

    def exit_if_pending(self) -> None:
        """Leave, unless omd is leaving already or asyncio is cancelling a task.

        Raising again would take the place of that exception, and asyncio reports a
        cancelled task that ends in another one. Should the cancellation turn out
        not to be the end, as with a timeout, the timer tries again.
        """
        if self._pending is not None and not _unwinding():
            raise SystemExit(128 + self._pending)

    @contextlib.contextmanager
    def paused(self) -> Generator[None]:
        """Make a signal wait until the block is done."""
        armed, self._armed = self._armed, False
        try:
            yield
        finally:
            self._armed = armed
        if armed:
            self.exit_if_pending()

    @contextlib.contextmanager
    def armed(self) -> Generator[None]:
        self._armed = True
        try:
            self.exit_if_pending()
            yield
        finally:
            self._armed = False


def _unwinding() -> bool:
    """Whether an exit or a cancellation is under way.

    The cleanup it runs can be handling an ordinary exception of its own by now.
    """
    current = sys.exception()
    while current:
        if not isinstance(current, Exception):
            return True
        current = current.__context__
    return False


def _is_safe(frame: FrameType | None) -> bool:
    """Whether what omd is calling right now can be cut off."""
    while frame:
        module = frame.f_globals.get("__name__", "")
        if module in UNSAFE_MODULES:
            return False
        if module.startswith(f"{__package__}."):
            break
        frame = frame.f_back
    return True


@contextlib.contextmanager
def stop_signals() -> Generator[Signals]:
    global _active
    signals = Signals()
    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # Under nohup, or in a script's background job, the signal is ignored
        # on purpose.
        if signal.getsignal(signum) is not signal.SIG_IGN:
            previous[signum] = signal.signal(signum, signals.receive)
    previous[signal.SIGALRM] = signal.signal(signal.SIGALRM, signals._retry)
    outer, _active = _active, signals
    try:
        yield signals
    finally:
        _active = outer
        # Before SIGALRM gets its default back, which ends the process.
        signal.setitimer(signal.ITIMER_REAL, 0)
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        # Also when something failed meanwhile: often because of the signal.
        signals.exit_if_pending()
