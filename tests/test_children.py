"""``children.run`` behaves like ``subprocess.run`` while omd listens for signals."""

import asyncio
import contextlib
import gc
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from obsidian_mobile_debug import children
from obsidian_mobile_debug.stopping import stop_signals


@pytest.fixture(params=[False, True], ids=["plain", "listening"])
def run(request):
    if not request.param:
        yield children.run
        return
    with stop_signals() as signals, signals.armed():
        yield children.run


def python(code):
    return [sys.executable, "-c", code]


def test_it_passes_input_and_returns_both_outputs(run):
    code = "import sys; print(sys.stdin.read()); sys.exit('problem')"
    done = run(python(code), input="x" * 200_000, capture_output=True, text=True)
    assert done.stdout == "x" * 200_000 + "\n"
    assert (done.stderr, done.returncode) == ("problem\n", 1)


def test_it_waits_for_a_command_that_closed_its_output(run):
    code = "import os, time; os.close(1); time.sleep(0.3); os._exit(3)"
    assert run(python(code), stdout=children.PIPE).returncode == 3


def test_check_raises_with_the_output(run):
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        run(python("print('why'); exit(4)"), check=True, capture_output=True)
    assert (excinfo.value.returncode, excinfo.value.stdout) == (4, b"why\n")


def test_the_time_limit_ends_the_command(run):
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        run(python("import time; time.sleep(60)"), timeout=0.3)
    assert excinfo.value.timeout == pytest.approx(0.3, abs=0.01)
    assert time.monotonic() - started < 10


def test_a_signal_ends_a_command_that_would_run_on():
    code = f"import os, time; os.kill(os.getppid(), {signal.SIGTERM}); time.sleep(60)"
    started = time.monotonic()
    with (
        pytest.raises(SystemExit) as excinfo,
        stop_signals() as signals,
        signals.armed(),
    ):
        children.run(python(code))
    assert excinfo.value.code == 128 + signal.SIGTERM
    assert time.monotonic() - started < 10


def test_a_signal_is_not_forgotten_when_the_command_it_hits_fails():
    code = f"import os; os.kill(os.getppid(), {signal.SIGTERM}); os._exit(1)"
    carried_on = False
    with (
        pytest.raises(SystemExit) as excinfo,
        stop_signals() as signals,
        signals.armed(),
    ):
        with contextlib.suppress(subprocess.CalledProcessError):
            children.run(python(code), check=True)
        time.sleep(1)
        carried_on = True
    assert excinfo.value.code == 128 + signal.SIGTERM
    assert not carried_on, "omd forgot the signal"


def test_a_signal_during_a_cancellation_that_is_not_the_end_still_stops_omd():
    carried_on = False

    async def work():
        nonlocal carried_on
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.05):
                try:
                    await asyncio.sleep(60)
                finally:
                    signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(1)
        carried_on = True

    with (
        pytest.raises(SystemExit) as excinfo,
        stop_signals() as signals,
        signals.armed(),
    ):
        asyncio.run(work())
    assert excinfo.value.code == 128 + signal.SIGTERM
    assert not carried_on, "omd took the timeout's cancellation for its own exit"


def test_a_slow_command_in_the_cleanup_does_not_replace_the_cancellation(caplog):
    async def work():
        try:
            await asyncio.sleep(60)
        finally:
            children.run(python("import time; time.sleep(1)"))

    with (
        pytest.raises(SystemExit),
        stop_signals() as signals,
        signals.armed(),
    ):
        threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM)).start()
        asyncio.run(work())
    gc.collect()  # asyncio reports a failed task once it is thrown away
    assert "never retrieved" not in caplog.text
