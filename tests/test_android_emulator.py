"""The throwaway emulator: isolation, exit codes, and a teardown that always runs."""

import contextlib
import fcntl
import itertools
import json
import os
import pty
import random
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path

import pytest
from fake_cdp import cdp_server
from fake_phone import FakePhone
from fake_sdk import FakeSdk, alive, write_tool

from obsidian_mobile_debug import android_emulator, android_sdk, device
from obsidian_mobile_debug.cli import main
from obsidian_mobile_debug.timeouts import Deadline


@pytest.fixture(autouse=True)
def interactive_sigint():
    # A test runner started in the background inherits SIGINT as ignored.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, previous)


@pytest.fixture
def sdk(tmp_path, monkeypatch):
    kvm = tmp_path / "kvm"
    kvm.touch()
    monkeypatch.setattr(android_sdk, "KVM", kvm)
    monkeypatch.setenv("OMD_ANDROID_STATE_DIR", str(tmp_path / "state"))
    # Port locks live in the state directory, so test runs cannot see each other's.
    # Workers of one run share the ports out; separate runs pick at random.
    worker = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0")[2:])
    workers = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
    ports = android_emulator.CONSOLE_PORTS[worker::workers]
    monkeypatch.setattr(
        android_emulator, "CONSOLE_PORTS", random.sample(ports, len(ports))
    )
    monkeypatch.setattr(android_emulator, "BOOT_POLL_SECONDS", 0.05)
    # A developer's own adb setup, none of which may reach the emulator.
    monkeypatch.setenv("ANDROID_ADB_SERVER_PORT", "5037")
    monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:5037")
    monkeypatch.setenv("ANDROID_SERIAL", "MY-PHONE")
    monkeypatch.setenv("OMD_DEVICE", "MY-PHONE")
    return FakeSdk(tmp_path)


@pytest.fixture
def obsidian(monkeypatch):
    monkeypatch.setattr(device, "Deadline", lambda: Deadline(10.0))
    phone = FakePhone(None, set(), plugins=("demo-plugin",))
    with cdp_server(phone.ev) as port:
        monkeypatch.setenv("OMD_FAKE_CDP_PORT", str(port))
        yield phone


def assert_nothing_left(sdk, tmp_path):
    assert sdk.running() == [], "the run left processes behind"
    leftovers = [p.name for p in (tmp_path / "state/throwaway").iterdir() if p.is_dir()]
    assert leftovers == [], "the run left its workspace behind"


def run_in_emulator(sdk, *command):
    return main(["android", "emulator", *sdk.flags, "--", *command])


def python(code):
    return [sys.executable, "-c", code]


def test_command_sees_only_the_throwaway_emulator(sdk, obsidian, tmp_path, capsys):
    before = dict(os.environ)
    seen = tmp_path / "seen.json"
    code = f"import json, os; json.dump(dict(os.environ), open({str(seen)!r}, 'w')); raise SystemExit(7)"
    assert run_in_emulator(sdk, *python(code)) == 7, "the command's exit code was lost"

    env = json.loads(seen.read_text())
    serial = env["OMD_DEVICE"]
    assert serial == env["ANDROID_SERIAL"] and serial.startswith("emulator-")
    assert env["ANDROID_ADB_SERVER_PORT"] != "5037"
    assert "ADB_SERVER_SOCKET" not in env, "adb would use the developer's own server"
    assert env["PATH"].split(os.pathsep)[0] == str(sdk.adb.parent)
    assert env["HOME"] == before["HOME"], "the command lost the developer's HOME"
    assert dict(os.environ) == before

    server = sdk.started("server")
    assert server["args"][:2] == ["--one-device", serial]
    assert server["env"]["ADB_LOCAL_TRANSPORT_MAX_PORT"] == "5553"
    assert server["env"]["ADB_MDNS_AUTO_CONNECT"] == "0"
    emulator = sdk.started("emulator")
    for flag in ("-no-window", "-no-audio", "-no-snapshot", "-no-metrics", "-no-sim"):
        assert flag in emulator["args"]
    workspace = str(tmp_path / "state/throwaway")
    for name in ("HOME", "ANDROID_AVD_HOME", "ANDROID_EMULATOR_HOME"):
        assert emulator["env"][name].startswith(workspace), f"{name} is not private"
    assert_nothing_left(sdk, tmp_path)
    kept = re.search(r"Kept Android's log: (.+)", capsys.readouterr().err)
    assert kept, "a failed command lost Android's log"
    assert "FATAL EXCEPTION" in Path(kept[1]).read_text()


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_a_stop_signal_erases_the_emulator(sdk, obsidian, tmp_path, name):
    handler = signal.getsignal(signal.Signals[name])
    code = (
        f"import os, signal, time; os.kill(os.getppid(), signal.{name}); time.sleep(60)"
    )
    with pytest.raises(SystemExit) as excinfo:
        run_in_emulator(sdk, *python(code))
    assert excinfo.value.code == 128 + signal.Signals[name]
    assert signal.getsignal(signal.Signals[name]) is handler
    assert_nothing_left(sdk, tmp_path)


def test_a_stop_signal_while_booting_erases_the_emulator(sdk, tmp_path):
    (sdk.state / "signal-during-boot").touch()
    with pytest.raises(SystemExit) as excinfo:
        run_in_emulator(sdk, "true")
    assert excinfo.value.code == 128 + signal.SIGTERM
    assert_nothing_left(sdk, tmp_path)


def test_a_stop_is_done_before_a_job_runner_loses_patience(sdk, obsidian, tmp_path):
    # The real emulator ignores SIGTERM during the first seconds of its boot.
    (sdk.state / "emulator-ignores-sigterm").touch()
    stopped = tmp_path / "stopped"
    script = f"trap '' TERM; kill -TERM $PPID; touch {stopped}; sleep 300; sleep 300"
    with pytest.raises(SystemExit):
        run_in_emulator(sdk, "sh", "-c", script)
    took = time.time() - stopped.stat().st_mtime
    assert took < 10, f"omd took {took:.1f}s, and a runner may kill it after 10"
    assert_nothing_left(sdk, tmp_path)


def test_an_emulator_that_dies_while_booting_shows_its_log(sdk, tmp_path, capsys):
    (sdk.state / "emulator-dies").touch()
    assert run_in_emulator(sdk, "true") == 1
    error = capsys.readouterr().err
    assert "could not allocate guest memory" in error
    assert "omd android doctor" in error
    assert_nothing_left(sdk, tmp_path)


def test_play_services_are_off_before_obsidian_opens(sdk, obsidian):
    # Android kills Obsidian along with a Play services process that stalls.
    assert run_in_emulator(sdk, "true") == 0
    commands = sdk.device_commands()
    off = "shell pm disable-user --user 0 com.google.android.gms"
    assert off in commands, "Play services can take Obsidian down"
    opened = "shell am start -n md.obsidian/.MainActivity"
    assert commands.index(off) < commands.index(opened)
    quiet = "shell settings put global heads_up_notifications_enabled 0"
    assert quiet in commands, "apps that miss Play services cover Obsidian's toolbar"
    assert commands.index(quiet) < commands.index(off)


def test_a_failed_run_keeps_androids_log(sdk, tmp_path):
    report = {}
    with (
        pytest.raises(RuntimeError),
        android_emulator.throwaway_emulator(
            sdk=str(sdk.root),
            apk=str(sdk.apk),
            bundle="md.obsidian",
            report=report,
            progress=android_emulator.Progress(quiet=True),
        ),
    ):
        raise RuntimeError("Obsidian died")
    assert "FATAL EXCEPTION" in Path(report["failureLogcat"]).read_text()
    assert_nothing_left(sdk, tmp_path)


def test_a_closed_terminal_does_not_stop_the_teardown(sdk, tmp_path, monkeypatch):
    class ClosedTerminal:
        def write(self, _text):
            raise OSError("Input/output error")

        flush = write

    with (
        contextlib.suppress(OSError),
        android_emulator.throwaway_emulator(
            sdk=str(sdk.root),
            apk=str(sdk.apk),
            bundle="md.obsidian",
            report={},
            progress=android_emulator.Progress(quiet=False),
        ),
    ):
        monkeypatch.setattr(sys, "stderr", ClosedTerminal())
    assert_nothing_left(sdk, tmp_path)


def test_a_device_adb_lost_during_a_slow_boot_is_announced_again(
    sdk, obsidian, monkeypatch
):
    monkeypatch.setattr(android_emulator, "BOOT_TIMEOUT", 15.0)
    (sdk.state / "transport-lost").touch()
    assert run_in_emulator(sdk, "true") == 0, "adb never got the emulator back"
    emulator = sdk.started("emulator")["args"]
    adb_port = int(emulator[emulator.index("-port") + 1]) + 1
    announced = (sdk.state / "announced").read_text()
    assert announced.startswith(f"0012host:emulator:{adb_port}")


def test_a_signal_never_interrupts_starting_or_stopping():
    reached = []
    with (
        pytest.raises(SystemExit) as excinfo,
        android_emulator.stop_signals() as signals,
    ):
        signal.raise_signal(signal.SIGTERM)  # not armed: recorded, not raised
        time.sleep(0.2)
        reached.append("the end of what was starting")
        try:
            with signals.armed():
                reached.append("more work")
        finally:
            signal.raise_signal(signal.SIGTERM)  # a second Ctrl-C during teardown
            time.sleep(0.2)
            reached.append("the end of the teardown")
    assert excinfo.value.code == 128 + signal.SIGTERM
    assert reached == ["the end of what was starting", "the end of the teardown"]


def test_ignored_signals_stay_ignored(monkeypatch):
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with android_emulator.stop_signals():
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN, "nohup was undone"
    finally:
        signal.signal(signal.SIGHUP, previous)


def free_port_pairs(count):
    """Console ports whose pair is free on this machine right now."""
    pairs = (port for port in range(20000, 30000, 2) if _pair_is_free(port))
    return list(itertools.islice(pairs, count))


def _pair_is_free(port):
    return android_emulator._is_free(port) and android_emulator._is_free(port + 1)


def test_workspace_skips_ports_in_use_and_clears_a_killed_runs_files(
    monkeypatch, tmp_path
):
    first, second, third = ports = free_port_pairs(3)
    monkeypatch.setattr(android_emulator, "CONSOLE_PORTS", ports)
    leftover = tmp_path / str(third) / "avd/userdata.img"
    leftover.parent.mkdir(parents=True)
    leftover.touch()
    with (
        (tmp_path / f"{first}.lock").open("w") as other_run,
        contextlib.closing(socket.create_server(("127.0.0.1", second + 1))),
    ):
        fcntl.flock(other_run, fcntl.LOCK_EX)
        with android_emulator.reserve_workspace(tmp_path) as (port, workspace):
            assert port == third
            assert list(workspace.iterdir()) == []


def test_ports_stay_out_of_the_range_other_adb_servers_adopt():
    adb_ports = [console + 1 for console in android_emulator.CONSOLE_PORTS]
    assert min(adb_ports) > 5585
    assert max(android_emulator.CONSOLE_PORTS) <= 5682


def test_adb_and_omd_run_without_either_on_the_hosts_path(
    sdk, obsidian, monkeypatch, tmp_path
):
    # What `omd` finds beside its own interpreter, as uv, pipx and venvs lay it out.
    bin_dir = tmp_path / "installed/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "omd").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "omd").chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(bin_dir / "python"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert run_in_emulator(sdk, "adb", "version") == 0
    assert run_in_emulator(sdk, "omd", "android", "pages") == 0


def test_a_stop_signal_reaches_the_commands_own_children(sdk, obsidian, tmp_path):
    pid_file = tmp_path / "descendant"
    script = f"sleep 300 & echo $! > {pid_file}; kill -TERM $PPID; wait"
    with pytest.raises(SystemExit) as excinfo:
        run_in_emulator(sdk, "sh", "-c", script)
    assert excinfo.value.code == 128 + signal.SIGTERM
    assert not still_running(int(pid_file.read_text())), "a descendant was orphaned"


def test_background_processes_end_with_the_command(sdk, obsidian, tmp_path):
    pid_file = tmp_path / "descendant"
    assert run_in_emulator(sdk, "sh", "-c", f"sleep 300 & echo $! > {pid_file}") == 0
    assert not still_running(int(pid_file.read_text())), "a descendant was orphaned"


class Terminal:
    """``omd android emulator`` in a real terminal, as someone would use it."""

    def __init__(self, sdk, *command, size=(24, 80), through=None, setup=""):
        self.primary, secondary = pty.openpty()
        termios.tcsetwinsize(secondary, size)
        code = (
            "import pathlib, sys; "
            "from obsidian_mobile_debug import android_emulator, android_sdk, cli; "
            f"android_sdk.KVM = pathlib.Path({str(android_sdk.KVM)!r}); "
            f"android_emulator.CONSOLE_PORTS = {android_emulator.CONSOLE_PORTS!r}; "
            f"exec({setup!r}); "
            "sys.exit(cli.main(sys.argv[1:]))"
        )
        argv = [sys.executable, "-c", code, "android", "emulator", *sdk.flags]
        argv += command
        if through:
            # What an interactive shell does for `omd ... &`.
            through.write_text(
                f'set -m; {shlex.join(argv)} & wait $!; echo "background exit $?"'
            )
            argv = ["bash", str(through)]
        self.process = subprocess.Popen(
            argv,
            stdin=secondary,
            stdout=secondary,
            stderr=secondary,
            env=os.environ | {"SHELL": "/bin/bash", "HOME": str(sdk.state)},
            start_new_session=True,
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),  # noqa: PLW1509
        )
        os.close(secondary)
        self.output = ""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.stop()  # does nothing once the test has passed
        self.close()

    def close(self):
        if self.primary is not None:
            os.close(self.primary)
        self.primary = None

    def _read(self):
        if self.primary is None:
            time.sleep(0.2)
        elif select.select([self.primary], [], [], 0.2)[0]:
            # Linux reports a terminal nobody has open any more as an error.
            with contextlib.suppress(OSError):
                self.output += os.read(self.primary, 4096).decode(errors="replace")

    def settings(self):
        assert self.primary is not None
        return termios.tcgetattr(self.primary)

    def expect(self, text):
        deadline = time.monotonic() + 30
        while text not in self.output:
            assert time.monotonic() < deadline, f"no {text!r} in {self.output!r}"
            self._read()
        self.output = self.output.split(text, 1)[1]

    def stop(self):
        """Send SIGTERM and return the exit code."""
        self.process.terminate()
        return self.wait()

    def wait(self):
        deadline = time.monotonic() + 30
        # macOS keeps a process until its terminal output has been read.
        while self.process.poll() is None:
            self._read()
            if time.monotonic() > deadline:
                self.process.kill()
                pytest.fail(f"omd did not stop: {self.output!r}")
        return self.process.returncode

    def type(self, keys):
        assert self.primary is not None
        os.write(self.primary, keys.encode())


def test_the_shell_works_like_a_terminal_and_ends_with_its_jobs(
    sdk, obsidian, tmp_path
):
    pid_file = tmp_path / "job"
    with Terminal(sdk) as terminal:
        terminal.expect("exit the shell to erase the emulator")
        # The shell echoes what is typed, so expect only what it has to work out.
        terminal.type("PS1=prompt-$((40 + 2))-\n")
        terminal.expect("prompt-42-")
        terminal.type(f"sleep 300 & echo $! > {pid_file}\n")
        terminal.type("case $- in *m*) echo job-control-$((40 + 1));; esac\n")
        terminal.expect("job-control-41")
        terminal.expect("prompt-42-")
        terminal.type("\x03")  # Ctrl-C at the prompt
        time.sleep(0.5)
        terminal.type("\n")  # bash may hold the interrupt until the next key
        terminal.expect("prompt-42-")
        terminal.type("echo still-$((40 + 3))\n")
        terminal.expect("still-43")
        assert terminal.process.poll() is None, "Ctrl-C at the prompt ended omd"
        assert terminal.stop() == 128 + signal.SIGTERM
    assert not still_running(int(pid_file.read_text())), "a shell job was orphaned"
    assert_nothing_left(sdk, tmp_path)


@pytest.mark.parametrize(
    "job",
    ["sleep 300 &", "nohup sleep 300 >/dev/null 2>&1 &", "yes &"],
    ids=["job", "nohup", "still-printing"],
)
def test_jobs_left_in_the_background_end_with_the_shell(sdk, obsidian, tmp_path, job):
    pid_file = tmp_path / "job"
    with Terminal(sdk) as terminal:
        terminal.expect("exit the shell to erase the emulator")
        terminal.type(f"{job} echo $! > {pid_file}; exit\n")
        assert terminal.wait() == 0
    assert not still_running(int(pid_file.read_text())), "a background job was orphaned"
    assert_nothing_left(sdk, tmp_path)


def test_closing_the_terminal_window_erases_the_emulator(sdk, obsidian, tmp_path):
    pid_file = tmp_path / "job"
    with Terminal(sdk) as terminal:
        terminal.expect("exit the shell to erase the emulator")
        terminal.type(f"sleep 300 & echo $! > {pid_file}; echo up-$((40 + 2))\n")
        terminal.expect("up-42")
        terminal.close()
        assert terminal.process.wait(30) != 0
    assert not still_running(int(pid_file.read_text())), "a background job was orphaned"
    assert_nothing_left(sdk, tmp_path)


def test_a_command_gets_the_size_of_the_terminal_and_can_ask_questions(sdk, obsidian):
    script = "stty size; read answer < /dev/tty; echo got-$answer"
    with Terminal(sdk, "--", "sh", "-c", script, size=(33, 101)) as terminal:
        before = terminal.settings()
        terminal.expect("33 101")
        terminal.type("yes\n")
        terminal.expect("got-yes")
        assert terminal.wait() == 0
        assert terminal.settings() == before, "omd left the terminal in raw mode"


def test_a_stop_restores_a_terminal_that_is_behind_with_the_output(sdk, obsidian):
    # macOS lets a program wait here until its output has been read.
    script = "echo ready; while :; do echo a line that nobody reads; done"
    with Terminal(sdk, "--", "sh", "-c", script) as terminal:
        before = terminal.settings()
        terminal.expect("ready")
        time.sleep(1)  # the terminal's buffer is full by now
        terminal.process.terminate()
        time.sleep(1)
        assert terminal.wait() == 128 + signal.SIGTERM
        assert terminal.settings() == before, "omd left the terminal in raw mode"


def test_a_run_in_the_background_is_not_suspended(sdk, obsidian, tmp_path):
    script = tmp_path / "background.sh"
    with Terminal(sdk, "--", "sh", "-c", "exit 7", through=script) as terminal:
        terminal.expect("background exit 7")


# Run inside omd: sends signals the moment ``subprocess`` has taken the lock that
# Popen.poll() works under, while ``where`` is waiting for a process.
SIGNAL_INSIDE_POLL = """
import signal, sys

def watch(frame, event, called):
    if event != "c_return" or called.__name__ != "acquire":
        return
    if frame.f_globals["__name__"] != "subprocess":
        return
    while frame and frame.f_code.co_name != {where!r}:
        frame = frame.f_back
    if frame:
        sys.setprofile(None)
        for name in {names!r}:
            signal.raise_signal(signal.Signals[name])

signal.signal(signal.SIGINT, signal.default_int_handler)
sys.setprofile(watch)
"""
# A test runner started in the background passes SIGINT on as ignored.
INTERRUPTIBLE = (
    "import signal; signal.signal(signal.SIGINT, signal.default_int_handler)"
)


def start_omd(sdk, *argv, setup="", **options):
    """omd in a process of its own, against the fake SDK."""
    code = (
        "import pathlib, sys; "
        "from obsidian_mobile_debug import android_emulator, android_sdk, cli; "
        f"android_sdk.KVM = pathlib.Path({str(android_sdk.KVM)!r}); "
        f"android_emulator.CONSOLE_PORTS = {android_emulator.CONSOLE_PORTS!r}; "
        f"exec({setup!r}); "
        "sys.exit(cli.main(sys.argv[1:]))"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code, "android", *argv],
        stdin=subprocess.DEVNULL,
        **options,
    )


def stop_inside_poll(sdk, where, names, *argv):
    """omd's exit code when ``names`` arrive inside Popen.poll(), called by ``where``."""
    setup = SIGNAL_INSIDE_POLL.format(where=where, names=names)
    omd = start_omd(sdk, *argv, setup=setup)
    try:
        return omd.wait(30)
    except subprocess.TimeoutExpired:
        pytest.fail("omd never stopped: the signal left a lock of Popen's taken")
    finally:
        omd.kill()


@pytest.mark.parametrize("names", [("SIGTERM",), ("SIGINT",), ("SIGINT", "SIGTERM")])
def test_a_signal_inside_poll_while_booting_stops_omd(sdk, tmp_path, names):
    argv = ["emulator", *sdk.flags, "--", "true"]
    code = stop_inside_poll(sdk, "_wait_for_boot", names, *argv)
    assert code == 128 + signal.Signals[names[0]]
    assert_nothing_left(sdk, tmp_path)


@pytest.mark.parametrize("names", [("SIGTERM",), ("SIGINT",), ("SIGINT", "SIGTERM")])
def test_a_signal_inside_poll_while_a_command_runs_stops_omd(
    sdk, obsidian, tmp_path, names
):
    setup = SIGNAL_INSIDE_POLL.format(where="_relay", names=names)
    pid_file = tmp_path / "descendant"
    script = f"sleep 300 & echo $! > {pid_file}; wait"
    with Terminal(sdk, "--", "sh", "-c", script, setup=setup) as terminal:
        assert terminal.wait() == 128 + signal.Signals[names[0]]
    if pid_file.exists() and (pid := pid_file.read_text().strip()):
        assert not still_running(int(pid)), "the command's own child was orphaned"
    assert_nothing_left(sdk, tmp_path)


@pytest.mark.parametrize("names", [("SIGTERM",), ("SIGINT",)])
def test_a_signal_inside_poll_while_adb_runs_under_a_time_limit_stops_omd(
    sdk, obsidian, plugin, tmp_path, names
):
    argv = ["verify", "--ephemeral", "--timeout", "20", *sdk.flags, *plugin]
    code = stop_inside_poll(sdk, "run_adb", names, *argv)
    assert code == 128 + signal.Signals[names[0]]
    assert_nothing_left(sdk, tmp_path)


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"])
@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["text", "json"])
def test_stopping_verify_prints_no_traceback(
    sdk, obsidian, plugin, tmp_path, monkeypatch, name, flags
):
    probing, stopped = threading.Event(), threading.Event()

    def evaluate(expr):
        if "core_smoke" in expr:
            probing.set()
            stopped.wait(60)
        return obsidian.ev(expr)

    argv = ["verify", "--ephemeral", *sdk.flags, *plugin, *flags]
    pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    with cdp_server(evaluate) as port:
        monkeypatch.setenv("OMD_FAKE_CDP_PORT", str(port))
        omd = start_omd(sdk, *argv, setup=INTERRUPTIBLE, **pipes)
        try:
            assert probing.wait(30), "the probe never ran"
            omd.send_signal(signal.Signals[name])
            output, errors = omd.communicate(timeout=30)
        finally:
            omd.kill()
            stopped.set()
    assert "Traceback" not in errors and "never retrieved" not in errors, errors
    assert omd.returncode == 128 + signal.Signals[name]
    report = json.loads(output)
    assert report["error"] == "interrupted"
    assert report["device"]["emulator"]["teardown"]["workspaceRemoved"] is True
    if flags:
        assert errors == ""
    assert_nothing_left(sdk, tmp_path)


@pytest.mark.parametrize("names", [("SIGTERM",), ("SIGTERM", "SIGINT")])
def test_a_signal_during_the_teardown_waits_for_it(sdk, obsidian, tmp_path, names):
    argv = ["emulator", *sdk.flags, "--", "true"]
    code = stop_inside_poll(sdk, "end_session", names, *argv)
    assert code == 128 + signal.Signals[names[0]]
    assert_nothing_left(sdk, tmp_path)


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"])
def test_a_signal_before_the_boot_stops_what_is_running(sdk, tmp_path, name):
    pid_file = tmp_path / "apksigner"
    write_tool(
        sdk.state / "apksigner",
        sdk.state,
        f"""
import signal, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
os.kill(os.getppid(), signal.{name})
time.sleep(60)
""",
    )
    argv = ["emulator", *sdk.flags, "--", "true"]
    # Interrupted from outside, so nothing to place: no function has this name.
    code = stop_inside_poll(sdk, "(nowhere)", (), *argv)
    assert code == 128 + signal.Signals[name]
    assert not still_running(int(pid_file.read_text())), "apksigner was orphaned"
    assert not (sdk.state / "emulator.json").exists()


def test_a_signal_before_the_boot_stops_what_a_wrapper_script_started(sdk, tmp_path):
    # sdkmanager is a script that runs the real installer.
    pid_file = tmp_path / "installer"
    installer = tmp_path / "wrapper"
    installer.write_text(
        f"#!/bin/sh\nsleep 300 &\necho $! > {pid_file}\nkill -TERM $PPID\nwait\n"
    )
    installer.chmod(0o755)
    shutil.copy(installer, sdk.state / "apksigner")
    argv = ["emulator", *sdk.flags, "--", "true"]
    code = stop_inside_poll(sdk, "(nowhere)", (), *argv)
    assert code == 128 + signal.SIGTERM
    assert not still_running(int(pid_file.read_text())), "the installer ran on"


def test_a_signal_python_loses_in_a_finalizer_still_stops_omd(monkeypatch):
    # pytest's own hook takes long enough for omd to try again inside it.
    monkeypatch.setattr(sys, "unraisablehook", lambda _lost: None)
    carried_on = False

    class Finalized:
        def __del__(self):
            signal.raise_signal(signal.SIGTERM)

    with (
        pytest.raises(SystemExit) as excinfo,
        android_emulator.stop_signals() as signals,
        signals.armed(),
    ):
        finalized = Finalized()
        del finalized
        time.sleep(1)
        carried_on = True
    assert not carried_on, "omd carried on: Python threw its SystemExit away"
    assert excinfo.value.code == 128 + signal.SIGTERM


def still_running(pid):
    """Whether ``pid`` survives; a survivor is stopped so the test leaks nothing."""
    deadline = time.monotonic() + 3
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if not alive(pid):
        return False
    os.kill(pid, signal.SIGKILL)
    return True


def test_no_adb_command_runs_before_this_run_has_its_own_server(sdk, tmp_path, capsys):
    (sdk.state / "avd-fails").touch()
    assert run_in_emulator(sdk, "true") == 1
    assert "no space left on device" in capsys.readouterr().err
    calls = [call for call in sdk.adb_calls() if call != "version"]
    assert calls == [], "adb ran against a server omd did not start"


def test_a_port_taken_by_another_adb_server_is_left_alone(sdk, monkeypatch, capsys):
    monkeypatch.setattr(android_emulator, "STOP_TIMEOUT", 1.0)
    monkeypatch.setattr(device, "Deadline", lambda: Deadline(1.0))
    with contextlib.closing(socket.create_server(("127.0.0.1", 0))) as other:
        port = other.getsockname()[1]
        monkeypatch.setattr(android_emulator, "_free_port", lambda: port)
        assert run_in_emulator(sdk, "true") == 1
    assert "adb server" in capsys.readouterr().err
    assert "kill-server" not in sdk.adb_calls(), "omd stopped another adb server"
    assert not (sdk.state / "emulator.json").exists()


def test_another_adb_server_on_the_port_of_one_that_died_is_left_alone(
    sdk, obsidian, monkeypatch, tmp_path
):
    monkeypatch.setattr(android_emulator, "STOP_TIMEOUT", 1.0)
    other = tmp_path / "other"
    # Our server dies, then someone else's takes over its port.
    code = f"""if True:
        import os, pathlib, signal, socket, subprocess, sys, time
        port = int(os.environ["ANDROID_ADB_SERVER_PORT"])
        os.kill(int(open({str(sdk.state / "server.pid")!r}).read()), signal.SIGKILL)
        time.sleep(0.5)
        server = subprocess.Popen(
            [os.environ["ADB"], "serve", str(port)], start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        pathlib.Path({str(other)!r}).write_text(str(server.pid))
        pathlib.Path({str(sdk.state)!r}, f"server-{{port}}").write_text(str(server.pid))
        while socket.socket().connect_ex(("127.0.0.1", port)): time.sleep(0.05)
    """
    run_in_emulator(sdk, *python(code))
    pid = int(other.read_text())
    try:
        assert "kill-server" not in sdk.adb_calls(), "omd stopped another adb server"
        assert alive(pid)
    finally:
        os.kill(pid, signal.SIGKILL)


def test_a_command_cannot_replace_the_private_adb_server(sdk, obsidian):
    assert run_in_emulator(sdk, "true") == 0
    assert sdk.started("server")["env"].get("ADB_REJECT_KILL_SERVER") == "1"


def test_a_missing_command_is_reported_before_booting(sdk, capsys):
    assert run_in_emulator(sdk, "no-such-command") == 1
    assert "Command not found: no-such-command" in capsys.readouterr().err
    assert not (sdk.state / "emulator.json").exists()


# ---------- verify --ephemeral ----------
@pytest.fixture
def plugin(tmp_path):
    repo = tmp_path / "plugin"
    repo.mkdir()
    (repo / "main.js").write_text("// plugin")
    (repo / "manifest.json").write_text("{}")
    return ["--plugin", "demo-plugin", "--repo", str(repo)]


def test_verify_ephemeral_reports_the_run_and_its_teardown(
    sdk, obsidian, plugin, tmp_path, capsys
):
    argv = ["android", "verify", "--ephemeral", *sdk.flags, *plugin]
    assert main(argv) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["assertions"] == {"passed": True, "failures": []}
    assert report["vault"]["name"] == "demo-plugin-omd-scratch"
    pushed = report["provision"]["plugin"]["pushed"]
    assert all(entry["ok"] for entry in pushed.values()) and len(pushed) == 2
    emulator = report["device"]["emulator"]
    assert emulator["apk"]["schemeV2"] == "true"
    assert emulator["obsidian"]["appVersion"] == "1.16.2"
    assert len(emulator["teardown"]["portsReleased"]) == 3
    assert emulator["teardown"]["portsStillOpen"] == []
    assert emulator["teardown"]["workspaceRemoved"] is True
    assert "Obsidian 1.16.2 is on screen" in captured.err
    assert_nothing_left(sdk, tmp_path)


def test_verify_reports_a_failed_boot_and_its_cleanup(sdk, plugin, monkeypatch, capsys):
    def no_obsidian(*_args):
        raise android_emulator.SetupError("Obsidian did not open")

    monkeypatch.setattr(android_emulator, "install_and_launch", no_obsidian)
    argv = ["android", "verify", "--ephemeral", "--json", *sdk.flags, *plugin]
    assert main(argv) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["assertions"]["passed"] is False
    assert "device" in report, "a failed boot lost its log and cleanup status"
    emulator = report["device"]["emulator"]
    assert "FATAL EXCEPTION" in Path(emulator["failureLogcat"]).read_text()
    assert emulator["teardown"]["workspaceRemoved"] is True


def test_verify_ephemeral_checks_the_build_before_booting(sdk, tmp_path, capsys):
    argv = ["android", "verify", "--ephemeral", *sdk.flags, "--plugin", "demo-plugin"]
    assert main([*argv, "--repo", str(tmp_path)]) == 1
    assert "missing build file for main.js" in capsys.readouterr().err
    assert not (sdk.state / "emulator.json").exists()


def test_verify_ephemeral_checks_the_data_file_before_booting(sdk, plugin, capsys):
    argv = ["android", "verify", "--ephemeral", *sdk.flags, *plugin]
    assert main([*argv, "--data", "missing.json"]) == 1
    assert "Cannot read --data missing.json" in capsys.readouterr().err
    assert not (sdk.state / "emulator.json").exists()


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--ephemeral", "--device", "R58M"], "--device cannot apply"),
        (
            ["--ephemeral", "--keep-vault", "--cleanup"],
            "--keep-vault and --cleanup cannot apply",
        ),
        (["--sdk", "/sdk"], "only apply together with --ephemeral"),
        (["--apk", "/o.apk"], "only apply together with --ephemeral"),
    ],
)
def test_verify_refuses_contradicting_flags(plugin, capsys, flags, message):
    assert main(["android", "verify", *plugin, *flags]) == 1
    assert message in capsys.readouterr().err
