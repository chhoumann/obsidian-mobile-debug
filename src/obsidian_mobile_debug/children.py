"""The parts of ``subprocess`` omd uses, with a ``run`` that a stop signal can end.

``subprocess.run`` blocks inside code that a signal must not interrupt (see
``stopping``). This one waits in a loop of its own instead. It also ends what the
command has started: ``sdkmanager``, for one, is a script around the real installer.
"""

from __future__ import annotations

import signal
import subprocess
from collections.abc import Sequence
from subprocess import (
    DEVNULL,
    PIPE,
    STDOUT,
    CalledProcessError,
    CompletedProcess,
    Popen,
    TimeoutExpired,
)
from time import monotonic
from typing import Any

from .stopping import RETRY_SECONDS, Signals, active
from .terminal import end_session

__all__ = [
    "DEVNULL",
    "PIPE",
    "STDOUT",
    "CalledProcessError",
    "CompletedProcess",
    "Popen",
    "TimeoutExpired",
    "run",
]


# A killed process is gone at once, unless the kernel itself is stuck.
KILL_SECONDS = 1.0


def run(command: Sequence[Any], **options: Any) -> CompletedProcess[Any]:
    """``subprocess.run``, which also stops the command when omd is told to stop."""
    signals = active()
    if signals is None:
        return subprocess.run(command, **options)  # noqa: PLW1510
    with signals.paused():
        return _run(signals, command, **options)


def _run(
    signals: Signals,
    command: Sequence[Any],
    *,
    input: Any = None,
    capture_output: bool = False,
    timeout: float | None = None,
    check: bool = False,
    **options: Any,
) -> CompletedProcess[Any]:
    if capture_output:
        options |= {"stdout": PIPE, "stderr": PIPE}
    # In a session of its own a command cannot read from our terminal.
    options["stdin"] = DEVNULL if input is None else PIPE
    end = None if timeout is None else monotonic() + timeout
    with Popen(command, start_new_session=True, **options) as process:
        while True:
            left = RETRY_SECONDS if end is None else max(0.0, end - monotonic())
            try:
                output, errors = process.communicate(input, min(RETRY_SECONDS, left))
                break
            except TimeoutExpired as exc:
                input = None
                late = end is not None and monotonic() >= end
                if signals.pending or late:
                    end_session(process, KILL_SECONDS, (signal.SIGKILL,))
                    signals.exit_if_pending()
                if late:
                    raise TimeoutExpired(command, timeout or 0.0, exc.output) from None
    result = CompletedProcess(command, process.returncode, output, errors)
    if check:
        result.check_returncode()
    return result
