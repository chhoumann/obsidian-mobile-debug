"""Run a command in a session of its own, with a terminal of its own if we have one.

A shell puts each background job in a new process group, but every job stays in
the shell's session. A command that owns its session can therefore be ended with
everything it started, and nothing else: in the session of the user's terminal,
those jobs would be mixed with the user's own.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pty
import select
import signal
import subprocess
import sys
import termios
import time
import tty
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import stopping


def _have_terminal() -> bool:
    """Whether we may use the terminal: not when redirected or put in the background."""
    return (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    )


class Command:
    """A running command, connected to our terminal when we have one."""

    def __init__(self, argv: Sequence[str]):
        self._primary: int | None = None
        if not _have_terminal():
            self.process = subprocess.Popen(argv, start_new_session=True)
            return
        self._primary, secondary = pty.openpty()
        self._copy_size()
        try:
            self.process = subprocess.Popen(
                argv,
                stdin=secondary,
                stdout=secondary,
                stderr=secondary if sys.stderr.isatty() else None,
                start_new_session=True,
                # Makes the new terminal the session's own, for job control and
                # /dev/tty. omd has no threads for this to deadlock with.
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),  # noqa: PLW1509
            )
        except BaseException:
            self._close()
            raise
        finally:
            os.close(secondary)

    def wait(self) -> int:
        """Wait for the command, passing keys and output between the terminals."""
        if self._primary is not None:
            self._relay(self._primary)
        # Not process.wait(), which a stop signal cannot interrupt safely.
        while (code := self.process.poll()) is None:
            time.sleep(0.05)
        # Shells report a child killed by signal n as 128+n.
        return code if code >= 0 else 128 - code

    def end(self, timeout: float) -> None:
        """Stop whatever is left of the command and everything it started."""
        # Closing a terminal window hangs up on its shell, which ignores SIGTERM.
        first = (signal.SIGTERM,)
        if self._primary is not None:
            first = (signal.SIGHUP, signal.SIGTERM)
            self._close()
        end_session(self.process, timeout, first)

    def _close(self) -> None:
        if self._primary is not None:
            os.close(self._primary)
            self._primary = None

    def _copy_size(self, *_signal: Any) -> None:
        if self._primary is not None:
            size = termios.tcgetwinsize(sys.stdin)
            termios.tcsetwinsize(self._primary, size)

    def _relay(self, primary: int) -> None:
        keyboard, screen = sys.stdin.fileno(), sys.stdout.fileno()
        settings = termios.tcgetattr(keyboard)
        resized = signal.signal(signal.SIGWINCH, self._copy_size)
        try:
            # Every key, Ctrl-C included, is for the command's own terminal.
            tty.setraw(keyboard, termios.TCSANOW)
            sources = [keyboard, primary]
            last_words = None
            while True:
                ended = self.process.poll() is not None
                if ended and last_words is None:
                    last_words = time.monotonic() + 1
                ready, _, _ = select.select(sources, [], [], 0 if ended else 0.1)
                output = _read(primary) if primary in ready else b""
                if output:
                    _write(screen, output)
                    # Show the rest of what an ended command said, but do not
                    # wait for a background job that keeps talking.
                    if last_words is None or time.monotonic() < last_words:
                        continue
                if ended:
                    return
                if primary in ready:  # closed by a command that is still running
                    time.sleep(0.1)
                if keyboard in ready:
                    keys = _read(keyboard)
                    if not keys:  # our own terminal is gone
                        return self._close()
                    _write(primary, keys)
        finally:
            signals = stopping.active()
            with signals.paused() if signals else contextlib.nullcontext():
                signal.signal(signal.SIGWINCH, resized)
                with contextlib.suppress(termios.error):
                    # Not TCSADRAIN: on macOS that waits until the output has been
                    # read, and a signal meanwhile would leave the terminal raw.
                    termios.tcsetattr(keyboard, termios.TCSANOW, settings)


def _read(terminal: int) -> bytes:
    """What a terminal has to say; nothing once its other end is closed."""
    try:
        return os.read(terminal, 65536)
    except OSError:  # Linux; macOS reports an end of file
        return b""


def _write(terminal: int, data: bytes) -> None:
    # The other end may close at any time, which the next read reports.
    with contextlib.suppress(OSError):
        while data:
            data = data[os.write(terminal, data) :]


def end_session(
    leader: subprocess.Popen[Any],
    timeout: float,
    first: Sequence[signal.Signals] = (signal.SIGTERM,),
) -> None:
    """Stop a process started with ``start_new_session`` and its whole session.

    The leader may have exited already. Its PID, which names the session, is not
    given to another process while anything in the session is alive.
    """
    # A stopped job acts on the first signals only once it continues.
    for signals in ((*first, signal.SIGCONT), (signal.SIGKILL,)):
        told: set[int] = set()
        deadline = time.monotonic() + timeout
        while members := _session_members(leader):
            for pid in members - told:
                for signum in signals:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signum)
            told |= members
            if time.monotonic() > deadline:
                break
            time.sleep(0.05)
    leader.wait()


def _session_members(leader: subprocess.Popen[Any]) -> set[int]:
    leader.poll()  # an exited leader counts as a member until it is reaped
    members = set()
    for pid in _all_pids():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if os.getsid(pid) == leader.pid:
                members.add(pid)
    return members


def _all_pids() -> list[int]:
    if Path("/proc/self").exists():
        return [int(name) for name in os.listdir("/proc") if name.isdigit()]
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid="], check=True, capture_output=True, text=True
    )
    return [int(pid) for pid in listing.stdout.split()]
