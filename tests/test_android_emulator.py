"""The throwaway emulator: isolation, exit codes, and a teardown that always runs."""

import contextlib
import fcntl
import itertools
import json
import os
import re
import signal
import socket
import sys
from pathlib import Path

import pytest
from fake_cdp import cdp_server
from fake_phone import SCRATCH, FakePhone
from fake_sdk import FakeSdk

from obsidian_mobile_debug import android_emulator, android_sdk, device
from obsidian_mobile_debug.cli import main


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
    # A developer's own adb setup, none of which may reach the emulator.
    monkeypatch.setenv("ANDROID_ADB_SERVER_PORT", "5037")
    monkeypatch.setenv("ADB_SERVER_SOCKET", "tcp:5037")
    monkeypatch.setenv("ANDROID_SERIAL", "MY-PHONE")
    monkeypatch.setenv("OMD_DEVICE", "MY-PHONE")
    return FakeSdk(tmp_path)


@pytest.fixture
def obsidian(monkeypatch):
    monkeypatch.setattr(device, "VAULT_SWITCH_TIMEOUT", 10.0)
    phone = FakePhone(None, set())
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
    assert server["args"] == ["--one-device", serial, "start-server"]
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
    monkeypatch.setattr(android_emulator, "BOOT_TIMEOUT", 5.0)
    (sdk.state / "transport-lost").touch()
    assert run_in_emulator(sdk, "true") == 0, "adb never got the emulator back"
    emulator = sdk.started("emulator")["args"]
    adb_port = int(emulator[emulator.index("-port") + 1]) + 1
    announced = (sdk.state / "announced").read_text()
    assert announced.startswith(f"0012host:emulator:{adb_port}")


def test_a_signal_never_interrupts_starting_or_stopping():
    signals = android_emulator.Signals()
    signals.receive(signal.SIGTERM, None)  # not armed: recorded, not raised
    with pytest.raises(SystemExit) as excinfo, signals.armed():
        pytest.fail("work continued after a stop signal")
    assert excinfo.value.code == 128 + signal.SIGTERM
    signals.receive(signal.SIGTERM, None)  # a second Ctrl-C during teardown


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
    return ["--plugin", "quickadd", "--repo", str(repo)]


def test_verify_ephemeral_reports_the_run_and_its_teardown(
    sdk, obsidian, plugin, tmp_path, capsys
):
    argv = ["android", "verify", "--ephemeral", *sdk.flags, *plugin]
    assert main(argv) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["assertions"] == {"passed": True, "failures": []}
    assert report["vault"]["name"] == SCRATCH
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


def test_verify_ephemeral_checks_the_build_before_booting(sdk, tmp_path, capsys):
    argv = ["android", "verify", "--ephemeral", *sdk.flags, "--plugin", "quickadd"]
    assert main([*argv, "--repo", str(tmp_path)]) == 1
    assert "missing build file for main.js" in capsys.readouterr().err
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
