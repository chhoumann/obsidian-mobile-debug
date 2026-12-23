"""A throwaway Android 14 emulator running the official Obsidian app.

``throwaway_emulator`` hides everything a caller should not have to think
about: a new AVD, its own adb server and ports, the verified APK, and a
teardown that runs however the command ends. Nothing it starts is visible to
the developer's own adb server, and their attached devices are never visible
to it.

Everything a run writes lives in one workspace directory under omd's cache,
named after the emulator's port and guarded by an flock. The kernel drops the
lock even on SIGKILL, so the next run on that port clears what a killed run
left behind.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from .android import THROWAWAY_ENV, AndroidDevice
from .android_sdk import API, Sdk, ready_sdk
from .android_setup import (
    SetupConfig,
    SetupError,
    boot_state,
    capture_failure_diagnostics,
    create_avd,
    default_state_dir,
    emulator_command,
    host_abi,
    install_and_launch,
    obtain_apk,
    run,
    verify_android_sandbox,
)
from .cli import DEFAULT_BUNDLE
from .device import current_vault
from .errors import OmdError
from .paths import user_path

# An adb server adopts any emulator whose adb port is 5555-5585. Console ports
# above that keep this one out of the developer's own `adb devices`. 5682 is the
# last console port the emulator accepts.
CONSOLE_PORTS = range(5586, 5683, 2)
# The slowest accelerated cold boot measured was 262s, on a host with several
# times more runnable processes than cores.
BOOT_TIMEOUT = 600.0
# The emulator exits within seconds of SIGTERM; its disk is about to be deleted,
# so killing it after that loses nothing.
STOP_TIMEOUT = 30.0
# What `docker stop` gives a process to finish after SIGTERM.
CHILD_TIMEOUT = 10.0


class Progress:
    """Timestamped status lines on stderr, so stdout stays the command's own."""

    def __init__(self, quiet: bool):
        self.quiet = quiet
        self.started = time.monotonic()

    def __call__(self, message: str) -> None:
        if self.quiet:
            return
        elapsed = time.monotonic() - self.started
        # Writing fails once the terminal is closed; the teardown must go on.
        with contextlib.suppress(OSError):
            print(f"[{elapsed:5.1f}s] {message}", file=sys.stderr, flush=True)


class Signals:
    """Turns stop signals into SystemExit, but only while ``armed``.

    Starting and stopping processes happens unarmed: a signal then waits, so it
    can never land between creating a process and recording it, or cut a
    teardown short.
    """

    def __init__(self) -> None:
        self._armed = False
        self._pending: int | None = None

    def receive(self, signum: int, _frame: Any) -> None:
        self._pending = signum
        self.exit_if_pending(self._armed)

    def exit_if_pending(self, allowed: bool = True) -> None:
        if allowed and self._pending is not None:
            self._armed = False
            raise SystemExit(128 + self._pending)

    @contextlib.contextmanager
    def paused(self) -> Generator[None]:
        """Inside ``armed``: make a signal wait until the block is done."""
        self._armed = False
        yield
        self._armed = True
        self.exit_if_pending()

    @contextlib.contextmanager
    def armed(self) -> Generator[None]:
        self._armed = True
        try:
            self.exit_if_pending()
            yield
        finally:
            self._armed = False


@contextlib.contextmanager
def stop_signals() -> Generator[Signals]:
    signals = Signals()
    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        # Under nohup, or in a script's background job, the signal is ignored
        # on purpose.
        if signal.getsignal(signum) is not signal.SIG_IGN:
            previous[signum] = signal.signal(signum, signals.receive)
    try:
        yield signals
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    signals.exit_if_pending()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _is_free(port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _is_listening(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


@contextlib.contextmanager
def reserve_workspace(root: Path) -> Generator[tuple[int, Path]]:
    """A console port no other emulator uses, and an empty directory to delete."""
    import fcntl

    root.mkdir(parents=True, exist_ok=True)
    for port in CONSOLE_PORTS:
        with (root / f"{port}.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue
            if not (_is_free(port) and _is_free(port + 1)):
                continue
            workspace = root / str(port)
            if workspace.exists():
                shutil.rmtree(workspace)
            workspace.mkdir(mode=0o700)
            yield port, workspace
            return
    raise SetupError(
        f"No free emulator port from {CONSOLE_PORTS[0]} to {CONSOLE_PORTS[-1]}. "
        "Stop an emulator, then retry."
    )


@contextlib.contextmanager
def _environment(changes: Mapping[str, str | None]) -> Generator[None]:
    """Apply ``changes`` to this process and everything it starts (None unsets)."""
    before = dict(os.environ)
    for name, value in changes.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


def session_path(sdk: Sdk) -> str:
    """PATH with the SDK's adb first, and this omd for hosts that have none on it."""
    inherited = os.environ.get("PATH", os.defpath)
    return os.pathsep.join(
        [str(sdk.adb.parent), inherited, str(Path(sys.executable).parent)]
    )


def session_environment(
    sdk: Sdk, serial: str, server_port: int, workspace: Path
) -> dict[str, str | None]:
    """What points adb, omd and any child process at this emulator only."""
    return {
        "ADB": str(sdk.adb),
        "ANDROID_HOME": str(sdk.root),
        "ANDROID_SDK_ROOT": str(sdk.root),
        "PATH": session_path(sdk),
        "ANDROID_SERIAL": serial,
        "OMD_DEVICE": serial,
        THROWAWAY_ENV: serial,
        "ANDROID_ADB_SERVER_PORT": str(server_port),
        "ANDROID_ADB_LOG_PATH": str(workspace / "adb.log"),
        # Below the first emulator port: this server scans for none, and learns
        # of its own emulator because that emulator announces itself.
        "ADB_LOCAL_TRANSPORT_MAX_PORT": "5553",
        "ADB_MDNS_AUTO_CONNECT": "0",
        # Either of these would send adb to the developer's server instead.
        "ADB_SERVER_SOCKET": None,
        "ANDROID_ADB_SERVER_ADDRESS": None,
        "ADB_VENDOR_KEYS": None,
    }


def _log_tail(path: Path) -> str:
    return "\n".join(path.read_text(errors="replace").splitlines()[-15:])


def _announce(server_port: int, console_port: int) -> None:
    """Tell the private adb server about the emulator, as the emulator itself does.

    A boot on an overloaded machine can leave the server without the device for
    good: other adb servers would find it by scanning, but this one must not
    scan. Announcing a device it already has changes nothing.
    """
    message = f"host:emulator:{console_port + 1}"
    with (
        contextlib.suppress(OSError),
        socket.create_connection(("127.0.0.1", server_port), timeout=5) as server,
    ):
        server.sendall(f"{len(message):04x}{message}".encode())


def _wait_for_boot(
    config: SetupConfig,
    adb: Path,
    process: subprocess.Popen[bytes],
    log: Path,
    server: subprocess.Popen[bytes],
    server_port: int,
) -> dict[str, str]:
    deadline = time.monotonic() + BOOT_TIMEOUT
    while True:
        if server.poll() is not None:
            # Any adb command would now start a server that adopts USB devices.
            raise SetupError("The private adb server stopped while Android booted.")
        if process.poll() is not None:
            raise SetupError(
                f"The emulator exited with code {process.returncode} while booting.\n"
                f"{_log_tail(log)}\n"
                "Check this machine with `omd android doctor`."
            )
        state = boot_state(config, adb, "on")
        if state["ready"] == "true":
            return state
        if state["adb"] != "device":
            _announce(server_port, config.console_port)
        if time.monotonic() > deadline:
            raise SetupError(
                f"Android did not finish booting within {BOOT_TIMEOUT:.0f}s "
                f"(adb: {state['adb'] or 'no answer'}, "
                f"boot completed: {state['bootCompleted'] or 'no'}).\n"
                "The machine may be overloaded; retry when it is less busy."
            )
        time.sleep(2)


def _group_exists(process: subprocess.Popen[Any]) -> bool:
    process.poll()  # reap the leader, which would otherwise keep the group alive
    try:
        os.killpg(process.pid, 0)
    except (ProcessLookupError, PermissionError):  # macOS: only zombies are left
        return False
    return True


def _stop_group(process: subprocess.Popen[Any], timeout: float) -> None:
    """Stop a process that leads its own group, and everything it started there."""
    for signum in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signum)
        deadline = time.monotonic() + timeout
        while _group_exists(process) and time.monotonic() < deadline:
            time.sleep(0.05)
    process.wait()


def _start_adb_server(
    sdk: Sdk, serial: str, environ: Mapping[str, str], log: Path
) -> subprocess.Popen[bytes]:
    """Run the private adb server as our own child, so it is ours to stop.

    adb answers on the reply pipe only once it holds the port. If something else
    took the port first, adb exits instead and that other server is left alone.
    """
    reader, writer = os.pipe()
    with log.open("wb") as output:
        server = subprocess.Popen(
            [sdk.adb, "--one-device", serial, "server", "nodaemon"]
            + ["--reply-fd", str(writer)],
            env=environ,
            pass_fds=(writer,),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    os.close(writer)
    with open(reader, "rb") as reply:
        ready = bool(select.select([reply], [], [], STOP_TIMEOUT)[0]) and reply.read(2)
    if ready != b"OK":
        _stop_group(server, STOP_TIMEOUT)
        raise SetupError(
            f"The private adb server did not start:\n{_log_tail(log)}\n"
            "Retry. If it fails again, update adb: "
            + sdk.install_command("platform-tools")
        )
    return server


def _start_emulator(
    config: SetupConfig, emulator: Path, log: Path, environ: Mapping[str, str]
) -> subprocess.Popen[bytes]:
    with log.open("wb") as output:
        return subprocess.Popen(
            [*emulator_command(config, emulator, "on"), "-no-snapshot"],
            env=environ,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            # Ctrl-C reaches omd alone, which then stops everything in order.
            start_new_session=True,
        )


@dataclass
class Throwaway:
    """A running throwaway emulator, and everything started for it."""

    serial: str
    signals: Signals
    workspace: Path
    ports: list[int]
    adb: Path
    server: subprocess.Popen[bytes] | None = None
    emulator: subprocess.Popen[bytes] | None = None
    children: list[Callable[[], None]] = field(default_factory=list)

    def run(self, command: list[str]) -> int:
        """Run ``command`` to its end; what it leaves behind stops with the emulator."""
        # An interactive shell needs the terminal's own session for job control.
        shell = (
            sys.stdin.isatty()
            and len(command) == 1
            and Path(command[0]).name in {"sh", "bash", "zsh", "fish"}
        )
        with self.signals.paused():
            try:
                process = subprocess.Popen(command, start_new_session=not shell)
            except OSError as exc:
                raise OmdError(f"Cannot run {command[0]}: {exc.strerror}") from exc
            self.children.append(
                partial(_hang_up if shell else _stop_group, process, CHILD_TIMEOUT)
            )
        code = process.wait()
        # Shells report a child killed by signal n as 128+n.
        return code if code >= 0 else 128 - code

    def keep_log(self, path: Path) -> bool:
        """Save Android's log, if there is a device to ask."""
        # Without our server, adb would start one that adopts USB devices.
        if not self.emulator or not self.server or self.server.poll() is not None:
            return False
        return capture_failure_diagnostics(self.adb, self.serial, path) is not None

    def erase(self) -> dict[str, Any]:
        """Stop everything, delete the workspace, and report what is left."""
        for stop in self.children:
            stop()
        for process in (self.emulator, self.server):
            if process:
                _stop_group(process, STOP_TIMEOUT)
        if self.server and _is_listening(self.ports[-1]):
            # Ours is gone, so a command restarted adb on this port meanwhile.
            with contextlib.suppress(SetupError):
                run([self.adb, "kill-server"], check=False, timeout=STOP_TIMEOUT)
        # A process releases its port, and the emulator's crash reporter its
        # files, moments after it is told to stop.
        deadline = time.monotonic() + STOP_TIMEOUT
        while True:
            busy = [port for port in self.ports if _is_listening(port)]
            shutil.rmtree(self.workspace, ignore_errors=True)
            removed = not self.workspace.exists()
            if (removed and not busy) or time.monotonic() > deadline:
                break
            time.sleep(0.1)
        return {
            "emulatorExitCode": self.emulator.returncode if self.emulator else None,
            "portsReleased": [port for port in self.ports if port not in busy],
            "portsStillOpen": busy,
            "workspaceRemoved": removed,
        }


def _hang_up(shell: subprocess.Popen[Any], timeout: float) -> None:
    """End an interactive shell, which ignores SIGTERM but passes SIGHUP to its jobs."""
    if shell.poll() is None:
        shell.send_signal(signal.SIGHUP)
        try:
            shell.wait(timeout)
        except subprocess.TimeoutExpired:
            shell.kill()
            shell.wait()


def _open_obsidian(
    config: SetupConfig,
    adb: Path,
    apk: Path,
    report: dict[str, Any],
    progress: Progress,
) -> None:
    progress("Installing and opening Obsidian")
    for command in (
        # A notification must never cover Obsidian or catch a tap meant for it.
        "settings put global heads_up_notifications_enabled 0",
        # Obsidian uses a font provider in Play services, so Android kills both
        # when Play services stalls on its first-boot work, as it does on a busy
        # machine.
        "pm disable-user --user 0 com.google.android.gms",
    ):
        run([adb, "-s", config.serial, "shell", *command.split()], timeout=120)
    pid, _socket = install_and_launch(config, adb, apk)
    report["obsidian"] = verify_android_sandbox(config, adb, pid)
    device = AndroidDevice(config.serial, config.bundle, disposable=True)
    device.wait_until_on_screen()
    progress(f"Obsidian {report['obsidian']['appVersion']} is on screen")


@contextlib.contextmanager
def throwaway_emulator(
    *,
    sdk: str | None,
    apk: str | None,
    bundle: str,
    report: dict[str, Any],
    progress: Progress,
    command: str | None = None,
) -> Generator[Throwaway]:
    """Boot Android 14 with Obsidian on screen, then erase it with the block.

    ``report`` fills in as the run proceeds and is complete, teardown included,
    once the block exits. ``command`` must exist on the session's PATH; it is
    looked up before anything boots.
    """
    state_dir = default_state_dir()
    progress("Checking the Android SDK")
    tools, apksigner = ready_sdk(sdk)
    if command and not shutil.which(command, path=session_path(tools)):
        raise OmdError(f"Command not found: {command}")
    progress("Verifying the Obsidian APK")
    apk_path, report["apk"] = obtain_apk(
        user_path(apk).absolute() if apk else None, state_dir, apksigner
    )
    with (
        stop_signals() as signals,
        reserve_workspace(state_dir / "throwaway") as (console_port, workspace),
        contextlib.ExitStack() as environment,
    ):
        config = SetupConfig(
            avd="omd-throwaway",
            abi=host_abi(),
            api=API,
            bundle=bundle,
            gpu="software",
            sdk_root=tools.root,
            android_home=workspace / "android",
            state_dir=workspace,
            console_port=console_port,
        )
        report |= {"serial": config.serial, "systemImage": config.image}
        ports = [console_port, console_port + 1]
        session = Throwaway(config.serial, signals, workspace, ports, tools.adb)
        try:
            with signals.armed():
                create_avd(config, tools.avdmanager)
            progress(f"Booting Android 14 ({config.serial})")
            booting = time.monotonic()
            server_port = _free_port()
            environment.enter_context(
                _environment(
                    session_environment(tools, config.serial, server_port, workspace)
                )
            )
            # adb and the emulator keep keys, tokens, settings and crash reports
            # under these.
            private = config.env | {
                "HOME": str(workspace),
                "TMPDIR": str(workspace),
                "ANDROID_EMULATOR_HOME": str(config.android_home),
            }
            session.server = _start_adb_server(
                tools, config.serial, private, workspace / "adb-server.log"
            )
            ports.append(server_port)
            log = workspace / "emulator.log"
            session.emulator = _start_emulator(config, tools.emulator, log, private)
            with signals.armed():
                state = _wait_for_boot(
                    config,
                    tools.adb,
                    session.emulator,
                    log,
                    session.server,
                    server_port,
                )
                report["bootSeconds"] = round(time.monotonic() - booting, 1)
                report["selinux"] = state["selinux"]
                _open_obsidian(config, tools.adb, apk_path, report, progress)
                report["readySeconds"] = round(time.monotonic() - booting, 1)
                yield session
        except Exception:
            # The emulator is about to go, and its log with it.
            kept = workspace.with_name(f"{console_port}-failure-logcat.txt")
            if session.keep_log(kept):
                report["failureLogcat"] = str(kept)
                progress(f"Kept Android's log: {kept}")
            raise
        finally:
            progress("Stopping the emulator and its adb server")
            teardown = report["teardown"] = session.erase()
            clean = teardown["workspaceRemoved"] and not teardown["portsStillOpen"]
            progress("Emulator erased" if clean else f"Left behind: {teardown}")
    if not clean:
        raise SetupError(
            f"The run finished, but its emulator was not fully erased: {teardown}\n"
            f"Delete {workspace} and stop whatever holds those ports "
            "(lsof -iTCP -sTCP:LISTEN)."
        )


class ThrowawayAndroid(AndroidDevice):
    """An Android device that exists only while ``connect`` is held."""

    def __init__(self, args: argparse.Namespace):
        super().__init__(
            "(not booted)",
            args.bundle,
            port=args.port,
            vault_root=args.vault_root,
            disposable=True,
        )
        self.args = args
        self.report: dict[str, Any] = {}

    @contextlib.asynccontextmanager
    async def connect(self):
        with throwaway_emulator(
            sdk=self.args.sdk,
            apk=self.args.apk,
            bundle=self.bundle,
            report=self.report,
            progress=Progress(self.args.json),
        ) as session:
            self.serial = session.serial
            async with super().connect() as evidence:
                yield {**evidence, "emulator": self.report}


# ---------- omd android emulator ----------
def _resolve_command(words: list[str]) -> list[str]:
    command = words[1:] if words[:1] == ["--"] else words
    if not command:
        if not sys.stdin.isatty():
            raise OmdError(
                "Say what to run on the emulator, for example:\n"
                "  omd android emulator -- omd android diagnose"
            )
        command = [os.environ.get("SHELL", "/bin/sh")]
    return command


async def _wait_until_settled(device: AndroidDevice) -> None:
    async with device.connect():
        await current_vault(device)


class _CommandFailed(Exception):
    def __init__(self, code: int):
        super().__init__(f"the command exited with code {code}")
        self.code = code


def cmd_emulator(args: argparse.Namespace) -> int:
    """Run one command (default: a shell) against a throwaway emulator."""
    command = _resolve_command(args.run)
    progress = Progress(quiet=False)
    try:
        with throwaway_emulator(
            sdk=args.sdk,
            apk=args.apk,
            bundle=DEFAULT_BUNDLE,
            report={},
            progress=progress,
            command=command[0],
        ) as session:
            serial = session.serial
            asyncio.run(_wait_until_settled(AndroidDevice(serial, DEFAULT_BUNDLE)))
            progress(
                f"adb and omd now target {serial}. Running: {' '.join(command)}"
                + ("" if args.run else "   (exit the shell to erase the emulator)")
            )
            if code := session.run(command):
                raise _CommandFailed(code)
    except _CommandFailed as failed:
        return failed.code
    return 0
