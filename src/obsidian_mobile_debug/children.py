"""The parts of ``subprocess`` omd uses, with a ``run`` that a stop signal can end.

``subprocess.run`` blocks inside code that a signal must not interrupt (see
``stopping``). This one waits in a loop of its own instead.
"""

from __future__ import annotations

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
    if input is not None:
        options["stdin"] = PIPE
    end = None if timeout is None else monotonic() + timeout
    with Popen(command, **options) as process:
        while True:
            left = RETRY_SECONDS if end is None else max(0.0, end - monotonic())
            try:
                output, errors = process.communicate(input, min(RETRY_SECONDS, left))
                break
            except TimeoutExpired as exc:
                input = None
                if signals.pending:
                    process.kill()
                    signals.exit_if_pending()
                if end is not None and monotonic() >= end:
                    process.kill()
                    raise TimeoutExpired(command, timeout or 0.0, exc.output) from None
    result = CompletedProcess(command, process.returncode, output, errors)
    if check:
        result.check_returncode()
    return result
